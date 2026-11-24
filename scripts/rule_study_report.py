"""Pre-registered read of a rule study's shadow ledger (``rule_shadow_legs``).

Studies: ``execution/rule_studies.py``; pre-registration: each study's doc
(``docs/experiments/s2_atr_stop.md``). Read-only: the shadow ledger and
``paper_closed_trades`` are opened through ``db_config`` in read-only mode.

**Before the read point** the report prints progress only: entries, legs per
arm by status, divergent pairs per arm, weeks elapsed, row_lost share and the
A-shadow agreement with the real main_pipeline closes. It prints no
difference, no mean and no verdict (no peeking).

**Read point**: ``planned_entries`` entries have legs AND every treatment arm
has ``min_divergent`` divergent pairs among them; or the hard stop
(``hard_stop_weeks`` after ``start_date``) has passed.

**At the read point**, per treatment arm X:

* Cohort: the first ``planned_entries`` entries by source entry time. A leg
  still open is marked to market at its ``last_price`` (with the exit cost);
  ``row_lost`` legs and unpriced legs drop that pair (counted).
* ``d_X = net_ret_X - net_ret_A`` per entry. A pair is divergent when X's
  close reason or exit cycle differs from A's (an open leg vs a closed one
  differs).
* Mean d with a sign-flip (wild cluster, Rademacher) bootstrap clustered by
  the entry's ET ISO week, seeded; the one-sided ``1 - alpha`` lower bound
  (alpha 0.025: Bonferroni over two arms).
* Tail: X's 5th-percentile trade vs A's over the same pairs.
* Verdict: SHADOW_INVALID when the A-shadow agreement is below
  ``min_shadow_agreement``; none when agreement is unavailable (< 10
  comparable closes); UNDERPOWERED when the hard stop came short of n or of
  divergent pairs; ADOPT when the lower bound is > 0 and the tail is no
  worse than A's; otherwise KEEP. Changing the setting stays the operator's call.

Shadow agreement: among A-shadow legs whose real main_pipeline position (same
symbol and entry time) has closed with a ``signal_*`` or ``stop_atr`` reason,
the share where the close family (signal vs stop) and the ET exit date match.
Real closes with any other reason (e.g. ``flatten``, an operator action the
shadow cannot see) are left out and counted; a real close today while the
shadow leg is still open is pending, not a mismatch.

**Entry studies** (``kind="entry"``, S3, ``execution/rule_studies.py``) read on
ET sessions, not entries; see "Entry studies" below for the daily metric
D_arm(d) = R_arm(d) - R_A(d) (R = sum of weight x net return of the legs an
arm entered that session), the week-clustered sign-flip test with Holm's
step-down across the treatment arms, the drawdown rule and the agreement
check (Jaccard of arm A's entries vs the live ``taken`` entry decisions).

Usage: python scripts/rule_study_report.py [--study s2_atr_stop] [--json]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from execution.rule_shadow import STOP_ATR_CLOSE_REASON, leg_returns  # noqa: E402
from execution.rule_studies import KIND_ENTRY, RULE_STUDIES, RuleStudy, active_studies, get_study  # noqa: E402

_ET = ZoneInfo("America/New_York")
_DEGENERATE_STD = 1e-12
_MATCH_TOLERANCE_S = 1.0
ROW_LOST_WARN_SHARE = 0.10
TAIL_PCT = 5.0

VERDICT_ADOPT = "ADOPT"
VERDICT_KEEP = "KEEP"
VERDICT_UNDERPOWERED = "UNDERPOWERED"
VERDICT_SHADOW_INVALID = "SHADOW_INVALID"


def _today_et() -> date:
    return datetime.now(timezone.utc).astimezone(_ET).date()


def _ts(value: Any) -> Optional[pd.Timestamp]:
    if value is None:
        return None
    try:
        t = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(t):
        return None
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _et_date(value: Any) -> Optional[date]:
    t = _ts(value)
    return None if t is None else t.tz_convert(_ET).date()


def _finite(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def close_family(reason: Any) -> Optional[str]:
    """``signal`` / ``stop`` / None (anything else, e.g. ``flatten``)."""
    r = str(reason or "").strip().lower()
    if r.startswith("signal_"):
        return "signal"
    if r == STOP_ATR_CLOSE_REASON:
        return "stop"
    return None


def weeks_elapsed(study: RuleStudy, today: date) -> float:
    return max(0.0, (today - study.start_date).days / 7.0)


# ---------------------------------------------------------------------------
# Entries and pairs
# ---------------------------------------------------------------------------

def _leg_net(leg: Mapping[str, Any]) -> Tuple[Optional[float], bool]:
    """``(net return, marked_to_market)`` of one leg; None when unmeasured.
    Closed legs use their stored ``net_ret``; open legs are marked at
    ``last_price`` with the exit cost; row_lost legs are None. An open leg
    not yet seen on any row (opened this session) is marked at its entry
    price, its last known price: every arm of that entry is then marked the
    same, so its pair has d = 0 rather than being dropped as unpriced."""
    status = leg.get("status")
    if status == "closed":
        return _finite(leg.get("net_ret")), False
    if status == "open":
        mark = _finite(leg.get("last_price"))
        if mark is None:
            mark = _finite(leg.get("source_entry_price"))
        _gross, net = leg_returns(
            leg.get("source_entry_price"), mark,
            qty=leg.get("qty"), market_cap=leg.get("market_cap"),
        )
        return net, True
    return None, False


def entry_table(legs: pd.DataFrame, study: RuleStudy) -> List[Dict[str, Any]]:
    """One record per source entry (symbol, source_entry_ts) in entry order,
    with each arm's leg under ``arms[arm]``."""
    if legs is None or legs.empty:
        return []
    df = legs[legs["study_id"] == study.study_id]
    entries: Dict[Tuple[str, pd.Timestamp], Dict[str, Any]] = {}
    for leg in df.to_dict("records"):
        ts = _ts(leg.get("source_entry_ts"))
        if ts is None:
            continue
        key = (str(leg.get("symbol")).upper(), ts)
        e = entries.setdefault(key, {"symbol": key[0], "source_entry_ts": ts, "arms": {}})
        e["arms"][str(leg.get("arm"))] = leg
    return sorted(entries.values(), key=lambda e: (e["source_entry_ts"], e["symbol"]))


def _same_exit(a: Mapping[str, Any], x: Mapping[str, Any]) -> bool:
    if a.get("status") != x.get("status"):
        return False
    if a.get("status") != "closed":
        return True  # both open: not (yet) divergent
    return (a.get("close_reason") == x.get("close_reason")
            and a.get("exit_cycle_id") == x.get("exit_cycle_id"))


def divergent_count(entries: Iterable[Mapping[str, Any]], study: RuleStudy, arm: str) -> int:
    """Entries where arm's leg exits differently from the control's (row_lost excluded)."""
    n = 0
    for e in entries:
        a, x = e["arms"].get(study.control_arm), e["arms"].get(arm)
        if a is None or x is None or "row_lost" in (a.get("status"), x.get("status")):
            continue
        if not _same_exit(a, x):
            n += 1
    return n


def arm_pairs(entries: Iterable[Mapping[str, Any]], study: RuleStudy, arm: str) -> Dict[str, Any]:
    """Paired d for ``arm`` vs the control over ``entries``."""
    d: List[float] = []
    net_a: List[float] = []
    net_x: List[float] = []
    weeks: List[str] = []
    hold_x: List[float] = []
    hold_a: List[float] = []
    dropped = {"row_lost": 0, "unpriced": 0, "missing_leg": 0}
    divergent = 0
    marked = 0
    for e in entries:
        a, x = e["arms"].get(study.control_arm), e["arms"].get(arm)
        if a is None or x is None:
            dropped["missing_leg"] += 1
            continue
        if "row_lost" in (a.get("status"), x.get("status")):
            dropped["row_lost"] += 1
            continue
        na, ma = _leg_net(a)
        nx, mx = _leg_net(x)
        if na is None or nx is None:
            dropped["unpriced"] += 1
            continue
        if not _same_exit(a, x):
            divergent += 1
        marked += int(ma or mx)
        d.append(nx - na)
        net_a.append(na)
        net_x.append(nx)
        iso = e["source_entry_ts"].tz_convert(_ET).isocalendar()
        weeks.append(f"{iso[0]}-W{iso[1]:02d}")
        for leg, out in ((x, hold_x), (a, hold_a)):
            h = _finite(leg.get("holding_days"))
            if h is not None:
                out.append(h)
    return {
        "d": d, "net_a": net_a, "net_x": net_x, "weeks": weeks, "dropped": dropped,
        "divergent": divergent, "marked_to_market": marked, "hold_x": hold_x, "hold_a": hold_a,
    }


def sign_flip_lower_bound(
    d: List[float], clusters: List[str], *, alpha: float, draws: int, seed: int
) -> Dict[str, Any]:
    """Mean of d and its one-sided ``1 - alpha`` lower bound (display only) from
    a wild cluster (Rademacher) bootstrap of the mean-centred deviation, plus
    ``p_value``: the sign-flip test of mean <= 0 on the raw cluster sums."""
    n = len(d)
    if n == 0:
        return {"n": 0, "mean": None, "lower_bound": None, "clusters": 0,
                "reason": "no usable pairs", "p_value": None}
    arr = np.asarray(d, dtype=float)
    mean = float(arr.mean())
    raw = pd.Series(arr).groupby(pd.Series(clusters)).sum().to_numpy(dtype=float)
    resid = pd.Series(arr - mean).groupby(pd.Series(clusters)).sum().to_numpy(dtype=float)
    g = int(len(resid))
    if g < 2 or float(np.std(resid)) < _DEGENERATE_STD:
        # One cluster cannot be sign-flipped meaningfully; all-equal d has no spread.
        if g < 2:
            return {"n": n, "mean": mean, "lower_bound": None, "clusters": g,
                    "reason": "fewer than 2 entry-week clusters", "p_value": None}
        # No spread across weeks means no measurable uncertainty, not zero
        # uncertainty: report no bound (inference unavailable), never the mean.
        return {"n": n, "mean": mean, "lower_bound": None, "clusters": g,
                "reason": "degenerate spread across week clusters: lower bound unavailable",
                "p_value": None}
    rng = np.random.default_rng(int(seed))
    signs = rng.choice(np.array([-1.0, 1.0]), size=(int(draws), g))
    # Elementwise multiply-sum, not ``@``: Accelerate BLAS on macOS raises spurious
    # FP warnings in small matmuls; the result is the same.
    dev = (signs * resid[None, :]).sum(axis=1) / n
    q = float(np.quantile(dev, 1.0 - float(alpha)))
    # One-sided p for H0: mean <= 0 against mean > 0. A sign-flip test under
    # the null flips the RAW per-cluster sums (not the mean-centred residuals
    # above, which give an unrestricted wild bootstrap that over-rejects:
    # ~7.5% at a nominal 5% with 12 clusters). Same signs, same denominator n;
    # add-one so p is never exactly 0. ``lower_bound`` stays the centred bound.
    null_means = (signs * raw[None, :]).sum(axis=1) / n
    p_value = float((1 + int(np.count_nonzero(null_means >= mean - 1e-15))) / (int(draws) + 1))
    return {"n": n, "mean": mean, "lower_bound": mean - q, "clusters": g, "reason": None,
            "p_value": p_value}


def _pct(values: List[float], p: float) -> Optional[float]:
    return float(np.percentile(np.asarray(values, dtype=float), p)) if values else None


# ---------------------------------------------------------------------------
# Shadow agreement
# ---------------------------------------------------------------------------

def shadow_agreement(
    entries: Iterable[Mapping[str, Any]],
    study: RuleStudy,
    real_closes: Optional[Iterable[Mapping[str, Any]]],
    today: date,
) -> Dict[str, Any]:
    """A-shadow vs the real main_pipeline closes (see the module docstring)."""
    out: Dict[str, Any] = {
        "rate": None, "matches": 0, "comparable": 0, "excluded_non_rule_close": 0,
        "pending_today": 0, "threshold": study.min_shadow_agreement,
        "min_comparable": study.min_comparable_closes, "reason": None,
    }
    if real_closes is None:
        out["reason"] = "real main_pipeline closes unreadable"
        return out
    by_key: Dict[str, List[Tuple[pd.Timestamp, Mapping[str, Any]]]] = {}
    for c in real_closes:
        if str(c.get("strategy_id") or "") != "main_pipeline":
            continue
        ts = _ts(c.get("entry_ts"))
        if ts is None:
            continue
        by_key.setdefault(str(c.get("symbol") or "").upper(), []).append((ts, c))
    for e in entries:
        a = e["arms"].get(study.control_arm)
        if a is None:
            continue
        real = None
        for ts, c in by_key.get(e["symbol"], []):
            if abs((ts - e["source_entry_ts"]).total_seconds()) <= _MATCH_TOLERANCE_S:
                real = c
                break
        if real is None:
            continue
        fam_real = close_family(real.get("close_reason"))
        if fam_real is None:
            out["excluded_non_rule_close"] += 1
            continue
        real_day = _et_date(real.get("exit_ts"))
        if a.get("status") == "open" and real_day is not None and real_day >= today:
            out["pending_today"] += 1
            continue
        out["comparable"] += 1
        if (a.get("status") == "closed"
                and close_family(a.get("close_reason")) == fam_real
                and _et_date(a.get("exit_ts")) == real_day):
            out["matches"] += 1
    if out["comparable"] < study.min_comparable_closes:
        out["reason"] = (f"{out['comparable']} comparable closes < "
                         f"{study.min_comparable_closes} needed")
        return out
    out["rate"] = out["matches"] / out["comparable"]
    return out


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _leg_counts(legs: pd.DataFrame, study: RuleStudy) -> Dict[str, Dict[str, int]]:
    out: Dict[str, Dict[str, int]] = {}
    df = legs[legs["study_id"] == study.study_id] if not legs.empty else legs
    for arm in study.arm_ids:
        sub = df[df["arm"] == arm] if not df.empty else df
        counts = {"total": int(len(sub)), "open": 0, "closed": 0, "row_lost": 0}
        if not sub.empty:
            for k, v in sub["status"].value_counts().items():
                counts[str(k)] = int(v)
        out[arm] = counts
    return out


# ---------------------------------------------------------------------------
# Entry studies (kind="entry", S3)
# ---------------------------------------------------------------------------
#
# Primary metric: per ET entry session d, R_arm(d) = sum(weight x net return)
# over the legs the arm entered on d; D_arm(d) = R_arm(d) - R_A(d). The read
# uses the COMPLETED sessions from start_date up to (not including) today, so
# a half-finished session never enters a read. Days on which nobody entered
# contribute D = 0 (a true zero by construction: no position, no return).
# A leg with no measurable return (row_lost, unpriced, no weight) is left out of
# R and counted, never treated as 0. Open legs are marked to market with the
# same rule as the S2 branch (``_leg_net``: last_price, else the entry price,
# net of the paper cost model).

DRAWDOWN_MULTIPLE = 1.5
_WEIGHT_KEY_DECIMALS = 9


def session_days(start: date, end_exclusive: date) -> List[date]:
    """NYSE sessions in ``[start, end_exclusive)``. Weekends and, when the
    ``holidays`` calendar is importable, NYSE holidays are skipped; without
    the calendar every weekday counts (a holiday then adds a zero day)."""
    try:
        import holidays

        cal = holidays.NYSE()
    except Exception:  # noqa: BLE001 -- weekday fallback, disclosed above
        cal = None
    out: List[date] = []
    d = start
    while d < end_exclusive:
        if d.weekday() < 5 and (cal is None or d not in cal):
            out.append(d)
        d += timedelta(days=1)
    return out


def _week_key(d: date) -> str:
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def holm_adjust(pvals: Mapping[str, Optional[float]]) -> Dict[str, Optional[float]]:
    """Holm step-down adjusted p-values. The family size is ALL the given
    arms: an arm whose p is unavailable stays in the family (conservative)
    and gets None; it can never be rejected."""
    m = len(pvals)
    ranked = sorted((k for k, v in pvals.items() if v is not None), key=lambda k: float(pvals[k]))
    out: Dict[str, Optional[float]] = {k: None for k in pvals}
    running = 0.0
    for rank, k in enumerate(ranked):
        running = max(running, min(1.0, (m - rank) * float(pvals[k])))
        out[k] = running
    return out


def profile_difference(study: RuleStudy, arm: str) -> str:
    """Plain-language list of what arm ``arm`` changes against the control."""
    a = study.entry_profiles[study.control_arm]
    x = study.entry_profiles[arm]

    def _v(v: Any) -> str:
        return "off" if v is None else f"{v:g}" if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v)

    parts = []
    for attr, label in (
        ("max_new_entries_per_day", "daily entry cap"),
        ("max_positions_per_sector", "sector cap"),
        ("max_runup_20d", "20d run-up cap"),
        ("regime_size_floor", "regime size floor"),
        ("regime_veto", "regime veto"),
    ):
        if getattr(x, attr) != getattr(a, attr):
            parts.append(f"{label} {_v(getattr(a, attr))} -> {_v(getattr(x, attr))}")
    return "; ".join(parts) if parts else "same as control"


def _leg_day(leg: Mapping[str, Any]) -> Optional[date]:
    """ET session of the leg's entry: its source entry time, else when it opened."""
    return _et_date(leg.get("source_entry_ts")) or _et_date(leg.get("opened_at"))


def _weight(leg: Mapping[str, Any]) -> Optional[float]:
    w = _finite(leg.get("weight"))
    return w if (w is not None and w >= 0.0) else None


def entry_day_legs(legs: pd.DataFrame, study: RuleStudy) -> Dict[str, Dict[date, List[Mapping[str, Any]]]]:
    """``{arm: {ET entry day: [leg, ...]}}`` for the study's legs."""
    out: Dict[str, Dict[date, List[Mapping[str, Any]]]] = {a: {} for a in study.arm_ids}
    if legs is None or legs.empty:
        return out
    df = legs[legs["study_id"] == study.study_id]
    for leg in df.to_dict("records"):
        arm = str(leg.get("arm"))
        day = _leg_day(leg)
        if arm not in out or day is None:
            continue
        out[arm].setdefault(day, []).append(leg)
    return out


def _day_return(legs_on_day: Iterable[Mapping[str, Any]]) -> Tuple[float, int, int, int]:
    """``(sum weight x net, legs counted, legs unmeasured, marked to market)``."""
    total, counted, unmeasured, marked = 0.0, 0, 0, 0
    for leg in legs_on_day:
        net, mtm = _leg_net(leg)
        w = _weight(leg)
        if net is None or w is None:
            unmeasured += 1
            continue
        total += w * net
        counted += 1
        marked += int(mtm)
    return total, counted, unmeasured, marked


def _paired_day_returns(
    x_legs: Iterable[Mapping[str, Any]], a_legs: Iterable[Mapping[str, Any]]
) -> Tuple[float, float, int, int, int]:
    """``(R_x, R_a, x legs counted, x marked to market, symbols dropped)`` for
    one session. A symbol with an unmeasurable leg (row_lost, unpriced, no
    weight) on EITHER side is dropped from BOTH sums, so an unmeasured leg is
    never silently a 0 against a measured partner."""
    def _by_sym(legs):
        out: Dict[str, List[Mapping[str, Any]]] = {}
        for leg in legs:
            out.setdefault(str(leg.get("symbol")).upper(), []).append(leg)
        return out

    xs, as_ = _by_sym(x_legs), _by_sym(a_legs)

    def _bad(legs):
        return any(_leg_net(l)[0] is None or _weight(l) is None for l in legs)

    drop = {sym for sym in set(xs) | set(as_) if _bad(xs.get(sym, ())) or _bad(as_.get(sym, ()))}
    keep_x = [l for sym, ls in xs.items() if sym not in drop for l in ls]
    keep_a = [l for sym, ls in as_.items() if sym not in drop for l in ls]
    rx, cx, _ux, mx = _day_return(keep_x)
    ra, _ca, _ua, _ma = _day_return(keep_a)
    return rx, ra, cx, mx, len(drop)


def _day_set(legs_on_day: Iterable[Mapping[str, Any]]) -> frozenset:
    """The (symbol, weight) decisions an arm made on a day (all legs, measured or not)."""
    out = set()
    for leg in legs_on_day:
        w = _weight(leg)
        out.add((str(leg.get("symbol")).upper(),
                 None if w is None else round(w, _WEIGHT_KEY_DECIMALS)))
    return frozenset(out)


def entry_agreement(
    by_arm_day: Mapping[str, Mapping[date, List[Mapping[str, Any]]]],
    study: RuleStudy,
    decisions: Optional[pd.DataFrame],
    today: date,
) -> Dict[str, Any]:
    """Jaccard overlap of arm A's simulated (symbol, ET session) entries with
    the live ``taken`` rows of ``entry_decisions`` (strategy main_pipeline),
    over the completed sessions since ``start_date``. Unavailable (rate None)
    when the decisions are unreadable or fewer than ``min_comparable_closes``
    live entries exist."""
    out: Dict[str, Any] = {
        "definition": "jaccard of arm A (symbol, ET session) entries vs live taken entry decisions",
        "rate": None, "matches": 0, "comparable": 0, "live_taken": 0, "shadow_entries": 0,
        "only_live": 0, "only_shadow": 0, "threshold": study.min_shadow_agreement,
        "min_comparable": study.min_comparable_closes, "reason": None,
    }
    if decisions is None:
        out["reason"] = "live entry decisions unreadable"
        return out
    live: set = set()
    if not decisions.empty:
        df = decisions
        if "strategy_id" in df.columns:
            df = df[df["strategy_id"] == "main_pipeline"]
        df = df[df["outcome"] == "taken"]
        lo, hi = study.start_date.isoformat(), today.isoformat()
        for sym, td in zip(df["symbol"], df["trading_date"]):
            if sym is None or td is None or pd.isna(td) or not (lo <= str(td) < hi):
                continue
            live.add((str(sym).upper(), str(td)))
    shadow = {
        (str(leg.get("symbol")).upper(), day.isoformat())
        for day, day_legs in by_arm_day.get(study.control_arm, {}).items()
        if study.start_date <= day < today
        for leg in day_legs
    }
    inter, union = live & shadow, live | shadow
    out.update(
        live_taken=len(live), shadow_entries=len(shadow), matches=len(inter), comparable=len(union),
        only_live=len(live - shadow), only_shadow=len(shadow - live),
    )
    if len(live) < study.min_comparable_closes:
        out["reason"] = f"{len(live)} live taken entries < {study.min_comparable_closes} needed"
        return out
    out["rate"] = len(inter) / len(union)
    return out


def _build_entry_report(
    study: RuleStudy,
    legs: pd.DataFrame,
    decisions: Optional[pd.DataFrame],
    today: date,
) -> Dict[str, Any]:
    by_arm_day = entry_day_legs(legs, study)
    leg_counts = _leg_counts(legs, study)
    weeks = weeks_elapsed(study, today)
    ctl = study.control_arm
    # Window: completed sessions since start; leg days on non-session dates in
    # the window are kept (a calendar gap never drops a leg).
    # A session counts only if the study left evidence it ran: any leg of the
    # study (any arm) entered or exited that session, or the live decision log
    # has any row (taken or skipped) for it. Sessions with no evidence (paused,
    # shadow step failed, daemon down; also quiet days with no candidates and
    # no exits) are reported as unobserved and stay out of D, ``planned_days``
    # and ``min_divergent_days``, instead of entering as zero-difference days.
    evidence = {d for arm_days in by_arm_day.values() for d in arm_days}
    if legs is not None and not legs.empty:
        for x in legs[legs["study_id"] == study.study_id].get("exit_ts", pd.Series(dtype=object)):
            xd = _et_date(x)
            if xd is not None:
                evidence.add(xd)
    if decisions is not None and not decisions.empty and "trading_date" in decisions.columns:
        sub = decisions["strategy_id"].eq("main_pipeline") if "strategy_id" in decisions.columns else True
        for td in decisions[sub]["trading_date"].dropna():
            try:
                evidence.add(date.fromisoformat(str(td)))
            except ValueError:
                continue
    window = set(session_days(study.start_date, today)) | {
        d for arm_days in by_arm_day.values() for d in arm_days if study.start_date <= d < today}
    days = sorted(d for d in window if d in evidence)
    unobserved = sorted(d for d in window if d not in evidence)
    today_excluded = sum(len(v) for arm_days in by_arm_day.values() for d, v in arm_days.items() if d >= today)

    div_days: Dict[str, int] = {}
    divergent_set: set = set()
    for arm in study.treatment_arms:
        n = 0
        for d in days:
            if _day_set(by_arm_day[arm].get(d, ())) != _day_set(by_arm_day[ctl].get(d, ())):
                n += 1
                divergent_set.add(d)
        div_days[arm] = n
    n_divergent_any = len(divergent_set)
    days_reached = len(days) >= int(study.planned_days or 0)
    div_reached = n_divergent_any >= int(study.min_divergent_days or 0)
    hard_stop = weeks >= study.hard_stop_weeks
    read_point = (days_reached and div_reached) or hard_stop
    agreement = entry_agreement(by_arm_day, study, decisions, today)
    row_lost_share = {
        arm: (c["row_lost"] / c["total"]) if c["total"] else None for arm, c in leg_counts.items()
    }
    day_set = set(days)
    n_entries = len({(str(leg.get("symbol")).upper(), d) for d, v in by_arm_day[ctl].items() for leg in v
                     if d in day_set})
    rep: Dict[str, Any] = {
        "kind": "entry",
        "study_id": study.study_id,
        "title": study.title,
        "doc_path": study.doc_path,
        "start_date": study.start_date.isoformat(),
        "today_et": today.isoformat(),
        "arms": dict(study.arms),
        "control_arm": ctl,
        "differences": {arm: profile_difference(study, arm) for arm in study.treatment_arms},
        "entries": n_entries,
        "sessions": len(days),
        "unobserved_sessions": len(unobserved),
        "planned_days": study.planned_days,
        "min_divergent_days": study.min_divergent_days,
        "legs_per_arm": leg_counts,
        "divergent_days_per_arm": div_days,
        "divergent_days_any_arm": n_divergent_any,
        "legs_entered_today_excluded": today_excluded,
        "weeks_elapsed": round(weeks, 2),
        "hard_stop_weeks": study.hard_stop_weeks,
        "row_lost_share": row_lost_share,
        "shadow_agreement": agreement,
        "read_point": bool(read_point),
        "read_point_reason": (
            "planned sessions and divergent days reached" if (days_reached and div_reached)
            else "hard stop reached" if hard_stop else None
        ),
        "results": None,
        "recommended_arm": None,
    }
    if not read_point:
        return rep  # progress only: no D, no mean, no verdict

    # Daily series for the control and every treatment arm.
    def _series(arm: str) -> Tuple[List[float], Dict[str, int]]:
        r: List[float] = []
        cnt = {"legs": 0, "unmeasured": 0, "marked_to_market": 0}
        for d in days:
            tot, c, u, m = _day_return(by_arm_day[arm].get(d, ()))
            r.append(tot)
            cnt["legs"] += c
            cnt["unmeasured"] += u
            cnt["marked_to_market"] += m
        return r, cnt

    def _paired(arm: str) -> Tuple[List[float], List[float], Dict[str, int]]:
        rx_l: List[float] = []
        ra_l: List[float] = []
        cnt = {"legs": 0, "unmeasured": 0, "marked_to_market": 0, "symbols_dropped": 0}
        for d in days:
            xl, al = by_arm_day[arm].get(d, ()), by_arm_day[ctl].get(d, ())
            rx, ra, c, m, dropped = _paired_day_returns(xl, al)
            rx_l.append(rx)
            ra_l.append(ra)
            cnt["legs"] += c
            cnt["marked_to_market"] += m
            cnt["symbols_dropped"] += dropped
            cnt["unmeasured"] += _day_return(xl)[2]
        return rx_l, ra_l, cnt

    wk = [_week_key(d) for d in days]
    r_a, _ = _series(ctl)
    week_sums_a = pd.Series(r_a).groupby(pd.Series(wk)).sum()
    loss_a = max(0.0, -float(week_sums_a.min())) if len(week_sums_a) else None
    infs: Dict[str, Dict[str, Any]] = {}
    series: Dict[str, Tuple[List[float], Dict[str, int]]] = {}
    for arm in study.treatment_arms:
        r_x, r_a_pair, cnt = _paired(arm)
        series[arm] = (r_x, cnt)
        dlist = [x - a for x, a in zip(r_x, r_a_pair)]
        infs[arm] = dict(
            sign_flip_lower_bound(
                dlist, wk, alpha=study.one_sided_alpha,
                draws=study.bootstrap_draws, seed=study.bootstrap_seed,
            ),
            d=dlist,
        )
    p_holm = holm_adjust({arm: infs[arm].get("p_value") for arm in study.treatment_arms})
    rate = agreement.get("rate")
    underpowered = not (days_reached and div_reached)
    results: Dict[str, Any] = {}
    adopt: List[Tuple[float, str]] = []
    for arm in study.treatment_arms:
        inf = infs[arm]
        week_d = pd.Series(inf["d"]).groupby(pd.Series(wk)).sum()
        worst_d = float(week_d.min()) if len(week_d) else None
        loss_d = None if worst_d is None else max(0.0, -worst_d)
        # Drawdown rule: the arm's worst week of summed D (its extra loss versus
        # A) may not exceed 1.5x arm A's own worst losing week of R_A. A control
        # that never lost a week therefore allows no losing week of D.
        dd_ok = (None if (loss_d is None or loss_a is None)
                 else bool(loss_d <= DRAWDOWN_MULTIPLE * loss_a + _DEGENERATE_STD))
        holm = p_holm[arm]
        reject = bool(holm is not None and holm <= study.one_sided_alpha)
        cnt = series[arm][1]
        res: Dict[str, Any] = {
            "difference": rep["differences"][arm],
            "days": inf["n"],
            "legs": cnt["legs"],
            "legs_unmeasured": cnt["unmeasured"],
            "symbols_dropped": cnt["symbols_dropped"],
            "marked_to_market": cnt["marked_to_market"],
            "divergent_days": div_days[arm],
            "mean_d": inf["mean"],
            "p_value": inf["p_value"],
            "p_holm": holm,
            "holm_reject": reject,
            "lower_bound": inf["lower_bound"],
            "lower_bound_level": 1.0 - study.one_sided_alpha,
            "clusters": inf["clusters"],
            "inference_note": inf["reason"],
            "worst_week_d": worst_d,
            "worst_week_control_r": (None if loss_a is None else float(week_sums_a.min())),
            "drawdown_ok": dd_ok,
            "row_lost_warning": bool((row_lost_share.get(arm) or 0.0) > ROW_LOST_WARN_SHARE
                                     or (row_lost_share.get(ctl) or 0.0) > ROW_LOST_WARN_SHARE),
        }
        if rate is None:
            res["verdict"] = None
            res["verdict_reason"] = f"shadow agreement unavailable: {agreement.get('reason')}"
        elif rate < study.min_shadow_agreement:
            res["verdict"] = VERDICT_SHADOW_INVALID
            res["verdict_reason"] = f"A-shadow agreement {rate:.1%} < {study.min_shadow_agreement:.0%}"
        elif underpowered:
            res["verdict"] = VERDICT_UNDERPOWERED
            res["verdict_reason"] = (
                f"hard stop with {len(days)} sessions / {n_divergent_any} divergent days "
                f"(< {study.planned_days} / {study.min_divergent_days}): not measured"
            )
        elif reject and dd_ok:
            res["verdict"] = VERDICT_ADOPT
            res["verdict_reason"] = "Holm-adjusted p rejects and worst week within the drawdown limit"
            adopt.append((float(inf["lower_bound"]) if inf["lower_bound"] is not None else 0.0, arm))
        elif inf["p_value"] is None:
            res["verdict"] = VERDICT_KEEP
            res["verdict_reason"] = (f"inference unavailable ({inf['reason']}); "
                                     "cannot adopt, keep the control value")
        elif reject:
            res["verdict"] = VERDICT_KEEP
            res["verdict_reason"] = (
                "Holm rejects but the drawdown rule fails"
                if dd_ok is False else "Holm rejects but the drawdown rule is unmeasurable"
            )
        else:
            res["verdict"] = VERDICT_KEEP
            res["verdict_reason"] = "decision rule not met; keep the control value"
        results[arm] = res
    rep["results"] = results
    if adopt:
        rep["recommended_arm"] = max(adopt)[1]
    return rep


def build_report(
    study: RuleStudy,
    legs: pd.DataFrame,
    real_closes: Optional[List[Mapping[str, Any]]],
    today: date,
    decisions: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """Progress, and at the read point the verdicts. ``decisions`` (the
    ``entry_decisions`` frame) is only read by entry studies; None = unreadable."""
    if study.kind == KIND_ENTRY:
        return _build_entry_report(study, legs, decisions, today)
    entries = entry_table(legs, study)
    cohort = entries[: study.planned_entries]
    weeks = weeks_elapsed(study, today)
    leg_counts = _leg_counts(legs, study)
    divergent = {arm: divergent_count(cohort, study, arm) for arm in study.treatment_arms}
    agreement = shadow_agreement(entries, study, real_closes, today)
    n_reached = len(entries) >= study.planned_entries
    div_reached = all(v >= study.min_divergent for v in divergent.values())
    hard_stop = weeks >= study.hard_stop_weeks
    read_point = (n_reached and div_reached) or hard_stop
    row_lost_share = {
        arm: (c["row_lost"] / c["total"]) if c["total"] else None for arm, c in leg_counts.items()
    }
    rep: Dict[str, Any] = {
        "study_id": study.study_id,
        "title": study.title,
        "doc_path": study.doc_path,
        "start_date": study.start_date.isoformat(),
        "today_et": today.isoformat(),
        "arms": dict(study.arms),
        "control_arm": study.control_arm,
        "entries": len(entries),
        "planned_entries": study.planned_entries,
        "min_divergent": study.min_divergent,
        "legs_per_arm": leg_counts,
        "divergent_pairs_in_cohort": divergent,
        "weeks_elapsed": round(weeks, 2),
        "hard_stop_weeks": study.hard_stop_weeks,
        "row_lost_share": row_lost_share,
        "shadow_agreement": agreement,
        "read_point": bool(read_point),
        "read_point_reason": (
            "planned entries and divergent pairs reached" if (n_reached and div_reached)
            else "hard stop reached" if hard_stop else None
        ),
        "results": None,
        "recommended_arm": None,
    }
    if not read_point:
        return rep  # progress only: no d, no mean, no verdict

    rate = agreement.get("rate")
    results: Dict[str, Any] = {}
    adopt: List[Tuple[float, str]] = []
    for arm in study.treatment_arms:
        p = arm_pairs(cohort, study, arm)
        inf = sign_flip_lower_bound(
            p["d"], p["weeks"], alpha=study.one_sided_alpha,
            draws=study.bootstrap_draws, seed=study.bootstrap_seed,
        )
        p5_x, p5_a = _pct(p["net_x"], TAIL_PCT), _pct(p["net_a"], TAIL_PCT)
        tail_ok = None if (p5_x is None or p5_a is None) else bool(p5_x >= p5_a - _DEGENERATE_STD)
        sum_hold_x = float(sum(p["hold_x"])) if p["hold_x"] else None
        res: Dict[str, Any] = {
            "multiple": float(study.arms[arm]),
            "pairs": inf["n"],
            "dropped": p["dropped"],
            "divergent": p["divergent"],
            "marked_to_market": p["marked_to_market"],
            "mean_d": inf["mean"],
            "lower_bound": inf["lower_bound"],
            "lower_bound_level": 1.0 - study.one_sided_alpha,
            "clusters": inf["clusters"],
            "inference_note": inf["reason"],
            "p5_arm": p5_x,
            "p5_control": p5_a,
            "tail_no_worse": tail_ok,
            "exploratory": {
                "mean_holding_days_arm": (sum_hold_x / len(p["hold_x"])) if p["hold_x"] else None,
                "mean_holding_days_control": (float(np.mean(p["hold_a"])) if p["hold_a"] else None),
                "net_per_capital_day_arm": (
                    float(sum(p["net_x"])) / sum_hold_x
                    if sum_hold_x is not None and sum_hold_x >= _DEGENERATE_STD else None
                ),
            },
            "row_lost_warning": bool((row_lost_share.get(arm) or 0.0) > ROW_LOST_WARN_SHARE
                                     or (row_lost_share.get(study.control_arm) or 0.0) > ROW_LOST_WARN_SHARE),
        }
        if rate is None:
            res["verdict"] = None
            res["verdict_reason"] = f"shadow agreement unavailable: {agreement.get('reason')}"
        elif rate < study.min_shadow_agreement:
            res["verdict"] = VERDICT_SHADOW_INVALID
            res["verdict_reason"] = (f"A-shadow agreement {rate:.1%} < "
                                     f"{study.min_shadow_agreement:.0%}")
        elif len(cohort) < study.planned_entries or divergent[arm] < study.min_divergent:
            # The same divergence count as the read-point test (row_lost excluded).
            res["verdict"] = VERDICT_UNDERPOWERED
            res["verdict_reason"] = (f"hard stop with {len(cohort)} entries / {divergent[arm]} divergent "
                                     f"(< {study.planned_entries} / {study.min_divergent}): not measured")
        elif inf["lower_bound"] is not None and inf["lower_bound"] > 0 and tail_ok:
            res["verdict"] = VERDICT_ADOPT
            res["verdict_reason"] = "lower bound > 0 and 5th-percentile trade no worse than control"
            adopt.append((float(inf["lower_bound"]), arm))
        elif inf["lower_bound"] is None:
            res["verdict"] = VERDICT_KEEP
            res["verdict_reason"] = (f"inference unavailable ({inf['reason']}); "
                                     "cannot adopt, keep the control value")
        else:
            res["verdict"] = VERDICT_KEEP
            res["verdict_reason"] = "decision rule not met; keep the control value"
        results[arm] = res
    rep["results"] = results
    if adopt:
        rep["recommended_arm"] = max(adopt)[1]
    return rep


def _fmt_pct(v: Any) -> str:
    return "n/a" if v is None else f"{100.0 * float(v):+.2f}%"


def _fmt_p(v: Any) -> str:
    return "n/a" if v is None else f"{float(v):.4f}"


def _format_entry_report(rep: Dict[str, Any]) -> str:
    ctl = rep["control_arm"]
    lines = [
        f"{rep['title']}  ({rep['study_id']}, doc {rep['doc_path']})",
        f"Start {rep['start_date']}, today {rep['today_et']} ET, {rep['weeks_elapsed']} of "
        f"{rep['hard_stop_weeks']} weeks. Control {ctl}; each arm changes one thing.",
        f"Observed ET sessions: {rep['sessions']} / {rep['planned_days']} planned "
        f"({rep['unobserved_sessions']} with no evidence the study ran, left out); "
        f"divergent days (any arm vs {ctl}): {rep['divergent_days_any_arm']} / {rep['min_divergent_days']} needed. "
        f"Arm {ctl} entries: {rep['entries']}.",
    ]
    if rep.get("legs_entered_today_excluded"):
        lines.append(f"  {rep['legs_entered_today_excluded']} legs entered today are left for tomorrow's read.")
    for arm, c in sorted(rep["legs_per_arm"].items()):
        share = rep["row_lost_share"].get(arm)
        diff = "control" if arm == ctl else rep["differences"].get(arm, "")
        div = "" if arm == ctl else f", {rep['divergent_days_per_arm'].get(arm, 0)} divergent days"
        lines.append(
            f"  arm {arm} [{diff}]: {c['total']} legs ({c['open']} open, {c['closed']} closed, "
            f"{c['row_lost']} row_lost{'' if share is None else f', {share:.0%}'}){div}"
        )
    ag = rep["shadow_agreement"]
    if ag["rate"] is None:
        lines.append(f"Shadow agreement: unavailable ({ag['reason']}).")
    else:
        lines.append(
            f"Shadow agreement: {ag['rate']:.1%} Jaccard of arm {ctl} vs live taken entries "
            f"({ag['matches']} shared of {ag['comparable']}; threshold {ag['threshold']:.0%})."
        )
    lines.append(
        f"  live taken entries: {ag['live_taken']}, arm {ctl} entries: {ag['shadow_entries']}, "
        f"only live: {ag['only_live']}, only shadow: {ag['only_shadow']}"
    )
    if rep.get("data_unavailable"):
        lines.append(f"DATA UNAVAILABLE: {rep['data_unavailable']}. Nothing computed or frozen; rerun.")
    if not rep["read_point"]:
        lines.append("Read point not reached: progress only (no differences, no verdict).")
        return "\n".join(lines)
    lines.append(f"READ POINT ({rep['read_point_reason']}).")
    if rep.get("read_pending"):
        lines.append(f"  READ PENDING, not frozen: {rep['read_pending']}. The next run tries again.")
    if rep.get("frozen_read_path"):
        lines.append(f"  Frozen read of {rep['today_et']} ET ({rep['frozen_read_path']}); later runs print this read.")
    if rep.get("frozen_read_error"):
        lines.append(f"  WARNING: {rep['frozen_read_error']}")
    for arm, r in sorted((rep["results"] or {}).items()):
        lines.append(
            f"  arm {arm} [{r['difference']}]: {r['legs']} legs over {r['days']} days, "
            f"divergent days {r['divergent_days']}, mean D {_fmt_pct(r['mean_d'])}/day"
        )
        lines.append(
            f"    p {_fmt_p(r['p_value'])}, Holm-adjusted p {_fmt_p(r['p_holm'])}; unadjusted "
            f"{r['lower_bound_level']:.1%} lower bound {_fmt_pct(r['lower_bound'])} "
            f"({r['clusters']} week clusters"
            + (f"; {r['inference_note']}" if r["inference_note"] else "") + ")"
        )
        dd = {True: "within limit", False: "EXCEEDS limit", None: "unmeasured"}[r["drawdown_ok"]]
        lines.append(
            f"    worst week of D {_fmt_pct(r['worst_week_d'])} vs control's worst week of R "
            f"{_fmt_pct(r['worst_week_control_r'])} (limit {DRAWDOWN_MULTIPLE:g}x): {dd}; "
            f"legs unmeasured {r['legs_unmeasured']} (symbol-days dropped from both sides: "
            f"{r['symbols_dropped']}); marked to market {r['marked_to_market']}"
        )
        if r["row_lost_warning"]:
            lines.append(f"    WARNING: row_lost above {ROW_LOST_WARN_SHARE:.0%} of legs.")
        lines.append(f"    verdict: {r['verdict']} ({r['verdict_reason']})")
    if rep["recommended_arm"]:
        lines.append(f"Recommended arm: {rep['recommended_arm']} (the operator decides).")
    return "\n".join(lines)


def format_report(rep: Dict[str, Any]) -> str:
    if rep.get("kind") == KIND_ENTRY:
        return _format_entry_report(rep)
    lines = [
        f"{rep['title']}  ({rep['study_id']}, doc {rep['doc_path']})",
        f"Start {rep['start_date']}, today {rep['today_et']} ET, {rep['weeks_elapsed']} of "
        f"{rep['hard_stop_weeks']} weeks. Arms: "
        + ", ".join(f"{a}={m:g}" for a, m in sorted(rep["arms"].items()))
        + f" (control {rep['control_arm']}).",
        f"Entries with legs: {rep['entries']} / {rep['planned_entries']} planned.",
    ]
    for arm, c in sorted(rep["legs_per_arm"].items()):
        share = rep["row_lost_share"].get(arm)
        lines.append(
            f"  arm {arm}: {c['total']} legs ({c['open']} open, {c['closed']} closed, "
            f"{c['row_lost']} row_lost{'' if share is None else f', {share:.0%}'})"
        )
    for arm, n in sorted(rep["divergent_pairs_in_cohort"].items()):
        lines.append(f"  divergent pairs {arm} vs {rep['control_arm']}: {n} / {rep['min_divergent']} needed")
    ag = rep["shadow_agreement"]
    if ag["rate"] is None:
        lines.append(f"Shadow agreement: unavailable ({ag['reason']}).")
    else:
        lines.append(
            f"Shadow agreement: {ag['rate']:.1%} ({ag['matches']}/{ag['comparable']}, "
            f"threshold {ag['threshold']:.0%})."
        )
    lines.append(
        f"  excluded non-rule real closes: {ag['excluded_non_rule_close']}, pending today: {ag['pending_today']}"
    )
    if rep.get("data_unavailable"):
        lines.append(f"DATA UNAVAILABLE: {rep['data_unavailable']}. Nothing computed or frozen; rerun.")
    if not rep["read_point"]:
        lines.append("Read point not reached: progress only (no differences, no verdict).")
        return "\n".join(lines)
    lines.append(f"READ POINT ({rep['read_point_reason']}).")
    if rep.get("read_pending"):
        lines.append(f"  READ PENDING, not frozen: {rep['read_pending']}. The next run tries again.")
    if rep.get("frozen_read_path"):
        lines.append(f"  Frozen read of {rep['today_et']} ET ({rep['frozen_read_path']}); later runs print this read.")
    if rep.get("frozen_read_error"):
        lines.append(f"  WARNING: {rep['frozen_read_error']}")
    for arm, r in sorted((rep["results"] or {}).items()):
        lines.append(
            f"  arm {arm} (x{r['multiple']:g}): pairs {r['pairs']}, divergent {r['divergent']}, "
            f"mean d {_fmt_pct(r['mean_d'])}, {r['lower_bound_level']:.1%} lower bound "
            f"{_fmt_pct(r['lower_bound'])} ({r['clusters']} week clusters"
            + (f"; {r['inference_note']}" if r["inference_note"] else "") + ")"
        )
        lines.append(
            f"    p5 arm {_fmt_pct(r['p5_arm'])} vs control {_fmt_pct(r['p5_control'])}; "
            f"dropped {r['dropped']}; marked to market {r['marked_to_market']}"
        )
        if r["row_lost_warning"]:
            lines.append(f"    WARNING: row_lost above {ROW_LOST_WARN_SHARE:.0%} of legs.")
        lines.append(f"    verdict: {r['verdict']} ({r['verdict_reason']})")
    if rep["recommended_arm"]:
        lines.append(f"Recommended arm: {rep['recommended_arm']} (the operator decides).")
    return "\n".join(lines)


def _load_real_closes() -> Optional[List[Mapping[str, Any]]]:
    try:
        from data.paper_account_store import PaperAccountStore

        rows = PaperAccountStore(readonly=True).get_full_closed_trades(limit=1_000_000)
        return [r for r in rows if str(r.get("strategy_id") or "") == "main_pipeline"]
    except Exception:  # noqa: BLE001 -- agreement reported as unavailable
        return None


def _load_entry_decisions(since: date) -> Tuple[Optional[pd.DataFrame], Optional[str]]:
    """``(decisions frame, None)`` or ``(None, reason)``: a strict read, so an
    unreadable log is never mistaken for an empty one."""
    try:
        from data.entry_decision_store import EntryDecisionStore

        df = EntryDecisionStore(readonly=True).read_frame(
            since_trading_date=since.isoformat(), strategy_id="main_pipeline", strict=True)
        return df, None
    except Exception as exc:  # noqa: BLE001 -- reported; never frozen as an empty read
        msg = str(exc).lower()
        if "unable to open database file" in msg or "no such table" in msg:
            # The decision log was never created: truthfully empty, not a failed
            # read. The entry study then has < min_comparable live entries, so
            # its agreement is unavailable and nothing is frozen either way.
            from data.entry_decision_store import FRAME_COLUMNS

            return pd.DataFrame(columns=FRAME_COLUMNS), None
        return None, f"live entry decisions unreadable: {type(exc).__name__}: {exc}"


def frozen_read_path(study: RuleStudy) -> Path:
    """Where a study's one read is kept once the read point is reached."""
    from settings import settings

    return Path(settings.OUTPUT_DIR) / "rule_studies" / f"{study.study_id}_read.json"


def read_pending_reason(rep: Mapping[str, Any]) -> Optional[str]:
    """Why a read-point report must not be frozen yet: the shadow agreement or
    an arm's verdict is unavailable (a transient gap, not a finding)."""
    ag = rep.get("shadow_agreement") or {}
    if ag.get("rate") is None:
        return f"shadow agreement unavailable: {ag.get('reason')}"
    for arm, r in sorted((rep.get("results") or {}).items()):
        if r.get("verdict") is None:
            return f"arm {arm} verdict unavailable: {r.get('verdict_reason')}"
    return None


def freeze_or_load_read(
    study: RuleStudy, rep: Dict[str, Any], path: Optional[Path] = None,
    *, data_unavailable: Optional[str] = None,
) -> Dict[str, Any]:
    """The pre-registered single read. The first report at the read point is
    written to ``path`` (atomically); every later run prints that frozen read
    instead of recomputing, so the verdict cannot drift as legs keep moving.
    Before the read point nothing is written. A frozen file that cannot be
    read is reported as such, never silently replaced. A report that could not
    load its data (``data_unavailable``) or whose agreement/verdict is
    unavailable is never frozen: it is marked ``read_pending`` and the next run
    tries again, so a transient failure cannot become the study's one read."""
    path = path or frozen_read_path(study)
    if path.exists():
        try:
            frozen = json.loads(path.read_text())
        except Exception as exc:  # noqa: BLE001
            out = dict(rep)
            out["results"], out["recommended_arm"] = None, None
            out["frozen_read_error"] = f"{path}: {exc}"
            return out
        frozen["frozen_read_path"] = str(path)
        return frozen
    if data_unavailable:
        out = dict(rep)
        out["results"], out["recommended_arm"] = None, None
        out["data_unavailable"] = data_unavailable
        if out.get("read_point"):
            out["read_pending"] = data_unavailable
        return out
    if not rep.get("read_point"):
        return rep
    pending = read_pending_reason(rep)
    if pending is not None:
        return dict(rep, read_pending=pending)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rep, default=str, indent=2))
        tmp.replace(path)
        rep = dict(rep, frozen_read_path=str(path))
    except Exception as exc:  # noqa: BLE001 -- still print the read; say it was not frozen
        rep = dict(rep, frozen_read_error=f"could not write {path}: {exc}")
    return rep


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--study", choices=sorted(s.study_id for s in RULE_STUDIES), default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    from data.rule_shadow_store import RuleShadowStore

    studies = [get_study(args.study)] if args.study else list(active_studies())
    legs_error: Optional[str] = None
    try:
        legs = RuleShadowStore(readonly=True).read_frame(strict=True)
    except Exception as exc:  # noqa: BLE001 -- reported; never frozen as an empty read
        legs, legs_error = pd.DataFrame(), f"shadow legs unreadable: {type(exc).__name__}: {exc}"
    real = _load_real_closes()
    base_unavailable = legs_error or (None if real is not None else "real main_pipeline closes unreadable")
    today = _today_et()
    entry_studies = [s for s in studies if s is not None and s.kind == KIND_ENTRY]
    decisions: Optional[pd.DataFrame] = None
    decisions_error: Optional[str] = None
    if entry_studies:
        decisions, decisions_error = _load_entry_decisions(min(s.start_date for s in entry_studies))
    reports = []
    for s in studies:
        if s is None:
            continue
        unavailable = base_unavailable
        if s.kind == KIND_ENTRY and unavailable is None:
            unavailable = decisions_error
        reports.append(freeze_or_load_read(
            s, build_report(s, legs, real, today, decisions), data_unavailable=unavailable))
    if args.json:
        print(json.dumps(reports, default=str, indent=2))
    else:
        print("\n\n".join(format_report(r) for r in reports) if reports else "No rule studies registered.")
    # Non-zero when a report could not load its data (never a silent empty read).
    return 2 if any(r.get("data_unavailable") for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
