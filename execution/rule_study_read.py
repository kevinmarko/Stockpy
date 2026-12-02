"""Importable core of the pre-registered rule-study read (``rule_shadow_legs``).

The pure report code behind ``scripts/rule_study_report.py``, kept here so the
Pilots API (``pilots/rule_studies.py``) can import it: this module never calls
``scripts._bootstrap.bootstrap()`` (no venv re-exec, no ``.env`` load). The
script stays the CLI (``bootstrap()``, ``main()``, ``format_report``) and
re-exports every name defined here. The full method for the five kinds (S2
exit studies: read point, cohort, paired d, sign-flip bound, tail, verdicts,
shadow agreement; S3 entry studies: observed sessions, market-adjusted daily
D, exact sign-flip p with Holm, divergent weeks, drawdown and row_lost rules,
entry agreement; S4 deferral studies: the deferral rows, marks by the S3
rule, paired d = B - A, the seeded sign-flip p and its mirror, report-only
ADOPT; S6 sizing studies: the sizing rows, d = 100k x (w_B - w_A) x r,
the seeded sign-flip lower bound, the weight guard, the weights-only
UNDERPOWERED; S5 exit-rules studies: S2's read with the arms differing in
the exit rule, every arm at k_act, no early read, an ADOPT writing one
paper-only key, D2 S5 PR 3) is
documented in that script's module docstring, the "Deferral studies",
"Sizing studies" and "Exit-rules studies" comments below and
``docs/experiments/``.

Read-only except :func:`freeze_or_load_read`, which writes the study's one
frozen read, and :func:`freeze_or_load_sleeve_read`, which writes the entry
study's separate frozen paper-sleeve read (:func:`build_sleeve_read`); both are
called only by the CLI. The API never calls them: it reads
the frozen file and passes ``compute_results=False`` to :func:`build_report`,
so a request can never compute a difference, a mean or a verdict.

Imports numpy, pandas, ``execution.rule_shadow`` and ``execution.rule_studies``.
"""
from __future__ import annotations

import bisect
import json
import copy
import logging
import math
import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from execution.rule_arm_voids import VOIDED_CLOSE_REASONS, is_rebase_voided, is_voided_entry
from execution.rule_shadow import STOP_ATR_CLOSE_REASON, TIME_STOP_CLOSE_REASON, leg_returns
from execution.rule_studies import (
    EXIT_RULES_MULTIPLE_KEY, EXIT_RULES_TIME_STOP_KEY, EXIT_RULES_TRAILING_KEY, KIND_DEFERRAL, KIND_ENTRY,
    KIND_EXIT_RULES, KIND_SIZING, RuleStudy, hard_stop_instant,
)

logger = logging.getLogger(__name__)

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


def _parse_instant(value: Any) -> Optional[datetime]:
    """An ISO-8601 instant as an aware-UTC ``datetime`` (naive = UTC), else
    None. The capacity log writes ``recorded_at`` as ``datetime.isoformat()``,
    so the stdlib parser reads every line a scalar ``pd.to_datetime`` would."""
    if isinstance(value, datetime):
        t = value
    elif isinstance(value, str) and value.strip():
        try:
            t = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)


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


def _cut_at_hard_stop(entries: List[Dict[str, Any]],
                      stop_at: Optional[pd.Timestamp]) -> Tuple[List[Dict[str, Any]], int]:
    """``(entries at or before the hard-stop instant, how many came after)``,
    keeping entry order; every entry and 0 when ``stop_at`` is None (the hard
    stop not reached, or its instant unknown)."""
    if stop_at is None:
        return list(entries), 0
    kept = [e for e in entries if e["source_entry_ts"] <= stop_at]
    return kept, len(entries) - len(kept)


def _hard_stop_disclosure(stop_at: pd.Timestamp, post_stop: int) -> Dict[str, Any]:
    return {
        "hard_stop_at": stop_at.isoformat(),
        "post_stop_entries_excluded": int(post_stop),
        "post_stop_note": ("entries made after the hard-stop instant (00:00 ET on the hard-stop date) are "
                           "outside the cohort: never measured, never waited on"),
    }


def _cut_sessions_at_hard_stop(days: List[date], study: Any,
                               hard_stop: bool) -> Tuple[List[date], int, Optional[pd.Timestamp]]:
    """An entry study's (S3) cut: ``(observed sessions at or before the
    hard-stop instant, how many came after, the instant)``. An ET session
    dated before the hard-stop date ran entirely before 00:00 ET on it; one on
    or after it did not (its legs are entered from 04:00 ET). Every session, 0
    and None when ``hard_stop`` is False or the instant is unknown."""
    stop_at = _ts(hard_stop_instant(study)) if hard_stop else None
    if stop_at is None:
        return list(days), 0, None
    stop_day = stop_at.tz_convert(_ET).date()
    kept = [d for d in days if d < stop_day]
    return kept, len(days) - len(kept), stop_at


def _entry_hard_stop_disclosure(stop_at: pd.Timestamp, post_stop_sessions: int) -> Dict[str, Any]:
    """:func:`_hard_stop_disclosure` for an entry study (S3), whose cohort unit
    is the observed session: ``post_stop_entries_excluded`` counts SESSIONS."""
    out = _hard_stop_disclosure(stop_at, post_stop_sessions)
    out["post_stop_note"] = ("observed sessions on or after the hard-stop date (after the hard-stop instant, "
                             "00:00 ET) are outside the read: their legs are never measured, never waited on")
    return out


def _coverage_through(today: date, stop_at: Optional[pd.Timestamp]) -> date:
    """The last ET date the coverage line counts live decisions for: the day
    before the hard-stop date once the cohort is cut there, else ``today``."""
    if stop_at is None:
        return today
    return min(today, stop_at.tz_convert(_ET).date() - timedelta(days=1))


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


def guard_blocked_counts(entries: Iterable[Mapping[str, Any]], cohort: Iterable[Mapping[str, Any]],
                         study: RuleStudy) -> Dict[str, Dict[str, int]]:
    """Per arm, a DISCLOSURE of the legs whose ATR stop the bad-price guard
    (``paper_entry_rules.STOP_MIN_PRICE_RATIO``: a long down more than 50%)
    blocked at least once: ``legs`` (all the study's entries), ``cohort`` (the
    read's cohort entries) and, for a treatment arm, ``cohort_pairs`` (cohort
    entries where the arm's or the control's leg was blocked).

    Such a leg is NOT a stop hit and is NOT dropped: it stays in its pair with
    its real later outcome (signal exit, or marked to market at its last
    price), exactly as the live rule holds the position. d, the bootstrap,
    the tail check and the verdict are unchanged; this count lets the reader
    see how many pairs the guard touched (``docs/experiments/s2_atr_stop.md``,
    "Guard-blocked stops")."""
    def _guard_blocked(leg: Optional[Mapping[str, Any]]) -> bool:
        # rule_shadow_legs.guard_blocked_cycles > 0 (NULL / missing: never blocked)
        n = None if leg is None else _finite(leg.get("guard_blocked_cycles"))
        return n is not None and n > 0

    entries, cohort = list(entries), list(cohort)
    out: Dict[str, Dict[str, int]] = {}
    for arm in study.arm_ids:
        c = {
            "legs": sum(1 for e in entries if _guard_blocked(e["arms"].get(arm))),
            "cohort": sum(1 for e in cohort if _guard_blocked(e["arms"].get(arm))),
        }
        if arm != study.control_arm:
            c["cohort_pairs"] = sum(
                1 for e in cohort
                if _guard_blocked(e["arms"].get(arm)) or _guard_blocked(e["arms"].get(study.control_arm)))
        out[arm] = c
    return out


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
# Primary metric (calendar time, amended 2026-11-24 before the start): for each
# arm a daily mark-to-market book over completed NYSE sessions,
#   book_arm(t) = sum over the arm's legs open on t of
#                 weight x (leg's return on t - beta_leg x SPY's return on t),
# and D_arm(t) = book_arm(t) - book_A(t). The legs are the ones each arm entered
# on the FIRST ``planned_days`` observed sessions (``RuleShadowStore.
# observed_sessions``: the study ran unpaused); at the hard stop with fewer, all
# of them made by then (operator, 2026-11-29: the sessions dated before the
# hard-stop date, i.e. at or before the 00:00 ET hard-stop instant; later ones
# are excluded and disclosed as ``post_stop_entries_excluded``). A leg's daily
# return comes from stored daily closes
# (``HistoricalStore.read_stored_bars``, no fetch): its entry session runs from
# the entry price to that session's close, its exit session from the previous
# close to the exit price, and the round-trip cost of the paper cost model is
# booked on the exit session. An open leg (or one that exits today) is marked
# at the close of the last COMPLETED session before today. beta_leg is
# estimated from the stored closes strictly before the entry session (120
# sessions, at least 60) and Vasicek-shrunk toward the read's cross-sectional
# mean beta (see ``vasicek_betas``); with too little
# history it is 1 and counted as ``beta_fallback``. D is summed by CALENDAR
# ISO week and sign-flipped over those week sums, so a factor move on one day
# lands in one week only: with whole-leg returns booked to the entry week,
# overlapping holds made neighbouring weeks share (beta - 1) x market and
# style moves, and the reviewer's null simulations rejected up to ~12%.
# A close is accepted only for sessions before today (today's stored bar may be
# a partial intraday bar). A missing close inside a symbol's stored range drops
# that symbol's leg-days from BOTH books of the pair (counted); a close past
# its last stored bar keeps the read pending only while that last bar is at
# most ``CLOSE_PENDING_GRACE_SESSIONS`` completed sessions old, so a symbol
# whose bars stopped never pends the read forever.

DRAWDOWN_MULTIPLE = 1.5
_WEIGHT_KEY_DECIMALS = 9
#: At most this many non-zero week clusters: the sign-flip p is exact (all
#: 2^k sign patterns); above it, the seeded Monte Carlo of ``sign_flip_lower_bound``.
EXACT_SIGN_FLIP_MAX_CLUSTERS = 16
_ZERO_CLUSTER_TOL = 1e-15
VERDICT_NOT_MEASURED = "NOT_MEASURED"
LOWER_BOUND_NOTE = "unadjusted display bound, not the test"
#: Per-leg beta: OLS of daily returns on SPY's over at most this many sessions
#: strictly before the entry session, at least ``BETA_MIN_SESSIONS``, then
#: Vasicek-shrunk toward the cross-sectional mean of the read's own legs when at
#: least ``BETA_VASICEK_MIN_LEGS`` legs have a beta (else unshrunk). Not toward 1:
#: a fixed pull toward 1 biases every beta of a high- or low-beta book the same
#: way, and with market drift that bias became a false edge for D and E (null
#: simulation, beta 1.5 + rally: D/E rejected 10% at 5% with 0.67 b + 0.33).
BETA_LOOKBACK_SESSIONS = 120
BETA_MIN_SESSIONS = 60
BETA_VASICEK_MIN_LEGS = 10
#: A close missing past a symbol's last stored bar pends the read only while
#: that last bar is at most this many completed sessions before today.
CLOSE_PENDING_GRACE_SESSIONS = 3
#: Calendar days of stored bars loaded before the start (covers the beta window).
_BARS_PRE_START_DAYS = 260
#: The leg key that marks a paper-sleeve position (its real entry fees, in
#: dollars). Shadow legs never carry it, so their book is unchanged. An open
#: sleeve leg whose fees are unknown (None) is not dropped: its cost is the
#: cost model's entry + exit estimate, as for a shadow leg, and the book
#: flags it ``fees_estimated`` (counted per arm, never a silent 0).
SLEEVE_ENTRY_FEES_KEY = "sleeve_entry_fees"


def _sleeve_open_cost(entry: Any, mark: Any, qty: Any, market_cap: Any, entry_fees: float) -> Optional[float]:
    """An open sleeve position's cost as a return on its entry notional: the
    entry fees it really paid plus the paper cost model's exit cost at
    ``mark``, negated. None when the notional or the cost model is unusable."""
    p0, px, q = _finite(entry), _finite(mark), _finite(qty)
    if p0 is None or px is None or q is None or p0 <= 0 or px <= 0 or q <= 0:
        return None
    notional = p0 * q
    if notional < _DEGENERATE_STD:
        return None
    try:
        from execution.cost_model import TieredCostModel

        mc = _finite(market_cap)
        sell = float(TieredCostModel().calculate_cost("sell", q, px, "market", mc if mc and mc > 0 else None)
                     ["total_dollars"])
    except Exception as exc:  # noqa: BLE001 -- cost unmeasured, never 0
        logger.warning("rule study: sleeve exit cost unavailable: %s", exc)
        return None
    cost = -(float(entry_fees) + sell) / notional
    return cost if math.isfinite(cost) else None


def session_days(start: date, end_exclusive: date) -> List[date]:
    """NYSE sessions in ``[start, end_exclusive)``. Weekends and, when the
    ``holidays`` calendar is importable, NYSE holidays are skipped; without
    the calendar every weekday counts. Used only to COUNT the sessions the
    study did not observe; the read itself runs on observed sessions."""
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


def _holm_order(pvals: Mapping[str, Optional[float]]) -> List[str]:
    """The one Holm step-down order shared by :func:`holm_adjust` and
    :func:`holm_thresholds`: available p ascending, ties by arm name."""
    return sorted((k for k, v in pvals.items() if v is not None), key=lambda k: (float(pvals[k]), k))


def holm_adjust(pvals: Mapping[str, Optional[float]]) -> Dict[str, Optional[float]]:
    """Holm step-down adjusted p-values. The family size is ALL the given
    arms: an arm whose p is unavailable stays in the family (conservative)
    and gets None; it can never be rejected."""
    m = len(pvals)
    out: Dict[str, Optional[float]] = {k: None for k in pvals}
    running = 0.0
    for rank, k in enumerate(_holm_order(pvals)):
        running = max(running, min(1.0, (m - rank) * float(pvals[k])))
        out[k] = running
    return out


def holm_thresholds(pvals: Mapping[str, Optional[float]], alpha: float) -> Dict[str, Optional[float]]:
    """Each arm's Holm step-down threshold ``alpha / (m - r)``, r = its 0-based
    rank in :func:`_holm_order`; arms with tied p all get the threshold of the
    first of them (the stricter one). None for an arm whose p is unavailable.
    m counts every arm, as in :func:`holm_adjust`."""
    m = len(pvals)
    out: Dict[str, Optional[float]] = {k: None for k in pvals}
    first_rank: Dict[float, int] = {}
    for rank, k in enumerate(_holm_order(pvals)):
        r = first_rank.setdefault(float(pvals[k]), rank)
        out[k] = float(alpha) / (m - r)
    return out


def _sign_patterns(k: int) -> np.ndarray:
    """All 2^k Rademacher sign vectors; the last row is all +1."""
    bits = (np.arange(2 ** k, dtype=np.int64)[:, None] >> np.arange(k, dtype=np.int64)[None, :]) & 1
    return bits.astype(float) * 2.0 - 1.0


def exact_sign_flip_p(cluster_sums: Iterable[float]) -> Optional[float]:
    """Exact one-sided sign-flip p of H0 (mean <= 0) from per-cluster sums:
    the share of the 2^k sign patterns of the non-zero sums whose total is at
    least the observed total (zero sums cannot change the total, so they are
    left out). None when no cluster is non-zero."""
    nz = np.asarray([float(c) for c in cluster_sums if abs(float(c)) > _ZERO_CLUSTER_TOL], dtype=float)
    k = int(len(nz))
    if k == 0:
        return None
    # Elementwise multiply-sum, not ``@`` (Accelerate BLAS FP warnings; same result).
    stats = (_sign_patterns(k) * nz[None, :]).sum(axis=1)
    obs = float(stats[-1])
    return float(np.count_nonzero(stats >= obs - _ZERO_CLUSTER_TOL)) / float(2 ** k)


def entry_sign_flip_test(
    d: List[float], clusters: List[str], *, alpha: float, draws: int, seed: int,
    exact_max_clusters: int = EXACT_SIGN_FLIP_MAX_CLUSTERS,
    lower_bound_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """The entry study's one-sided week-clustered sign-flip test of mean D <= 0.

    ``p_value`` is exact (enumerating every sign pattern of the non-zero week
    sums) when there are at most ``exact_max_clusters`` of them, else the
    seeded Monte Carlo p of :func:`sign_flip_lower_bound`. ``min_p`` is the
    smallest p the test can return with these clusters (2^-k exact,
    1/(draws+1) Monte Carlo). ``lower_bound`` is the centred, unadjusted
    wild-bootstrap bound of :func:`sign_flip_lower_bound`: a display number,
    not the test."""
    lb = (lower_bound_fn or sign_flip_lower_bound)(d, clusters, alpha=alpha, draws=draws, seed=seed)
    out: Dict[str, Any] = {
        "n": lb["n"], "mean": lb["mean"], "clusters": lb["clusters"], "nonzero_clusters": 0,
        "p_value": None, "p_method": None, "min_p": None,
        "lower_bound": lb["lower_bound"], "bound_note": lb["reason"], "reason": None,
    }
    if not d:
        out["reason"] = "no usable sessions"
        return out
    sums = pd.Series(np.asarray(d, dtype=float)).groupby(pd.Series(clusters)).sum().to_numpy(dtype=float)
    k = int(np.count_nonzero(np.abs(sums) > _ZERO_CLUSTER_TOL))
    out["nonzero_clusters"] = k
    if k == 0:
        out["reason"] = "no non-zero week clusters (D is 0 in every week)"
        return out
    if k <= int(exact_max_clusters):
        out.update(p_value=exact_sign_flip_p(sums), p_method="exact", min_p=2.0 ** -k)
        return out
    out.update(p_value=lb["p_value"], p_method="monte_carlo", min_p=1.0 / (int(draws) + 1))
    if lb["p_value"] is None:
        out["reason"] = lb["reason"]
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
        ("earnings_blackout_days", "earnings blackout days"),
    ):
        if getattr(x, attr) != getattr(a, attr):
            parts.append(f"{label} {_v(getattr(a, attr))} -> {_v(getattr(x, attr))}")
    return "; ".join(parts) if parts else "same as control"


def _leg_day(leg: Mapping[str, Any]) -> Optional[date]:
    """ET session of the leg's entry: its source entry (decision) time, else when it opened."""
    return _et_date(leg.get("source_entry_ts")) or _et_date(leg.get("opened_at"))


def _weight(leg: Mapping[str, Any]) -> Optional[float]:
    w = _finite(leg.get("weight"))
    return w if (w is not None and w >= 0.0) else None


def legs_from_start(legs: Optional[pd.DataFrame], study: RuleStudy) -> Optional[pd.DataFrame]:
    """The study's legs without those entered before its start instant
    (``rule_studies.study_starts_at``: a re-base cutoff inside the start
    session, S3 amendment 8). Such legs were opened under the arms' earlier
    definitions; they are never part of this study's read, its progress
    counts or its agreement. A leg whose entry time cannot be parsed is kept
    (its entry day decides, as before)."""
    from execution.rule_studies import study_rebased_at

    cut = study_rebased_at(study)
    if cut is None or legs is None or legs.empty or "source_entry_ts" not in legs.columns:
        return legs
    mine = (legs["study_id"] == study.study_id).to_numpy()
    if not mine.any():
        return legs
    ts = pd.to_datetime(legs["source_entry_ts"].to_numpy()[mine], utc=True, errors="coerce")
    before = np.zeros(len(legs), dtype=bool)
    before[mine] = np.asarray(~pd.isna(ts) & (ts < pd.Timestamp(cut)))
    return legs[~before] if before.any() else legs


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


class StoredCloses:
    """One symbol's stored daily closes keyed by ET session (``clean_closes``:
    non-finite / non-positive closes are not bars), COMPLETED sessions only:
    a bar dated ``today`` or later is ignored, since today's stored bar may be a
    partial intraday bar.

    :meth:`missing_kind` says whether a missing close is final (``"gap"``) or
    may still be stored (``"pending"``): only a session after the last stored
    bar while that bar is at most ``CLOSE_PENDING_GRACE_SESSIONS`` completed
    sessions old is pending, so a symbol whose bars stopped never pends forever.

    ``fresh_today`` (default ``today``) is the date that grace is counted to.
    A book pinned to an earlier ``today`` (the sleeve read pinned to the frozen
    shadow read's date) still counts it to the real date, so a bar that never
    arrives becomes a gap instead of pending forever."""

    def __init__(self, closes: Optional[pd.Series], today: date, fresh_today: Optional[date] = None) -> None:
        from execution.entry_decision_stats import clean_closes

        s = clean_closes(closes)
        self.today = today
        self.fresh_today = fresh_today or today
        self.closes: Dict[date, float] = {}
        for ts, v in s.items():
            d = pd.Timestamp(ts).date()
            if d < today:
                self.closes[d] = float(v)
        self.dates: List[date] = sorted(self.closes)
        self.last: Optional[date] = self.dates[-1] if self.dates else None
        self._fresh: Optional[bool] = None

    @property
    def available(self) -> bool:
        return bool(self.closes)

    def get(self, d: Optional[date]) -> Optional[float]:
        return None if d is None else self.closes.get(d)

    def missing_kind(self, d: Optional[date]) -> str:
        if d is None or self.last is None or d <= self.last:
            return "gap"
        if self._fresh is None:
            self._fresh = (len(session_days(self.last + timedelta(days=1), self.fresh_today))
                           <= CLOSE_PENDING_GRACE_SESSIONS)
        return "pending" if self._fresh else "gap"

    @classmethod
    def as_of(cls, src: Any, today: date, fresh_today: Optional[date] = None) -> "StoredCloses":
        """``src`` (a close series or a ``StoredCloses``) cut to the sessions
        before ``today``, with the pending grace counted to ``fresh_today``."""
        if not isinstance(src, StoredCloses):
            return cls(src, today, fresh_today)
        out = cls(None, today, fresh_today)
        out.closes = {d: v for d, v in src.closes.items() if d < today}
        out.dates = sorted(out.closes)
        out.last = out.dates[-1] if out.dates else None
        return out


def estimate_beta(sym: StoredCloses, spy: StoredCloses, entry_day: date) -> Optional[Tuple[float, float]]:
    """``(OLS beta, its sampling variance)`` of a leg's symbol vs SPY from
    stored closes strictly before ``entry_day``: returns between the last
    ``BETA_LOOKBACK_SESSIONS + 1`` dates both have a close on, at least
    ``BETA_MIN_SESSIONS`` returns. None when there is too little history or
    SPY's returns have no spread (the caller then uses 1 and counts it)."""
    i = bisect.bisect_left(sym.dates, entry_day)
    cand = sym.dates[max(0, i - 3 * (BETA_LOOKBACK_SESSIONS + 1)):i]
    common = [d for d in cand if d in spy.closes][-(BETA_LOOKBACK_SESSIONS + 1):]
    n = len(common) - 1
    if n < BETA_MIN_SESSIONS:
        return None
    a = np.asarray([sym.closes[d] for d in common], dtype=float)
    b = np.asarray([spy.closes[d] for d in common], dtype=float)
    ra, rb = a[1:] / a[:-1] - 1.0, b[1:] / b[:-1] - 1.0
    if float(np.std(rb)) < _DEGENERATE_STD:
        return None
    var_b = float(np.var(rb))
    beta = float(np.mean((ra - ra.mean()) * (rb - rb.mean())) / var_b)
    resid = (ra - ra.mean()) - beta * (rb - rb.mean())
    se2 = float(np.sum(resid ** 2) / (n - 2)) / (n * var_b)
    if not (math.isfinite(beta) and math.isfinite(se2)):
        return None
    return beta, se2


def vasicek_betas(raw: Mapping[Any, Optional[Tuple[float, float]]],
                  prior: Optional[Mapping[Any, Optional[Tuple[float, float]]]] = None) -> Dict[Any, Optional[float]]:
    """Vasicek shrinkage of each raw ``(beta, sampling variance)`` toward the
    cross-sectional mean of the given betas, with the cross-sectional variance
    of the true betas estimated by moments (``var(b) - mean(se2)``, floored at
    0). With fewer than ``BETA_VASICEK_MIN_LEGS`` betas the raw betas are kept.
    None stays None (no beta: the caller uses 1).

    ``prior`` (default ``raw``) is the cross-section the prior mean and
    variance come from: the sleeve read passes the shadow read's raw betas, so
    a (symbol, entry session) the shadow also holds gets exactly the shadow's
    beta, and any other key is shrunk toward the same prior."""
    have = {k: v for k, v in (raw if prior is None else prior).items() if v is not None}
    if len(have) < BETA_VASICEK_MIN_LEGS:
        return {k: (None if v is None else float(v[0])) for k, v in raw.items()}
    bs = np.asarray([v[0] for v in have.values()], dtype=float)
    se2 = np.asarray([v[1] for v in have.values()], dtype=float)
    prior_mean = float(bs.mean())
    tau2 = max(0.0, float(bs.var(ddof=1)) - float(se2.mean()))
    out: Dict[Any, Optional[float]] = {}
    for k, v in raw.items():
        if v is None:
            out[k] = None
            continue
        b, s2 = float(v[0]), float(v[1])
        den = tau2 + s2
        out[k] = prior_mean if den < _DEGENERATE_STD else (tau2 * b + s2 * prior_mean) / den
    return out


def _leg_book(
    leg: Mapping[str, Any], sym: StoredCloses, spy: StoredCloses, beta: float,
    cal: List[date], pos: Mapping[date, int], last_day: date,
) -> Dict[str, Any]:
    """One leg's daily contributions ``weight x (r_t - beta x s_t)`` over the
    sessions it is open, through ``last_day`` (the last completed session).

    ``values`` maps session -> contribution; ``span`` lists the sessions the
    leg is open in the book; ``dropped`` holds sessions whose leg close is
    missing (the symbol's leg-days are dropped from both books of a pair);
    ``spy_dropped`` sessions without a SPY return (dropped for every leg);
    ``pending`` is True when a missing close may still be stored;
    ``unmeasured`` names why the whole leg is out (row_lost, unpriced, ...);
    ``mtm`` is True for a leg marked at ``last_day``'s close (open, or exits
    today)."""
    out: Dict[str, Any] = {"values": {}, "span": [], "dropped": set(), "spy_dropped": set(),
                           "pending": False, "unmeasured": None, "mtm": False, "fees_estimated": False}
    w, p0, e = _weight(leg), _finite(leg.get("source_entry_price")), _leg_day(leg)
    status = leg.get("status")
    if status not in ("open", "closed"):
        out["unmeasured"] = str(status or "unknown status")
        return out
    if w is None or p0 is None or p0 <= 0:
        out["unmeasured"] = "no weight or entry price"
        return out
    if e is None or e not in pos or e > last_day:
        out["unmeasured"] = "entry session not in the calendar"
        return out
    closed_real = False
    end, end_px, cost = last_day, None, None
    if status == "closed":
        x, px, net = _et_date(leg.get("exit_ts")), _finite(leg.get("exit_price")), _finite(leg.get("net_ret"))
        if x is None or px is None or px <= 0 or net is None:
            out["unmeasured"] = "closed without exit date, price or net return"
            return out
        if x <= last_day:
            if x not in pos or x < e:
                out["unmeasured"] = "exit session not in the calendar"
                return out
            closed_real, end, end_px, cost = True, x, px, net - (px / p0 - 1.0)
    if not closed_real:
        out["mtm"] = True
        mark = sym.get(last_day)
        fees = _finite(leg.get(SLEEVE_ENTRY_FEES_KEY)) if SLEEVE_ENTRY_FEES_KEY in leg else None
        if SLEEVE_ENTRY_FEES_KEY in leg and status == "open" and (fees is None or fees < 0):
            # The real fees are unknown (unreadable store, a DB without the
            # column): never permanently unmeasurable, which would freeze the
            # arm with no sleeve check. Estimate both sides like a shadow leg.
            out["fees_estimated"] = True
        if SLEEVE_ENTRY_FEES_KEY in leg and status == "open" and not out["fees_estimated"]:
            # A paper-sleeve position: its entry fees were really paid (from the
            # store), only the exit cost is the cost model's estimate.
            if mark is not None:
                cost = _sleeve_open_cost(p0, mark, leg.get("qty"), leg.get("market_cap"), fees)
                if cost is None:
                    out["unmeasured"] = "exit cost unmeasured"
                    return out
        elif mark is not None:
            _g, net = leg_returns(p0, mark, qty=leg.get("qty"), market_cap=leg.get("market_cap"))
            if net is not None and math.isfinite(float(net)):
                cost = float(net) - (mark / p0 - 1.0)
    for i in range(pos[e], pos[end] + 1):
        t = cal[i]
        prev = cal[i - 1] if i > 0 else None
        out["span"].append(t)
        start_px = p0 if t == e else sym.get(prev)
        stop_px = end_px if (t == end and closed_real) else sym.get(t)
        s0, s1 = spy.get(prev), spy.get(t)
        kinds = []
        if s0 is None:
            kinds.append(("spy", spy.missing_kind(prev)))
        if s1 is None:
            kinds.append(("spy", spy.missing_kind(t)))
        if start_px is None:
            kinds.append(("sym", sym.missing_kind(prev)))
        if stop_px is None:
            kinds.append(("sym", sym.missing_kind(t)))
        if any(k == "pending" for _src, k in kinds):
            out["pending"] = True
        if any(src == "spy" for src, _k in kinds):
            out["spy_dropped"].add(t)
            continue
        if kinds:
            out["dropped"].add(t)
            continue
        v = w * ((stop_px / start_px - 1.0) - beta * (s1 / s0 - 1.0))
        if t == end and cost is not None:
            v += w * cost
        out["values"][t] = v
    return out


def _book_records(
    by_arm_day: Mapping[str, Mapping[date, List[Mapping[str, Any]]]], study: RuleStudy,
    read_days: List[date], leg_closes: Mapping[str, Any], spy: StoredCloses, today: date,
    *, beta_prior: Optional[Mapping[Tuple[str, date], Optional[Tuple[float, float]]]] = None,
) -> Dict[str, Any]:
    """Per arm, one record per leg entered on ``read_days``: its key
    (symbol, entry session), weight key, beta (and whether it fell back to 1)
    and :func:`_leg_book`. Also the book calendar (``cal_days``: the first
    read session through the last completed session before today)."""
    read_set = set(read_days)
    first = read_days[0] if read_days else None
    cal = session_days(first - timedelta(days=14), today) if first else []
    pos = {d: i for i, d in enumerate(cal)}
    last_day = cal[-1] if cal else None
    stored: Dict[str, StoredCloses] = {}
    unit_books: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    recs: Dict[str, List[Dict[str, Any]]] = {arm: [] for arm in study.arm_ids}
    todo: List[Tuple[str, Mapping[str, Any], str, date]] = []
    raw: Dict[Tuple[str, date], Optional[Tuple[float, float]]] = {}
    for arm in study.arm_ids:
        for d, legs_on_day in sorted(by_arm_day.get(arm, {}).items()):
            if d not in read_set:
                continue
            for leg in legs_on_day:
                sym_name = str(leg.get("symbol")).upper()
                if sym_name not in stored:
                    got = leg_closes.get(sym_name)
                    stored[sym_name] = got if isinstance(got, StoredCloses) else StoredCloses(got, today)
                if (sym_name, d) not in raw:
                    raw[(sym_name, d)] = estimate_beta(stored[sym_name], spy, d)
                todo.append((arm, leg, sym_name, d))
    betas = vasicek_betas(raw, prior=beta_prior)
    for arm, leg, sym_name, d in todo:
        sym = stored[sym_name]
        key = (sym_name, d)
        beta = betas[key]
        w = _weight(leg)
        if last_day is None:
            book = {"values": {}, "span": [], "dropped": set(), "spy_dropped": set(),
                    "pending": False, "unmeasured": "no completed session", "mtm": False,
                    "fees_estimated": False}
        elif w is None:
            book = _leg_book(leg, sym, spy, 1.0 if beta is None else beta, cal, pos, last_day)
        else:
            # The arms mostly hold the same legs at different weights, and a
            # leg's contributions are linear in its weight: build the
            # unit-weight book once per leg and scale it.
            ukey = (key, leg.get("status"), str(leg.get("exit_ts")), _finite(leg.get("exit_price")),
                    _finite(leg.get("net_ret")), _finite(leg.get("source_entry_price")),
                    _finite(leg.get("qty")), _finite(leg.get("market_cap")),
                    SLEEVE_ENTRY_FEES_KEY in leg, _finite(leg.get(SLEEVE_ENTRY_FEES_KEY)))
            if ukey not in unit_books:
                unit_books[ukey] = _leg_book(dict(leg, weight=1.0), sym, spy,
                                             1.0 if beta is None else beta, cal, pos, last_day)
            ub = unit_books[ukey]
            book = dict(ub, values={t: w * v for t, v in ub["values"].items()})
        recs[arm].append({
            "key": key, "sym": sym_name,
            "wkey": None if w is None else round(w, _WEIGHT_KEY_DECIMALS),
            "beta": beta, "beta_fallback": beta is None, "book": book, "leg": leg,
        })
    cal_days = [d for d in cal if first is not None and d >= first]
    return {"recs": recs, "cal_days": cal_days, "cal": cal}


def _pair_parts(recs_x: List[Dict[str, Any]], recs_a: List[Dict[str, Any]], cal_days: List[date],
                *, by_key: bool = False, drop_syms: frozenset = frozenset()) -> Dict[str, Any]:
    """The pairwise drops behind :func:`_paired_book` and the sleeve read's
    :func:`_sleeve_pair`: a leg unmeasured on either side (or of a symbol in
    ``drop_syms``) drops its (symbol, entry session) from both books; a
    missing leg close drops that symbol's leg-days on that session from both
    books; a session without a SPY return is dropped from every leg.

    DIVERGENT legs: with ``by_key`` False (the shadow) a leg whose (key,
    weight) the other side lacks, so a weight-only difference diverges; with
    ``by_key`` True (the paper sleeves, whose weights are fill notional over
    cash and differ by fill noise on a shared name) a leg whose (symbol, entry
    session) the other side lacks.

    ``affected`` (a leg whose evidence is lost): wholly dropped, or missing a
    leg close; on the shadow path also any leg open across a session without
    a SPY return. On the sleeve path (``by_key``) a SPY gap only drops those
    leg-days (from every leg alike), it does not lose the whole leg."""
    both = recs_x + recs_a
    lost_keys = {r["key"] for r in both if r["book"]["unmeasured"] or r["sym"] in drop_syms}
    lost_days = {(r["sym"], t) for r in both for t in r["book"]["dropped"]}
    spy_days = {t for r in both for t in r["book"]["spy_dropped"]}

    def _book(recs):
        out = dict.fromkeys(cal_days, 0.0)
        for r in recs:
            if r["key"] in lost_keys:
                continue
            for t, v in r["book"]["values"].items():
                if (r["sym"], t) not in lost_days and t in out:
                    out[t] += v
        return out

    def _affected(r):
        if by_key:
            return r["key"] in lost_keys or any((r["sym"], t) in lost_days for t in r["book"]["span"])
        return (r["key"] in lost_keys
                or any((r["sym"], t) in lost_days or t in spy_days for t in r["book"]["span"]))

    if by_key:
        keys_x, keys_a = {r["key"] for r in recs_x}, {r["key"] for r in recs_a}
        div_x = [r for r in recs_x if r["key"] not in keys_a]
        div_a = [r for r in recs_a if r["key"] not in keys_x]
    else:
        set_x = {(r["key"], r["wkey"]) for r in recs_x}
        set_a = {(r["key"], r["wkey"]) for r in recs_a}
        div_x = [r for r in recs_x if (r["key"], r["wkey"]) not in set_a]
        div_a = [r for r in recs_a if (r["key"], r["wkey"]) not in set_x]
    return {"lost_keys": lost_keys, "lost_days": lost_days, "spy_days": spy_days, "book": _book,
            "affected": _affected, "div_x": div_x, "div_a": div_a,
            "bx": _book(recs_x), "ba": _book(recs_a)}


def _paired_book(recs_x: List[Dict[str, Any]], recs_a: List[Dict[str, Any]],
                 cal_days: List[date]) -> Dict[str, Any]:
    """D(t) = book_X(t) - book_A(t) with the pairwise drops of
    :func:`_pair_parts` (divergence by (key, weight)). Also the lost-evidence
    counts over the DIVERGENT legs (arm-only legs, or legs whose weight
    differs from the control's) of each side: ``lost_share_*`` = ``lost_*`` /
    ``divergent_*`` (None with no divergent leg on that side). The shadow
    read's pair."""
    p = _pair_parts(recs_x, recs_a, cal_days)
    lost_keys, lost_days, spy_days = p["lost_keys"], p["lost_days"], p["spy_days"]
    bx, ba, div_x, div_a = p["bx"], p["ba"], p["div_x"], p["div_a"]

    def _dropped_leg_days(recs):
        return sum(1 for r in recs if r["key"] not in lost_keys for t in r["book"]["span"]
                   if (r["sym"], t) in lost_days or t in spy_days)

    lost_x = sum(1 for r in div_x if p["affected"](r))
    lost_a = sum(1 for r in div_a if p["affected"](r))

    return {
        "d": [bx[t] - ba[t] for t in cal_days],
        "legs": sum(1 for r in recs_x if r["key"] not in lost_keys),
        "legs_unmeasured": sum(1 for r in recs_x if r["book"]["unmeasured"]),
        "leg_days_dropped": _dropped_leg_days(recs_x) + _dropped_leg_days(recs_a),
        "beta_fallback": sum(1 for r in recs_x if r["beta_fallback"]),
        "marked_to_market": sum(1 for r in recs_x if r["book"]["mtm"] and r["key"] not in lost_keys),
        "divergent_legs": len(div_x) + len(div_a),
        "lost_share_arm": (lost_x / len(div_x)) if div_x else None,
        "lost_share_control": (lost_a / len(div_a)) if div_a else None,
        "lost_arm": lost_x,
        "lost_control": lost_a,
        "divergent_arm": len(div_x),
        "divergent_control": len(div_a),
    }


def _own_book(recs: List[Dict[str, Any]], cal_days: List[date]) -> List[float]:
    """An arm's own book (its own drops only): the drawdown rule's R_A."""
    lost_keys = {r["key"] for r in recs if r["book"]["unmeasured"]}
    lost_days = {(r["sym"], t) for r in recs for t in r["book"]["dropped"]}
    out = dict.fromkeys(cal_days, 0.0)
    for r in recs:
        if r["key"] in lost_keys:
            continue
        for t, v in r["book"]["values"].items():
            if (r["sym"], t) not in lost_days and t in out:
                out[t] += v
    return [out[t] for t in cal_days]


def _sizing_only_floor(study: RuleStudy, arm: str) -> Optional[float]:
    """The arm's regime size floor when it differs from the control ONLY in
    that floor (a scalar multiple of the control, like D and E), else None."""
    a, x = study.entry_profiles[study.control_arm], study.entry_profiles[arm]
    same = all(getattr(a, f) == getattr(x, f) for f in (
        "max_new_entries_per_day", "max_positions_per_sector", "max_runup_20d", "regime_veto",
        "earnings_blackout_days"))
    return float(x.regime_size_floor) if same and x.regime_size_floor != a.regime_size_floor else None


def recommend_arm(study: RuleStudy, results: Mapping[str, Mapping[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """``(recommended arm, note)`` among the ADOPT arms: the smallest
    Holm-adjusted p, then the smaller |mean D| (closer to the control), then
    the arm letter. A sizing-only arm (see :func:`_sizing_only_floor`) may be
    recommended only if every sizing-only arm between it and the control (a
    floor nearer the control's, same direction) is also ADOPT: E needs D."""
    ctl_floor = float(study.entry_profiles[study.control_arm].regime_size_floor)
    adopt = [a for a, r in results.items() if r.get("verdict") == VERDICT_ADOPT]
    notes = []
    eligible = []
    for arm in adopt:
        f = _sizing_only_floor(study, arm)
        if f is not None:
            nearer = [b for b in results if b != arm and (fb := _sizing_only_floor(study, b)) is not None
                      and (fb - ctl_floor) * (f - ctl_floor) > 0 and abs(fb - ctl_floor) < abs(f - ctl_floor)]
            missing = [b for b in nearer if results[b].get("verdict") != VERDICT_ADOPT]
            if missing:
                notes.append(f"arm {arm} not recommended: arm(s) {', '.join(sorted(missing))} with a regime "
                             "floor nearer the control are not ADOPT")
                continue
        eligible.append(arm)
    if not eligible:
        return None, ("; ".join(notes) or None)
    best = min(eligible, key=lambda a: (float(results[a]["p_holm"]), abs(float(results[a]["mean_d"])), a))
    return best, ("; ".join(notes) or None)


def _day_set(legs_on_day: Iterable[Mapping[str, Any]]) -> frozenset:
    """The (symbol, weight) decisions an arm made on a day (all legs, measured
    or not). Two arms diverge on a day when these sets differ, so for the
    sizing-only arms (regime floor, no regime sizing) a weight-only difference
    IS a divergence."""
    out = set()
    for leg in legs_on_day:
        w = _weight(leg)
        out.add((str(leg.get("symbol")).upper(),
                 None if w is None else round(w, _WEIGHT_KEY_DECIMALS)))
    return frozenset(out)


def _parse_observed(observed: Iterable[Any], study: RuleStudy, today: date) -> List[date]:
    """Observed ET sessions (date strings or dates) inside ``[start_date, today)``."""
    out = set()
    for s in observed:
        try:
            d = s if isinstance(s, date) and not isinstance(s, datetime) else date.fromisoformat(str(s)[:10])
        except ValueError:
            continue
        if study.start_date <= d < today:
            out.add(d)
    return sorted(out)


def entry_agreement(
    by_arm_day: Mapping[str, Mapping[date, List[Mapping[str, Any]]]],
    study: RuleStudy,
    decisions: Optional[pd.DataFrame],
    observed_days: Iterable[date],
) -> Dict[str, Any]:
    """Jaccard overlap of arm A's simulated (symbol, ET session) entries with
    the live ``taken`` rows of ``entry_decisions`` (strategy main_pipeline),
    both restricted to the OBSERVED sessions. Unavailable (rate None) when the
    decisions are unreadable (``unreadable``) or fewer than
    ``min_agreement_entries`` live taken entries fall in observed sessions
    (``insufficient_entries``)."""
    need = int(study.min_agreement_entries or study.min_comparable_closes)
    out: Dict[str, Any] = {
        "definition": ("jaccard of arm A (symbol, ET session) entries vs live taken entry decisions, "
                       "observed sessions only"),
        "rate": None, "matches": 0, "comparable": 0, "live_taken": 0, "shadow_entries": 0,
        "only_live": 0, "only_shadow": 0, "threshold": study.min_shadow_agreement,
        "min_entries": need, "reason": None, "unreadable": False, "insufficient_entries": False,
    }
    if decisions is None:
        out["reason"] = "live entry decisions unreadable"
        out["unreadable"] = True
        return out
    obs = {d.isoformat() for d in observed_days}
    live: set = set()
    if not decisions.empty:
        df = decisions
        if "strategy_id" in df.columns:
            df = df[df["strategy_id"] == "main_pipeline"]
        if "decided_at" in df.columns:
            # A live decision before the study's start instant (a re-base
            # cutoff inside the start session) has no arm-A leg by design.
            from execution.rule_studies import study_rebased_at

            cut = study_rebased_at(study)
            if cut is not None:
                dts = pd.to_datetime(df["decided_at"], utc=True, errors="coerce")
                df = df[~(dts.notna() & (dts < pd.Timestamp(cut)))]
        df = df[df["outcome"] == "taken"]
        for sym, td in zip(df["symbol"], df["trading_date"]):
            if sym is None or td is None or pd.isna(td) or str(td)[:10] not in obs:
                continue
            live.add((str(sym).upper(), str(td)[:10]))
    shadow = {
        (str(leg.get("symbol")).upper(), day.isoformat())
        for day, day_legs in by_arm_day.get(study.control_arm, {}).items()
        if day.isoformat() in obs
        for leg in day_legs
    }
    inter, union = live & shadow, live | shadow
    out.update(
        live_taken=len(live), shadow_entries=len(shadow), matches=len(inter), comparable=len(union),
        only_live=len(live - shadow), only_shadow=len(shadow - live),
    )
    if len(live) < need:
        out["reason"] = f"{len(live)} live taken entries in observed sessions < {need} needed"
        out["insufficient_entries"] = True
        return out
    out["rate"] = len(inter) / len(union)
    return out


def _divergence(by_arm_day, study: RuleStudy, days: List[date]) -> Tuple[Dict[str, int], Dict[str, int]]:
    """Per treatment arm: (divergent observed sessions, divergent ISO weeks).
    A session is divergent for an arm when its (symbol, weight) entry set
    differs from the control's; a week is divergent when any of its observed
    sessions is."""
    ctl = study.control_arm
    div_days: Dict[str, int] = {}
    div_weeks: Dict[str, int] = {}
    for arm in study.treatment_arms:
        dd = [d for d in days if _day_set(by_arm_day[arm].get(d, ())) != _day_set(by_arm_day[ctl].get(d, ()))]
        div_days[arm] = len(dd)
        div_weeks[arm] = len({_week_key(d) for d in dd})
    return div_days, div_weeks


def _build_entry_core(
    study: RuleStudy,
    legs: pd.DataFrame,
    decisions: Optional[pd.DataFrame],
    today: date,
    observed_sessions: Optional[Iterable[Any]] = None,
    observed_error: Optional[str] = None,
    benchmark: Optional[pd.Series] = None,
    *,
    leg_closes: Optional[Mapping[str, Any]] = None,
    compute_results: bool = True,
    weeks_elapsed_fn: Callable[[RuleStudy, date], float] = weeks_elapsed,
    lower_bound_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    legs = legs_from_start(legs, study)
    by_arm_day = entry_day_legs(legs, study)
    leg_counts = _leg_counts(legs, study)
    weeks = weeks_elapsed_fn(study, today)
    ctl = study.control_arm
    hard_stop = weeks >= study.hard_stop_weeks
    row_lost_share = {
        arm: (c["row_lost"] / c["total"]) if c["total"] else None for arm, c in leg_counts.items()
    }
    today_excluded = sum(len(v) for arm_days in by_arm_day.values() for d, v in arm_days.items() if d >= today)
    rep: Dict[str, Any] = {
        "kind": "entry",
        "study_id": study.study_id,
        "title": study.title,
        "doc_path": study.doc_path,
        "start_date": study.start_date.isoformat(),
        **freeze_identity(study),
        "today_et": today.isoformat(),
        "arms": dict(study.arms),
        "control_arm": ctl,
        "differences": {arm: profile_difference(study, arm) for arm in study.treatment_arms},
        "entries": None,
        "sessions": None,
        "read_sessions": None,
        "read_window": None,
        "sessions_unavailable": None,
        "unobserved_sessions": None,
        "legs_outside_observed_sessions": None,
        "planned_days": study.planned_days,
        "min_divergent_weeks": study.min_divergent_weeks,
        "legs_per_arm": leg_counts,
        "divergent_days_per_arm": None,
        "divergent_weeks_per_arm": None,
        "legs_entered_today_excluded": today_excluded,
        "weeks_elapsed": round(weeks, 2),
        "hard_stop_weeks": study.hard_stop_weeks,
        "hard_stop": bool(hard_stop),
        "row_lost_share": row_lost_share,
        "max_row_lost_share": study.max_row_lost_share,
        "benchmark_symbol": study.benchmark_symbol,
        "shadow_agreement": None,
        "read_point": bool(hard_stop),
        "read_point_reason": "hard stop reached" if hard_stop else None,
        "results": None,
        "recommended_arm": None,
    }
    if observed_sessions is None:
        # Which sessions the study ran is unknown: no session counts, no D,
        # nothing frozen (the read stays pending even at the hard stop).
        rep["sessions_unavailable"] = observed_error or "observed sessions unavailable"
        rep["shadow_agreement"] = entry_agreement(by_arm_day, study, decisions, [])
        return rep

    days = _parse_observed(observed_sessions, study, today)
    # Fixed n: the read uses the FIRST planned_days observed sessions only (all
    # of them at the hard stop when there are fewer), so later sessions can
    # never enter or move it. At the hard stop "all of them" is all of them AT
    # the hard stop (operator, 2026-11-29, as S4/S6): a session on or after
    # the hard-stop date never enters the read, so a read still pending past
    # the stop cannot fill a window the stop left short. Before the hard stop
    # nothing is cut. ``sessions``, ``unobserved_sessions`` and
    # ``legs_outside_observed_sessions`` stay collection counts over
    # [start, today): the shadow keeps collecting until the read freezes.
    planned = int(study.planned_days or 0)
    eligible_days, post_stop, stop_at = _cut_sessions_at_hard_stop(days, study, hard_stop)
    read_days = _fixed_read_days(study, eligible_days)
    day_set = set(days)
    unobserved = [d for d in session_days(study.start_date, today) if d not in day_set]
    outside = sum(len(v) for arm_days in by_arm_day.values() for d, v in arm_days.items()
                  if study.start_date <= d < today and d not in day_set)
    div_days, div_weeks = _divergence(by_arm_day, study, read_days)
    days_reached = bool(planned) and len(eligible_days) >= planned
    read_point = days_reached or hard_stop
    agreement = entry_agreement(by_arm_day, study, decisions, read_days)
    read_set = set(read_days)
    rep.update(
        entries=len({(str(leg.get("symbol")).upper(), d) for d, v in by_arm_day[ctl].items() for leg in v
                     if d in read_set}),
        sessions=len(days),
        read_sessions=len(read_days),
        read_window=([read_days[0].isoformat(), read_days[-1].isoformat()] if read_days else None),
        unobserved_sessions=len(unobserved),
        legs_outside_observed_sessions=outside,
        divergent_days_per_arm=div_days,
        divergent_weeks_per_arm=div_weeks,
        shadow_agreement=agreement,
        read_point=bool(read_point),
        read_point_reason=(
            "planned observed sessions reached" if days_reached
            else "hard stop reached" if hard_stop else None
        ),
    )
    if stop_at is not None:
        rep.update(_entry_hard_stop_disclosure(stop_at, post_stop))
    if not read_point:
        return rep  # progress only: no D, no mean, no verdict
    if not compute_results:
        rep["results_computed"] = False  # the API path: read point only, no D, no verdict
        return rep

    spy = benchmark if isinstance(benchmark, StoredCloses) else StoredCloses(benchmark, today)
    has_legs = any(by_arm_day[arm].get(d) for arm in study.arm_ids for d in read_days)
    if has_legs and not spy.available:
        rep["benchmark_unavailable"] = f"no stored {study.benchmark_symbol} closes: legs cannot be market-adjusted"
        return rep
    if has_legs and leg_closes is None:
        rep["benchmark_unavailable"] = "leg symbols' stored closes unavailable: the daily book cannot be built"
        return rep
    books = _book_records(by_arm_day, study, read_days, leg_closes or {}, spy, today)
    recs, cal_days = books["recs"], books["cal_days"]
    pending = sum(1 for arm in study.arm_ids for r in recs[arm] if r["book"]["pending"])
    rep["book"] = {
        "calendar_sessions": len(cal_days),
        "calendar_window": ([cal_days[0].isoformat(), cal_days[-1].isoformat()] if cal_days else None),
        "legs": {arm: len(recs[arm]) for arm in study.arm_ids},
        "beta_fallback": {arm: sum(1 for r in recs[arm] if r["beta_fallback"]) for arm in study.arm_ids},
        "legs_unmeasured": {arm: sum(1 for r in recs[arm] if r["book"]["unmeasured"]) for arm in study.arm_ids},
        "legs_pending": pending,
    }
    if pending:
        rep["benchmark_unavailable"] = (
            f"{pending} legs need a close that is not stored yet (after the symbol's or "
            f"{study.benchmark_symbol}'s last stored bar)")
        return rep

    wk = [_week_key(d) for d in cal_days]
    r_a = _own_book(recs[ctl], cal_days)
    week_sums_a = pd.Series(r_a, dtype=float).groupby(pd.Series(wk, dtype=object)).sum()
    loss_a = max(0.0, -float(week_sums_a.min())) if len(week_sums_a) else None
    infs: Dict[str, Dict[str, Any]] = {}
    counts: Dict[str, Dict[str, Any]] = {}
    for arm in study.treatment_arms:
        counts[arm] = _paired_book(recs[arm], recs[ctl], cal_days)
        infs[arm] = dict(
            entry_sign_flip_test(counts[arm]["d"], wk, alpha=study.one_sided_alpha,
                                 draws=study.bootstrap_draws, seed=study.bootstrap_seed,
                                 lower_bound_fn=lower_bound_fn),
            d=counts[arm]["d"],
        )
    pvals = {arm: infs[arm].get("p_value") for arm in study.treatment_arms}
    p_holm = holm_adjust(pvals)
    thresholds = holm_thresholds(pvals, study.one_sided_alpha)
    rate = agreement.get("rate")
    max_lost = float(study.max_row_lost_share) if study.max_row_lost_share is not None else None
    min_weeks = int(study.min_divergent_weeks or 0)
    results: Dict[str, Any] = {}
    for arm in study.treatment_arms:
        inf = infs[arm]
        cnt = counts[arm]
        week_d = pd.Series(inf["d"], dtype=float).groupby(pd.Series(wk, dtype=object)).sum()
        worst_d = float(week_d.min()) if len(week_d) else None
        loss_d = None if worst_d is None else max(0.0, -worst_d)
        # Drawdown rule: the arm's worst calendar week of summed D may not
        # exceed 1.5x arm A's own worst losing calendar week of its book. A
        # control that never lost a week therefore allows no losing week of D.
        dd_ok = (None if (loss_d is None or loss_a is None)
                 else bool(loss_d <= DRAWDOWN_MULTIPLE * loss_a + _DEGENERATE_STD))
        holm = p_holm[arm]
        thr = thresholds[arm]
        reject = bool(holm is not None and holm <= study.one_sided_alpha)
        shares = [s for s in (cnt["lost_share_arm"], cnt["lost_share_control"]) if s is not None]
        lost_share = max(shares) if shares else None
        lost_bad = bool(max_lost is not None and lost_share is not None and lost_share > max_lost)
        res: Dict[str, Any] = {
            "difference": rep["differences"][arm],
            "days": inf["n"],
            "legs": cnt["legs"],
            "legs_unmeasured": cnt["legs_unmeasured"],
            "leg_days_dropped": cnt["leg_days_dropped"],
            "beta_fallback": cnt["beta_fallback"],
            "marked_to_market": cnt["marked_to_market"],
            "divergent_days": div_days[arm],
            "divergent_weeks": div_weeks[arm],
            "divergent_legs": cnt["divergent_legs"],
            "mean_d": inf["mean"],
            "p_value": inf["p_value"],
            "p_method": inf["p_method"],
            "min_attainable_p": inf["min_p"],
            "nonzero_week_clusters": inf["nonzero_clusters"],
            "holm_threshold": thr,
            "p_holm": holm,
            "holm_reject": reject,
            "lower_bound": inf["lower_bound"],
            "lower_bound_level": 1.0 - study.one_sided_alpha,
            "lower_bound_note": LOWER_BOUND_NOTE,
            "clusters": inf["clusters"],
            "inference_note": inf["reason"] or inf["bound_note"],
            "worst_week_d": worst_d,
            "worst_week_control_r": (None if loss_a is None else float(week_sums_a.min())),
            "drawdown_ok": dd_ok,
            "lost_evidence_share_arm": cnt["lost_share_arm"],
            "lost_evidence_share_control": cnt["lost_share_control"],
            "lost_evidence_share": lost_share,
            "lost_evidence_blocks_adopt": lost_bad,
            "row_lost_warning": bool((row_lost_share.get(arm) or 0.0) > ROW_LOST_WARN_SHARE
                                     or (row_lost_share.get(ctl) or 0.0) > ROW_LOST_WARN_SHARE),
        }
        if rate is None:
            if hard_stop and agreement.get("insufficient_entries"):
                res["verdict"] = VERDICT_NOT_MEASURED
                res["verdict_reason"] = (f"hard stop with the shadow agreement unavailable "
                                         f"({agreement.get('reason')}): not measured")
            else:
                res["verdict"] = None
                res["verdict_reason"] = f"shadow agreement unavailable: {agreement.get('reason')}"
        elif rate < study.min_shadow_agreement:
            res["verdict"] = VERDICT_SHADOW_INVALID
            res["verdict_reason"] = f"A-shadow agreement {rate:.1%} < {study.min_shadow_agreement:.0%}"
        elif div_weeks[arm] < min_weeks:
            res["verdict"] = VERDICT_NOT_MEASURED
            res["verdict_reason"] = (f"{div_weeks[arm]} divergent weeks < {min_weeks} needed: "
                                     "not measured (not 'no effect')")
        elif inf["p_value"] is None:
            res["verdict"] = VERDICT_NOT_MEASURED
            res["verdict_reason"] = f"inference unavailable ({inf['reason']}): not measured"
        elif thr is not None and inf["min_p"] is not None and inf["min_p"] > thr:
            res["verdict"] = VERDICT_NOT_MEASURED
            res["verdict_reason"] = (
                f"smallest attainable p {inf['min_p']:.4g} ({inf['nonzero_clusters']} non-zero week "
                f"clusters) > its Holm threshold {thr:.4g}: cannot be rejected, not measured")
        elif reject and dd_ok and not lost_bad:
            res["verdict"] = VERDICT_ADOPT
            res["verdict_reason"] = "Holm-adjusted p rejects and worst week within the drawdown limit"
        elif reject and dd_ok and lost_bad:
            res["verdict"] = VERDICT_KEEP
            res["verdict_reason"] = (f"Holm rejects but {lost_share:.0%} of the divergent legs (arm or "
                                     f"control) lost evidence (row_lost, unmeasured or dropped leg-days), "
                                     f"above {max_lost:.0%}")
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
    rep["recommended_arm"], rep["recommendation_note"] = recommend_arm(study, results)
    return rep

# ---------------------------------------------------------------------------
# Paper sleeves (S3 Stage 2): the market-adjusted sleeve read
# ---------------------------------------------------------------------------

SLEEVE_BLOCK_NOTE = (
    "paper sleeves on the shadow's method: each sleeve's real fills, entered in the read's observed "
    "sessions, in a calendar-time beta-adjusted daily book; it never changes a verdict or the "
    "recommended arm")
#: ``sleeve_contradicts`` is True only when the sleeve's book difference lies on
#: the other side of zero from the shadow's mean D by more than this many
#: week-cluster standard errors (0.5: an operator-approved amendment; was 1.0).
SLEEVE_CONTRADICT_SE = 0.5
SLEEVE_NOT_RUN_SIZING_ONLY = "not_run_sizing_only"
SLEEVE_STATUS_PROGRESS = "progress"
SLEEVE_STATUS_PENDING = "pending"
SLEEVE_STATUS_FROZEN = "frozen"
#: An arm (or A) is capacity-bound when its capacity skips on the read sessions
#: exceed this share of the entries it attempted there.
SLEEVE_MAX_CAPACITY_SKIP_SHARE = 0.10
#: More than this share of read sessions without a runner coverage row for the
#: arm or A -> no contradicts value ("sleeve runner coverage").
SLEEVE_MAX_COVERAGE_GAP_SHARE = 0.10
#: Fewer non-zero weeks of sleeve D than this -> no contradicts value.
SLEEVE_MIN_DIVERGENT_WEEKS = 4
#: A never-measurable sleeve leg (a short, no weight or entry price, closed
#: without exit data, an entry/exit session not in the calendar) is dropped
#: from both books of the pair, as the shadow does (:func:`_paired_book`); a
#: sleeve trade with no entry time cannot be placed on a day and is lost
#: evidence of its arm (numerator and denominator). More than this share of
#: the divergent sleeve legs of the arm and A pooled lost and UNACCOUNTED for
#: by the add-back, by count or by entry notional -> a False contradicts
#: becomes None (never a True).
SLEEVE_MAX_LOST_EVIDENCE_SHARE = 0.10
#: ... and only when at least this many UNACCOUNTED legs (both sides) are lost.
SLEEVE_MIN_LOST_LEGS = 2


def _sign(value: Optional[float]) -> Optional[int]:
    """-1 / 0 / +1, None when unmeasured. Within ``_DEGENERATE_STD`` of 0 is 0."""
    f = _finite(value)
    if f is None:
        return None
    return 0 if abs(f) < _DEGENERATE_STD else (1 if f > 0 else -1)


def _sleeve_notional(leg: Mapping[str, Any]) -> Optional[float]:
    """A sleeve leg's absolute entry notional (its weight share), else None."""
    n = _finite(leg.get("notional"))
    if n is not None and n >= 0:
        return n
    p0, q = _finite(leg.get("source_entry_price")), _finite(leg.get("qty"))
    return abs(p0 * q) if p0 is not None and q is not None else None


def _sleeve_raw_pnl(leg: Mapping[str, Any]) -> Optional[float]:
    """A sleeve leg's raw realized P&L as a share of sleeve cash (``net_ret``
    x weight: a closed trade's realized P&L over the cash), else None (an open
    position, or a trade without a realized P&L)."""
    net, w = _finite(leg.get("net_ret")), _weight(leg)
    return net * w if net is not None and w is not None else None


def _sleeve_hold_spy(leg: Mapping[str, Any], spy: "StoredCloses", cal: List[date],
                     pos: Mapping[date, int], end: Optional[date] = None) -> Optional[float]:
    """Sum of SPY's daily simple returns over a leg's hold (entry session
    through its exit session, or ``end`` for a stale mark; each day against
    the prior session's close, as the book does), or None when a date or a
    SPY close is unknown."""
    e, x = _leg_day(leg), (end if end is not None else _et_date(leg.get("exit_ts")))
    if e is None or x is None or e not in pos or x not in pos or x < e or pos[e] == 0:
        return None
    total = 0.0
    for i in range(pos[e], pos[x] + 1):
        s0, s1 = spy.get(cal[i - 1]), spy.get(cal[i])
        if s0 is None or s1 is None or s0 <= 0:
            return None
        total += s1 / s0 - 1.0
    return total


def _sleeve_pair(recs_x: List[Dict[str, Any]], recs_a: List[Dict[str, Any]], cal_days: List[date],
                 wk: List[str], untimed_x: List[Mapping[str, Any]], untimed_a: List[Mapping[str, Any]],
                 *, spy: Optional["StoredCloses"] = None, cal: Optional[List[date]] = None,
                 closes: Optional[Mapping[str, "StoredCloses"]] = None) -> Dict[str, Any]:
    """The paper-sleeve pair X vs A (:func:`_pair_parts` with divergence by
    (symbol, entry session), never by fill-noise weight).

    Untimed trades: a sleeve trade without an entry time (``untimed_*``)
    cannot be paired by key: when the other side holds the same symbol,
    every leg of that symbol leaves both books of this pair
    (``dropped_symbols``), and those dropped legs leave the divergent sets
    (neither numerator nor denominator). The untimed trade itself is a
    divergent, lost leg of its side.

    Lost evidence: a divergent leg wholly dropped or missing a leg close (a
    SPY gap drops leg-days only). ``lost_share`` / ``lost_weight_share`` pool
    both sides (count; entry notional, None when a notional is unknown);
    ``*_arm`` / ``*_control`` are each side's, for information. The guard
    reads ``unaccounted_share`` / ``unaccounted_weight_share``: the same
    pooled shares counting only the lost legs the add-back cannot account
    for; a lost leg the add-back covers stays in the divergent denominator
    only. ``divergent_notional_unknown``: a divergent leg's notional is
    unknown (the caller then treats the notional share as over the limit).

    ``addback``: what the dropped evidence would add to ``d`` (X minus A, a
    share of cash), per dropped leg (wholly, or leg-days lost to a missing
    close, net of what the book kept of it):
    - a closed leg with a realized P&L that exits by the last book session:
      that P&L;
    - a leg open at the pin (never sold: a halted or delisted name cannot be,
      the broker rejects stale quotes; or sold after the pin): a stale mark at
      its last stored close after entry (``addback_stale_marks``); with no
      close after entry (or only closes more than
      ``CLOSE_PENDING_GRACE_SESSIONS`` sessions before the pin: a halted or
      vanished name, ``unpriced_open_stale_close``) its value after its last
      booked leg-day is unknown: the add-back adds nothing and the leg stays
      unaccounted (``unpriced_open_legs``, ``unpriced_weight_share``;
      amendment 7, replacing the worst-case total loss that vetoed almost
      every adoption). Leg-days the book kept before the bars stopped stay in
      ``d``: an observed loss up to the last close still counts;
    - anything else (no weight or net return, an untimed trade realized after
      the pin or still open) adds nothing and stays unaccounted.
    A long leg's P&L is market-adjusted by w x beta x SPY over entry -> exit
    (or the mark) when the dates and SPY closes are known (else raw,
    ``addback_unadjusted``). A (symbol, entry session) key held on BOTH sides
    adds back only when every leg of it is realized or stale-marked;
    otherwise it adds nothing and its legs are unaccounted (in the guard's
    numerator and denominator). ``dropped_open_legs`` counts dropped legs
    without a realized P&L. ``addback`` is None when no leg was added (never
    0)."""
    syms_x, syms_a = {r["sym"] for r in recs_x}, {r["sym"] for r in recs_a}
    ux = {str(leg.get("symbol") or "").upper() for leg in untimed_x}
    ua = {str(leg.get("symbol") or "").upper() for leg in untimed_a}
    drop = frozenset((ux & syms_a) | (ua & syms_x))
    p = _pair_parts(recs_x, recs_a, cal_days, by_key=True, drop_syms=drop)
    lost_keys, lost_days, spy_days = p["lost_keys"], p["lost_days"], p["spy_days"]
    affected = p["affected"]
    d = [p["bx"][t] - p["ba"][t] for t in cal_days]
    div_x = [r for r in p["div_x"] if r["sym"] not in drop]
    div_a = [r for r in p["div_a"] if r["sym"] not in drop]
    bdx, bda = p["book"](div_x), p["book"](div_a)
    d_div = [bdx[t] - bda[t] for t in cal_days]
    sums = (pd.Series(d_div, dtype=float).groupby(pd.Series(wk, dtype=object)).sum()
            if d_div else pd.Series(dtype=float))

    lost_x = [r["leg"] for r in div_x if affected(r)] + list(untimed_x)
    every_x = [r["leg"] for r in div_x] + list(untimed_x)
    lost_a = [r["leg"] for r in div_a if affected(r)] + list(untimed_a)
    every_a = [r["leg"] for r in div_a] + list(untimed_a)

    def _count_share(lost, every):
        return (len(lost) / len(every)) if every else None

    def _weight_share(lost, every):
        if not every:
            return None
        notional = [_sleeve_notional(leg) for leg in every]
        if any(n is None for n in notional) or sum(notional) < _DEGENERATE_STD:
            return None
        return sum(_sleeve_notional(leg) for leg in lost) / sum(notional)

    last_day = cal_days[-1] if cal_days else None
    cal = cal if cal is not None else list(cal_days)
    pos = {t: i for i, t in enumerate(cal)}
    cal_set = set(cal_days)

    def _realized(leg) -> bool:
        x = _et_date(leg.get("exit_ts"))
        return (_sleeve_raw_pnl(leg) is not None and x is not None and last_day is not None
                and x <= last_day)

    def _open_at_pin(leg) -> bool:
        # A position still open at the pin: never sold (a halted or delisted
        # name cannot be: the broker rejects stale quotes), or sold after it.
        if leg.get("status") == "open":
            return True
        x = _et_date(leg.get("exit_ts"))
        return leg.get("status") == "closed" and x is not None and last_day is not None and x > last_day

    def _market(leg, beta, value, end) -> Tuple[float, bool]:
        w = _weight(leg)
        if leg.get("status") not in ("closed", "open") or spy is None or w is None:
            return value, False  # a short (or no weight): never adjusted as a long
        hold = _sleeve_hold_spy(leg, spy, cal, pos, end=end)
        if hold is None:
            return value, False
        return value - w * (1.0 if beta is None else beta) * hold, True

    def _booked(r, whole) -> float:
        return 0.0 if whole else sum(val for t, val in r["book"]["values"].items()
                                     if (r["sym"], t) not in lost_days and t in cal_set)

    def _value(r, whole) -> Tuple[str, float, bool]:
        """(kind, add-back value, market-adjusted) of one dropped leg:
        "realized", "stale" (marked at its last stored close after entry),
        "unpriced" (open with no close after entry) or "stale_close" (open,
        last stored close after entry more than ``CLOSE_PENDING_GRACE_SESSIONS``
        completed sessions before the pin: a halted or vanished name): its
        value after the last booked leg-day is unknown, so it adds nothing and
        stays unaccounted lost evidence (amendment 7: never a worst-case total
        loss; the book keeps its leg-days up to the last close), or "none" (no
        P&L the add-back can use)."""
        leg = r["leg"]
        if _realized(leg):
            v, adj = _market(leg, r["beta"], float(_sleeve_raw_pnl(leg)), None)
            return "realized", v - _booked(r, whole), adj
        w, p0, e = _weight(leg), _finite(leg.get("source_entry_price")), _leg_day(leg)
        if not _open_at_pin(leg) or w is None or p0 is None or p0 <= 0 or e is None:
            return "none", 0.0, False
        sc = (closes or {}).get(r["sym"])
        # The last stored close in [entry session, pin] (dates are sorted).
        ds = sc.dates if sc is not None else []
        i = bisect.bisect_right(ds, last_day) if last_day is not None else len(ds)
        if i == 0 or ds[i - 1] < e:
            return "unpriced", 0.0, False
        t_mark = ds[i - 1]
        if (last_day is None or t_mark not in pos or last_day not in pos
                or pos[last_day] - pos[t_mark] > CLOSE_PENDING_GRACE_SESSIONS):
            # Bars stopped more than the grace before the pin (the runner's
            # row_lost rule): a halted or vanished name, its value unknown.
            return "stale_close", 0.0, False
        v, adj = _market(leg, r["beta"], w * (sc.get(t_mark) / p0 - 1.0), t_mark)
        return "stale", v - _booked(r, whole), adj

    add, n_add, n_open, n_unadj, n_stale, n_unpriced, n_stale_close = 0.0, 0, 0, 0, 0, 0, 0
    accounted: set = set()  # id() of lost legs the add-back accounts for
    unpriced_legs: List[Mapping[str, Any]] = []  # amendment 7: open, no usable close
    unacc_shared: List[Mapping[str, Any]] = []  # W3: legs of shared keys it cannot account for
    keys_x, keys_a = {r["key"] for r in recs_x}, {r["key"] for r in recs_a}
    shared = keys_x & keys_a
    by_key: Dict[Tuple[str, date], List[Tuple[int, Dict[str, Any]]]] = {}
    for side, recs in ((1, recs_x), (-1, recs_a)):
        for r in recs:
            whole = r["key"] in lost_keys
            part = (not whole) and any((r["sym"], t) in lost_days for t in r["book"]["span"])
            if whole or part:
                by_key.setdefault(r["key"], []).append((side, r))
    for key, items in by_key.items():
        vals = [(side, r, _value(r, r["key"] in lost_keys)) for side, r in items]
        n_open += sum(1 for _s, r, _v in vals if not _realized(r["leg"]))
        if key in shared and any(v[0] not in ("realized", "stale") for _s, _r, v in vals):
            unacc_shared.extend(r["leg"] for _s, r in items)  # W3: add nothing for the key
            continue
        for side, r, (kind, v, adj) in vals:
            if kind in ("realized", "stale"):
                add += side * v
                n_add += 1
                n_unadj += 0 if adj else 1
                n_stale += kind == "stale"
                accounted.add(id(r["leg"]))
            elif kind in ("unpriced", "stale_close"):
                # Amendment 7: value unknown, so the leg is left out of both
                # sides; it stays unaccounted, so the lost-evidence guard
                # (pooled share, SLEEVE_MIN_LOST_LEGS) can withhold the verdict.
                n_unpriced += 1
                n_stale_close += kind == "stale_close"
                unpriced_legs.append(r["leg"])
    for side, untimed in ((1, untimed_x), (-1, untimed_a)):
        for leg in untimed:
            if not _realized(leg):  # open, or realized after the pin: nothing to add
                n_open += 1
                continue
            add += side * float(_sleeve_raw_pnl(leg))  # no entry session: never adjusted
            n_add += 1
            n_unadj += 1
            accounted.add(id(leg))

    def _dropped_leg_days(recs):
        return sum(1 for r in recs if r["key"] not in lost_keys for t in r["book"]["span"]
                   if (r["sym"], t) in lost_days or t in spy_days)

    unacc = [leg for leg in lost_x + lost_a if id(leg) not in accounted] + unacc_shared
    den = every_x + every_a + unacc_shared
    notional = [_sleeve_notional(leg) for leg in den]
    notional_unknown = any(n is None for n in notional)

    return {
        "d": d,
        "nonzero_weeks": int((sums.abs() > _ZERO_CLUSTER_TOL).sum()),
        "leg_days_dropped": _dropped_leg_days(recs_x) + _dropped_leg_days(recs_a),
        "divergent_arm": len(every_x),
        "divergent_control": len(every_a),
        "lost_arm": len(lost_x),
        "lost_control": len(lost_a),
        "dropped_symbols": sorted(drop),
        "lost_share": _count_share(lost_x + lost_a, every_x + every_a),
        "lost_weight_share": _weight_share(lost_x + lost_a, every_x + every_a),
        "lost_share_arm": _count_share(lost_x, every_x),
        "lost_share_control": _count_share(lost_a, every_a),
        "lost_weight_share_arm": _weight_share(lost_x, every_x),
        "lost_weight_share_control": _weight_share(lost_a, every_a),
        "lost_unaccounted": len(unacc),
        "shared_key_legs_unaccounted": len(unacc_shared),
        "unaccounted_share": _count_share(unacc, den),
        "unaccounted_weight_share": _weight_share(unacc, den),
        "divergent_notional_unknown": notional_unknown,
        "addback": add if n_add else None,
        "addback_legs": n_add,
        "addback_unadjusted": n_unadj,
        "addback_stale_marks": n_stale,
        "unpriced_open_legs": n_unpriced,
        "unpriced_open_stale_close": n_stale_close,
        "unpriced_weight_share": _weight_share(unpriced_legs, den),
        "dropped_open_legs": n_open,
    }


def _fixed_read_days(study: RuleStudy, days: List[date]) -> List[date]:
    """Fixed n: the FIRST ``planned_days`` observed sessions (all of them while
    there are fewer, e.g. at the hard stop)."""
    planned = int(study.planned_days or 0)
    return days[:planned] if planned and len(days) >= planned else days


def sleeve_run_arms(study: RuleStudy) -> Tuple[str, ...]:
    """The arms whose paper sleeve runs: every arm except the runner's
    ``execution.rule_arm_sleeves.sizing_only_arms`` (D and E for S3: they
    differ from A only in the regime floor, so they get no sleeve and read
    ``not_run_sizing_only``). Imported lazily: only the CLI's sleeve read
    needs the runner module."""
    from execution.rule_arm_sleeves import sizing_only_arms

    skip = sizing_only_arms(study)
    return tuple(a for a in study.arm_ids if a == study.control_arm or a not in skip)


def _week_cluster_se(d: List[float], wk: List[str]) -> Tuple[Optional[float], int]:
    """``(SE of sum(d), weeks)``: d summed by ISO week, SE = sqrt(k) x the
    sample sd of the k week sums. None with fewer than 2 weeks."""
    if not d:
        return None, 0
    sums = pd.Series(d, dtype=float).groupby(pd.Series(wk, dtype=object)).sum().to_numpy(dtype=float)
    k = len(sums)
    if k < 2:
        return None, k
    se = math.sqrt(k * float(np.var(sums, ddof=1)))
    return (se if math.isfinite(se) else None), k


def sleeve_legs_from_rows(
    study: RuleStudy,
    closed_rows: Iterable[Mapping[str, Any]],
    open_by_sid: Mapping[str, List[Mapping[str, Any]]],
    entry_ts_by_key: Mapping[Tuple[str, str], Any],
    fees_by_key: Mapping[Tuple[str, str], Any],
    market_cap_by_key: Optional[Mapping[Tuple[str, str], Any]] = None,
    sleeve_cash_by_key: Optional[Mapping[Tuple[str, str], Any]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """``{arm: [leg]}`` for each run arm's sleeve (``rulearm/<study>/<arm>``),
    in the shadow's leg shape: one leg per closed trade (its entry and exit
    fill, ``net_ret`` = realized P&L, net of every fee, over the entry
    notional) and one per open position (its average fill, entry time and the
    entry fees really paid, ``SLEEVE_ENTRY_FEES_KEY``; None when unknown, and
    the book then estimates its entry cost with the cost model and flags it).
    ``notional`` is the entry notional; the read
    sets ``weight`` = notional / ``RULE_ARM_SLEEVE_CASH``. Shorts are not
    sleeve legs (status says so; the book leaves them unmeasured).

    ``market_cap``: the entry decision row's market cap the runner recorded in
    the position's entry snapshot (the same source the shadow legs use), from
    a closed row's ``market_cap`` or ``market_cap_by_key[(strategy_id,
    SYMBOL)]`` for an open one. None only when it is truly unavailable (an
    entry before the runner recorded it, or a row without a market cap): the
    cost model then uses its unknown-cap tier, as the shadow does.

    An open position tagged ``ledger`` (the pooled read tags every one) is
    looked up in the ``*_by_key`` maps by ``(ledger, strategy_id, SYMBOL)``,
    so the same arm holding the same name on the main and the paper-sleeves
    ledger gets each position's own values (batch review 15, br016); an
    untagged position (a single-ledger caller) by ``(strategy_id, SYMBOL)``."""
    from execution.rule_arm_ids import rule_arm_id

    out: Dict[str, List[Dict[str, Any]]] = {}
    closed = list(closed_rows)
    for arm in sleeve_run_arms(study):
        sid = rule_arm_id(study.study_id, arm)
        legs: List[Dict[str, Any]] = []
        for r in closed:
            if str(r.get("strategy_id") or "") != sid:
                continue
            qty, p0 = _finite(r.get("qty")), _finite(r.get("entry_price"))
            pnl = _finite(r.get("realized_pnl"))
            notional = abs(p0 * qty) if p0 is not None and qty is not None else None
            side = str(r.get("side") or "").upper()
            legs.append({
                "symbol": str(r.get("symbol") or "").upper(),
                "source_entry_ts": r.get("entry_ts"),
                "source_entry_price": p0,
                "status": "closed" if side == "BUY" else f"short trade ({side or 'no side'})",
                "exit_ts": r.get("exit_ts"),
                "exit_price": _finite(r.get("exit_price")),
                "net_ret": (pnl / notional) if pnl is not None and notional and notional >= _DEGENERATE_STD else None,
                "qty": qty,
                "market_cap": _finite(r.get("market_cap")),
                "sleeve_cash": _finite(r.get("sleeve_cash")),
                "notional": notional,
                "close_reason": r.get("close_reason"),
            })
        for p in open_by_sid.get(sid, []) or []:
            sym = str(p.get("symbol") or "").upper()
            qty, p0 = _finite(p.get("qty")), _finite(p.get("avg_entry_price"))
            lg = p.get("ledger")
            key = (str(lg), sid, sym) if lg else (sid, sym)
            legs.append({
                "symbol": sym,
                "source_entry_ts": entry_ts_by_key.get(key),
                "source_entry_price": p0,
                "status": "open" if qty is not None and qty > 0 else "short position",
                "exit_ts": None,
                "exit_price": None,
                "net_ret": None,
                "qty": qty,
                "market_cap": _finite((market_cap_by_key or {}).get(key)),
                "sleeve_cash": _finite((sleeve_cash_by_key or {}).get(key)),
                SLEEVE_ENTRY_FEES_KEY: _finite(fees_by_key.get(key)),
                "notional": (p0 * qty) if p0 is not None and qty is not None and qty > 0 else None,
            })
        out[arm] = legs
    return out


def _int_count(value: Any) -> Optional[int]:
    """A non-negative int (never a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return int(value)


def _capacity_by_arm(study: RuleStudy, capacity: Iterable[Mapping[str, Any]],
                     read_days: Iterable[date]) -> Dict[str, Dict[str, Any]]:
    """Per run arm, over the read's sessions: the runner's capacity skips and
    its coverage, from the capacity log (``execution/rule_arm_sleeves.py``).

    A session is COVERED for an arm when it has a ``cycle_ran`` row with a
    valid ``attempted`` count and an ``entry_reason`` of None or
    ``no_candidates`` (the sleeve evaluated that cycle's candidates, or had
    none to evaluate). A line written before the runner logged coverage (no
    ``attempted``) covers nothing: unknown, never assumed. ``share`` = the
    capacity-skip counts on covered sessions / the entries attempted on them
    (None when nothing was attempted); ``skips`` sums every capacity reason on
    a read session, for display."""
    from execution.rule_arm_ids import rule_arm_id
    from execution.rule_arm_sleeves import CYCLE_RAN_REASON, ENTRY_NO_CANDIDATES

    days = {d.isoformat() for d in read_days}
    by_sid = {rule_arm_id(study.study_id, a): a for a in sleeve_run_arms(study)}
    covered: Dict[str, set] = {a: set() for a in by_sid.values()}
    attempted: Dict[str, int] = {a: 0 for a in by_sid.values()}
    skip_rows: Dict[str, List[Tuple[str, str, int]]] = {a: [] for a in by_sid.values()}
    # Context only (S3 amendment 9, F5): the same counts per ledger period
    # (rows written before the paper-sleeves switch carry no ledger: main).
    # The pooled share below stays the read's test.
    led_att: Dict[str, Dict[str, int]] = {a: {} for a in by_sid.values()}
    led_cov: Dict[str, Dict[str, set]] = {a: {} for a in by_sid.values()}
    led_skip: Dict[str, List[Tuple[str, str, int]]] = {a: [] for a in by_sid.values()}
    from execution.rule_studies import study_rebased_at, study_starts_at

    starts = study_starts_at(study)
    start_day = starts.astimezone(_ET).date().isoformat()
    rebased = study_rebased_at(study) is not None
    for rec in capacity:
        arm = by_sid.get(str(rec.get("strategy_id") or ""))
        day = str(rec.get("session_date") or "")[:10]
        if arm is None or day not in days:
            continue
        if rebased and day == start_day:
            # On the start session, only rows written at or after the start
            # instant (a re-base cutoff): earlier cycles ran the old arms. An
            # unreadable time there is not the study's (it cannot be placed).
            at = _parse_instant(rec.get("recorded_at"))
            if at is None or at < starts:
                continue
        reason = str(rec.get("reason") or "unknown")
        if reason == CYCLE_RAN_REASON:
            n = _int_count(rec.get("attempted"))
            if n is None or rec.get("entry_reason") not in (None, ENTRY_NO_CANDIDATES):
                continue
            covered[arm].add(day)
            attempted[arm] += n
            lg = str(rec.get("ledger") or "main")
            led_cov[arm].setdefault(lg, set()).add(day)
            led_att[arm][lg] = led_att[arm].get(lg, 0) + n
            continue
        n = _int_count(rec.get("count"))
        if n:
            skip_rows[arm].append((day, reason, n))
            led_skip[arm].append((day, str(rec.get("ledger") or "main"), n))
    out: Dict[str, Dict[str, Any]] = {}
    for arm in by_sid.values():
        skips: Dict[str, int] = {}
        for _day, reason, n in skip_rows[arm]:
            skips[reason] = skips.get(reason, 0) + n
        skipped = sum(n for day, _r, n in skip_rows[arm] if day in covered[arm])
        att = attempted[arm]
        share = (skipped / att) if att > 0 else None
        out[arm] = {
            "skips": dict(sorted(skips.items())),
            "skipped": skipped,
            "attempted": att,
            "share": share,
            # Nothing attempted but something skipped cannot happen with a
            # coverage row; if it does, the arm is treated as bound.
            "bound": bool(share > SLEEVE_MAX_CAPACITY_SKIP_SHARE) if share is not None else skipped > 0,
            "covered": len(covered[arm]),
            "gaps": len(days - covered[arm]),
            "by_ledger": {
                lg: {"attempted": led_att[arm].get(lg, 0),
                     "skipped": sum(n for d, l2, n in led_skip[arm]
                                    if l2 == lg and d in led_cov[arm].get(lg, set())),
                     "covered": len(led_cov[arm].get(lg, set()))}
                for lg in sorted(set(led_att[arm]) | {l2 for _d, l2, _n in led_skip[arm]})
            },
        }
    return out


def _shadow_is_frozen(shadow: Optional[Mapping[str, Any]]) -> bool:
    return bool(shadow and shadow.get("frozen_read_path") and not shadow.get("frozen_read_error")
                and shadow.get("results") is not None)


def _shadow_beta_prior(
    shadow_legs: Optional[pd.DataFrame], study: RuleStudy, read_days: List[date],
    leg_closes: Mapping[str, Any], spy: StoredCloses, today: date, fresh_today: date,
) -> Optional[Dict[Tuple[str, date], Optional[Tuple[float, float]]]]:
    """The shadow read's raw per-leg betas (every arm's (symbol, entry
    session) on the read sessions, estimated as :func:`_book_records` does)
    on the same pinned closes: the prior of the sleeve book's Vasicek
    shrinkage, so a key both books hold gets the shadow's beta. None when the
    shadow legs are not given (the sleeve legs' own cross-section is used)."""
    if shadow_legs is None:
        return None
    by_arm_day = entry_day_legs(shadow_legs, study)
    read_set = set(read_days)
    stored: Dict[str, StoredCloses] = {}
    raw: Dict[Tuple[str, date], Optional[Tuple[float, float]]] = {}
    for arm in study.arm_ids:
        for d, legs_on_day in by_arm_day.get(arm, {}).items():
            if d not in read_set:
                continue
            for leg in legs_on_day:
                sym = str(leg.get("symbol")).upper()
                if sym not in stored:
                    stored[sym] = StoredCloses.as_of(leg_closes.get(sym), today, fresh_today)
                if (sym, d) not in raw:
                    raw[(sym, d)] = estimate_beta(stored[sym], spy, d)
    return raw


def build_sleeve_read(
    study: RuleStudy,
    shadow: Optional[Mapping[str, Any]],
    today: date,
    *,
    sleeve_legs: Optional[Mapping[str, List[Mapping[str, Any]]]],
    sleeves_error: Optional[str] = None,
    observed_sessions: Optional[Iterable[Any]] = None,
    observed_error: Optional[str] = None,
    benchmark: Optional[pd.Series] = None,
    leg_closes: Optional[Mapping[str, Any]] = None,
    capacity: Optional[Iterable[Mapping[str, Any]]] = None,
    capacity_error: Optional[str] = None,
    sleeve_cash: Optional[float] = None,
    shadow_legs: Optional[pd.DataFrame] = None,
    shadow_legs_error: Optional[str] = None,
    voided_entries: Optional[Iterable[Tuple[str, str, str, Any]]] = None,
) -> Dict[str, Any]:
    """The paper-sleeve read of an entry study, on the shadow's method.

    Each run sleeve's real trades (:func:`sleeve_legs_from_rows`) entered on
    the read's observed sessions (the shadow's fixed-n ``read_sessions``) go
    into the same calendar-time, beta-adjusted daily book as the shadow
    (:func:`_book_records`: completed-session stored closes only, per-leg
    pre-entry Vasicek betas, the paper cost model; open positions pay their
    real entry fees and the model's exit cost). Per treatment arm X that runs:
    ``sleeve_d`` = the summed daily book difference X - A over the book
    calendar and ``sleeve_d_se`` its week-cluster SE.

    Once the shadow read is FROZEN the book is pinned to it: ``today`` is the
    frozen read's ``today_et`` (no bar from that session on enters, so later
    data can never move the sleeve read), its ``read_window`` and book
    ``calendar_window`` must match, and the betas shrink toward the shadow
    legs' prior when ``shadow_legs`` is given (a shared (symbol, entry
    session) gets the shadow's beta). The pending grace of a missing close is
    still counted to the real ``today``, so a bar that never arrives becomes a
    gap and the read does not pend forever. ``shadow_legs_error`` (the
    shadow legs could not be read) pends the frozen read instead of falling
    back to the sleeve legs' own beta prior.

    ``sleeve_contradicts`` (the only value Stage 3 may veto on, and only from
    the frozen sleeve read) is True only when the shadow read is FROZEN with a
    result for the arm and ``sign(shadow mean D) x sleeve_d < -SLEEVE_CONTRADICT_SE
    x sleeve_d_se``; False when it does not contradict; None (with
    ``contradicts_reason``) when: the capacity log is unknown; the runner did
    not cover more than ``SLEEVE_MAX_COVERAGE_GAP_SHARE`` of the read sessions
    for the arm or A ("sleeve runner coverage"); the arm or A skipped more
    than ``SLEEVE_MAX_CAPACITY_SKIP_SHARE`` of its attempted entries for
    capacity (capacity-bound); a leg is pending a close; fewer than 2
    book weeks; fewer than ``SLEEVE_MIN_DIVERGENT_WEEKS`` non-zero weeks of D
    ("too few divergent sleeve weeks": with one, SE equals |sum| and the
    comparison is float rounding); the SE is degenerate ("sleeve did not
    diverge from control"); the shadow's mean D is 0 or unmeasured; or the
    arm's sleeve does not run (``not_run_sizing_only``); or, only when the
    sleeve would otherwise NOT contradict (an evidence-withholding guard never
    turns a True into None), more than ``SLEEVE_MAX_LOST_EVIDENCE_SHARE`` of
    the divergent sleeve legs of the arm and A pooled, by count or by entry
    notional (an unknown notional counts as over it), are lost and not
    accounted for by the add-back, with at least ``SLEEVE_MIN_LOST_LEGS`` such
    legs ("lost evidence"). Before the shadow freezes the block is progress:
    book totals and sleeve_d, no shadow sign, no contradicts.

    Never-measurable legs (a short trade or position, no weight or entry
    price, closed without exit data, an entry or exit session not in the
    calendar) are permanent, so they never pend and never by themselves
    withhold the check: as in the shadow read (:func:`_pair_parts`) such a
    leg's (symbol, entry session) is dropped from both books of the pair, and
    a leg missing a close loses those leg-days in both (:func:`_sleeve_pair`).
    A leg is DIVERGENT when the other side has no leg on its (symbol, entry
    session): a sleeve's weight is its fill notional over the cash, so a
    shared name at a slightly different fill is not a divergence (the shadow
    keeps its (key, weight) rule). A sleeve trade with no entry time cannot be
    paired: when the other side holds that symbol every leg of it leaves both
    books of the pair and the divergent sets, and the trade is a divergent,
    lost leg of its side. A SPY gap drops leg-days, never a whole leg.
    ``lost_evidence_share`` (count) and ``lost_weight_share`` (entry
    notional) pool both sides' divergent legs; ``*_arm`` / ``*_control`` are
    each side's, for information. The guard reads ``unaccounted_share`` /
    ``unaccounted_weight_share``: only the lost legs whose realized P&L the
    add-back cannot use (``legs_lost_unaccounted`` of ``legs_lost``). ``nonzero_weeks`` counts weeks of the
    divergent legs' own D only (never fill noise on shared names).

    Dropped legs are not random (a delisting loses, an acquisition gains), and
    a veto only keeps the live control, so hidden evidence leans toward it:
    ``dropped_raw_pnl`` is what the dropped legs would add to ``sleeve_d`` (X
    minus A; realized P&L, or a stale mark at the last stored close for a leg
    open at the pin; market-adjusted where the SPY closes are known; net of
    what the book kept; see :func:`_sleeve_pair`; None when nothing is added),
    ``sleeve_d_with_dropped`` = ``sleeve_d`` + it (open legs with no usable
    close add nothing past their last booked leg-day: amendment 7,
    unaccounted lost evidence; below ``SLEEVE_MIN_LOST_LEGS`` such legs over
    ``SLEEVE_MAX_LOST_EVIDENCE_SHARE`` of divergent notional still withhold a
    False), and
    ``sleeve_contradicts`` is True when EITHER value contradicts
    (``contradicts_fired``: "book", "with_dropped" or "both"), whatever the
    lost-evidence guard says. Counts: ``dropped_open_legs``,
    ``addback_stale_marks``, ``unpriced_open_legs``,
    ``shared_key_legs_unaccounted``. Per arm ``legs_unmeasured``,
    ``legs_without_entry_time`` and ``legs_voided`` count the rest;
    ``book_total`` is the arm's own book over its ``legs_measured`` of
    ``legs_total`` (unmeasured and untimed legs excluded);
    ``unmeasured_reason`` (informational) says what the book left out.

    Voided sleeve entries (``execution.rule_arm_voids.is_voided_entry`` with
    the leg's ``source_entry_ts``, so a later same-session re-buy is not
    voided; or the ``(study_id, arm, SYMBOL, ET session date)`` tuples in
    ``voided_entries`` when given) are not sleeve-read legs at all: the open
    position, and any closed trade with ``close_reason``
    ``VOIDED_CLOSE_REASON`` (the voided entry's sell), are never booked, never
    lost evidence and never untimed (``legs_voided`` counts them).

    ``pending`` (None when the read may freeze) names any transient gap: the
    shadow read not frozen, unreadable sleeve rows, observed sessions, bars or
    capacity log, a window that differs from the frozen shadow's, or a close
    not stored yet. Never raises for bad data; never read by a verdict."""
    frozen_shadow = _shadow_is_frozen(shadow)
    block: Dict[str, Any] = {
        "kind": "sleeve_read",
        "study_id": study.study_id,
        "start_date": study.start_date.isoformat(),
        **freeze_identity(study),
        "note": SLEEVE_BLOCK_NOTE,
        "status": SLEEVE_STATUS_PROGRESS,
        "pending": None,
        "today_et": today.isoformat(),
        "book_today_et": None,
        "sleeve_cash": None,
        "contradict_se": SLEEVE_CONTRADICT_SE,
        "max_capacity_skip_share": SLEEVE_MAX_CAPACITY_SKIP_SHARE,
        "max_coverage_gap_share": SLEEVE_MAX_COVERAGE_GAP_SHARE,
        "min_divergent_weeks": SLEEVE_MIN_DIVERGENT_WEEKS,
        "max_lost_evidence_share": SLEEVE_MAX_LOST_EVIDENCE_SHARE,
        "min_lost_legs": SLEEVE_MIN_LOST_LEGS,
        "shadow_frozen": frozen_shadow,
        "read_sessions": None,
        "read_window": None,
        "calendar_window": None,
        "beta_prior": None,
        "capacity_known": capacity is not None,
        "capacity_unknown_reason": None if capacity is not None else (capacity_error or "capacity log unavailable"),
        "arms": None,
    }
    gaps: List[str] = []
    if not frozen_shadow:
        gaps.append("shadow read not frozen")

    def _done() -> Dict[str, Any]:
        block["pending"] = "; ".join(gaps) or None
        # Frozen only by freeze_or_load_sleeve_read; pending once the shadow is frozen.
        block["status"] = SLEEVE_STATUS_PENDING if frozen_shadow and block["pending"] else SLEEVE_STATUS_PROGRESS
        return block

    # The beta prior reads the shadow legs: never the arms' pre-re-base ones.
    shadow_legs = legs_from_start(shadow_legs, study)
    book_today = today
    if frozen_shadow:
        try:
            book_today = date.fromisoformat(str(shadow.get("today_et"))[:10])
        except ValueError:
            gaps.append(f"frozen shadow read has no usable today_et ({shadow.get('today_et')!r})")
            return _done()
        if book_today > today:
            gaps.append(f"frozen shadow read's today_et {book_today} is after today {today}")
            return _done()
    block["book_today_et"] = book_today.isoformat()

    if sleeve_cash is None:
        from settings import settings

        sleeve_cash = getattr(settings, "RULE_ARM_SLEEVE_CASH", None)
    cash = _finite(sleeve_cash)
    if cash is None or cash <= 0:
        gaps.append("RULE_ARM_SLEEVE_CASH is not a positive number")
        return _done()
    block["sleeve_cash"] = cash
    if sleeve_legs is None:
        gaps.append(sleeves_error or "sleeve rows unavailable")
        return _done()
    if observed_sessions is None:
        gaps.append(f"observed sessions unavailable: {observed_error or 'unknown'}")
        return _done()
    # The shadow's window: at the hard stop (judged on the pinned book day,
    # as the frozen shadow judged it on its today_et) only the observed
    # sessions before the hard-stop date, so the two windows still agree.
    eligible_days, post_stop, stop_at = _cut_sessions_at_hard_stop(
        _parse_observed(observed_sessions, study, book_today), study,
        weeks_elapsed(study, book_today) >= study.hard_stop_weeks)
    read_days = _fixed_read_days(study, eligible_days)
    read_set = set(read_days)
    block["read_sessions"] = len(read_days)
    block["read_window"] = [read_days[0].isoformat(), read_days[-1].isoformat()] if read_days else None
    if stop_at is not None:
        block.update(_entry_hard_stop_disclosure(stop_at, post_stop))
    if frozen_shadow and shadow.get("read_window") != block["read_window"]:
        gaps.append(f"read window {block['read_window']} differs from the frozen shadow read's "
                    f"{shadow.get('read_window')}")

    run = sleeve_run_arms(study)
    ctl = study.control_arm
    voided = (None if voided_entries is None else
              {(str(v[0]), str(v[1]), str(v[2]).upper(), str(v[3])[:10]) for v in voided_entries})

    from execution.rule_studies import study_rebased_at

    rebased_at = study_rebased_at(study)

    def _is_voided(arm: str, leg: Mapping[str, Any], sym: str, day: Optional[date]) -> bool:
        if str(leg.get("close_reason") or "") in VOIDED_CLOSE_REASONS:
            return True  # the voided entry's sell: its closed trade
        if is_rebase_voided(rebased_at, day, entry_ts=leg.get("source_entry_ts")):
            return True  # entered under the arms before the study's re-base
        if voided is None:
            # The entry time, so a later same-session re-buy is never voided.
            return is_voided_entry(study.study_id, arm, sym, day, entry_ts=leg.get("source_entry_ts"))
        return day is not None and (study.study_id, arm, sym, day.isoformat()) in voided

    by_arm_day: Dict[str, Dict[date, List[Mapping[str, Any]]]] = {a: {} for a in study.arm_ids}
    untimed: Dict[str, List[Dict[str, Any]]] = {a: [] for a in run}
    n_voided: Dict[str, int] = {a: 0 for a in run}
    for arm in run:
        for leg in sleeve_legs.get(arm, []) or []:
            day = _leg_day(leg)
            sym = str(leg.get("symbol") or "").upper()
            if _is_voided(arm, leg, sym, day):
                n_voided[arm] += 1  # not a sleeve-read leg at all
                continue
            n = _finite(leg.get("notional"))
            # The cash the sleeve had when the leg was entered (its entry
            # snapshot), so a mid-study change of RULE_ARM_SLEEVE_CASH never
            # rescales past legs; the current cash for a leg without one.
            leg_cash = _finite(leg.get("sleeve_cash"))
            if leg_cash is None or leg_cash <= 0:
                leg_cash = cash
            wleg = dict(leg, weight=(n / leg_cash) if n is not None and n >= 0 else None)
            if day is None:
                untimed[arm].append(wleg)
                continue
            if day not in read_set:
                continue
            by_arm_day[arm].setdefault(day, []).append(wleg)
    no_time = {a: len(untimed[a]) for a in run}
    has_legs = any(by_arm_day[a] for a in run)
    # Every close as of the pinned date (nothing from book_today on), with the
    # pending grace counted to the real today.
    spy = StoredCloses.as_of(benchmark, book_today, today)
    if has_legs and not spy.available:
        gaps.append(f"no stored {study.benchmark_symbol} closes")
        return _done()
    if has_legs and leg_closes is None:
        gaps.append("sleeve symbols' stored closes unavailable")
        return _done()
    closes = {str(k).upper(): StoredCloses.as_of(v, book_today, today) for k, v in (leg_closes or {}).items()}
    if frozen_shadow and shadow_legs is None and shadow_legs_error:
        # The caller has shadow legs but could not read them: the betas would
        # not be the shadow's, so wait rather than freeze on another prior.
        gaps.append(f"shadow legs unavailable for the beta prior: {shadow_legs_error}")
        return _done()
    prior = (_shadow_beta_prior(shadow_legs, study, read_days, closes, spy, book_today, today)
             if frozen_shadow else None)
    block["beta_prior"] = "shadow_legs" if prior is not None else "sleeve_legs"
    books = _book_records(by_arm_day, study, read_days, closes, spy, book_today, beta_prior=prior)
    recs, cal_days, book_cal = books["recs"], books["cal_days"], books["cal"]
    block["calendar_window"] = [cal_days[0].isoformat(), cal_days[-1].isoformat()] if cal_days else None
    if frozen_shadow:
        shadow_cal = (shadow.get("book") or {}).get("calendar_window")
        if shadow_cal != block["calendar_window"]:
            gaps.append(f"book calendar {block['calendar_window']} differs from the frozen shadow "
                        f"read's {shadow_cal}")
    pending_legs = sum(1 for a in run for r in recs[a] if r["book"]["pending"])
    if pending_legs:
        gaps.append(f"{pending_legs} sleeve legs need a close that is not stored yet")
    cap = _capacity_by_arm(study, capacity, read_days) if capacity is not None else None
    if cap is None:
        gaps.append(f"capacity unknown: {block['capacity_unknown_reason']}")
    wk = [_week_key(d) for d in cal_days]
    n_read = len(read_days)

    def _gap_bad(arm: str) -> bool:
        return bool(cap is not None and n_read and cap[arm]["gaps"] / n_read > SLEEVE_MAX_COVERAGE_GAP_SHARE)

    def _left_out(arm: str) -> Optional[str]:
        """What the arm's book leaves out (None when nothing): informational;
        only the pair's lost-evidence share can withhold a contradicts value."""
        bad = sum(1 for r in recs[arm] if r["book"]["unmeasured"])
        parts = ([f"{bad} sleeve legs unmeasured"] if bad else []) + (
            [f"{no_time[arm]} sleeve trades without an entry time"] if no_time[arm] else [])
        return f"arm {arm}: " + ", ".join(parts) if parts else None

    def _contradicts(sign: int, d: float, se: float) -> bool:
        return bool(sign * d < -SLEEVE_CONTRADICT_SE * se)

    arms: Dict[str, Dict[str, Any]] = {}
    for arm in study.arm_ids:
        if arm not in run:
            arms[arm] = {"run": False, "not_run": SLEEVE_NOT_RUN_SIZING_ONLY, "sleeve_d": None,
                         "sleeve_d_se": None, "shadow_sign": None, "sleeve_contradicts": None,
                         "contradicts_reason": SLEEVE_NOT_RUN_SIZING_ONLY}
            continue
        rs = recs[arm]
        why = _left_out(arm)
        measured = sum(1 for r in rs if not r["book"]["unmeasured"])
        c = cap.get(arm) if cap is not None else None
        x: Dict[str, Any] = {
            "run": True, "not_run": None,
            "legs": len(rs),
            "open": sum(1 for r in rs if r["book"]["mtm"]),
            "closed": sum(1 for r in rs if not r["book"]["mtm"]),
            "legs_unmeasured": sum(1 for r in rs if r["book"]["unmeasured"]),
            "legs_entry_fees_estimated": sum(1 for r in rs if r["book"].get("fees_estimated")),
            "legs_without_entry_time": no_time[arm],
            "legs_voided": n_voided[arm],
            "legs_pending": sum(1 for r in rs if r["book"]["pending"]),
            "beta_fallback": sum(1 for r in rs if r["beta_fallback"]),
            # The arm's own book over its legs_measured of legs_total (it
            # excludes unmeasured and untimed legs); None while a close is
            # pending, or when it had trades and none of them is measurable.
            "book_total": (None if pending_legs or (not measured and (rs or no_time[arm]))
                           else float(sum(_own_book(rs, cal_days)))),
            "legs_measured": measured,
            "legs_total": len(rs) + no_time[arm],
            "capacity_bound": None if c is None else c["bound"],
            "capacity_skips": None if c is None else c["skips"],
            "capacity_skip_share": None if c is None else c["share"],
            "entries_attempted": None if c is None else c["attempted"],
            "sessions_covered": None if c is None else c["covered"],
            "coverage_gaps": None if c is None else c["gaps"],
            "unmeasured_reason": why,
        }
        if arm != ctl:
            x.update(sleeve_d=None, sleeve_d_with_dropped=None, sleeve_d_se=None, weeks=None,
                     nonzero_weeks=None, leg_days_dropped=None, divergent_legs=None, legs_lost=None,
                     legs_lost_unaccounted=None, unaccounted_share=None, unaccounted_weight_share=None,
                     dropped_symbols=None, lost_evidence_share=None, lost_weight_share=None,
                     lost_evidence_share_arm=None, lost_evidence_share_control=None,
                     lost_weight_share_arm=None, lost_weight_share_control=None,
                     dropped_raw_pnl=None, addback_legs=None, addback_unadjusted=None, dropped_open_legs=None,
                     addback_stale_marks=None, unpriced_open_legs=None, unpriced_open_stale_close=None,
                     unpriced_weight_share=None,
                     shared_key_legs_unaccounted=None,
                     divergent_notional_unknown=None,
                     shadow_sign=None, sleeve_contradicts=None, contradicts_fired=None, contradicts_reason=None)
            lost_bad: List[str] = []
            if not pending_legs:
                sp = _sleeve_pair(rs, recs[ctl], cal_days, wk, untimed[arm], untimed[ctl], spy=spy, cal=book_cal,
                                  closes=closes)
                se, k = _week_cluster_se(sp["d"], wk)
                d_sum = float(sum(sp["d"]))
                x.update(sleeve_d=d_sum,
                         sleeve_d_with_dropped=None if sp["addback"] is None else d_sum + sp["addback"],
                         sleeve_d_se=se, weeks=k,
                         nonzero_weeks=sp["nonzero_weeks"], leg_days_dropped=sp["leg_days_dropped"],
                         divergent_legs=sp["divergent_arm"] + sp["divergent_control"],
                         legs_lost=sp["lost_arm"] + sp["lost_control"],
                         legs_lost_unaccounted=sp["lost_unaccounted"],
                         unaccounted_share=sp["unaccounted_share"],
                         unaccounted_weight_share=sp["unaccounted_weight_share"],
                         dropped_symbols=sp["dropped_symbols"],
                         lost_evidence_share=sp["lost_share"], lost_weight_share=sp["lost_weight_share"],
                         lost_evidence_share_arm=sp["lost_share_arm"],
                         lost_evidence_share_control=sp["lost_share_control"],
                         lost_weight_share_arm=sp["lost_weight_share_arm"],
                         lost_weight_share_control=sp["lost_weight_share_control"],
                         dropped_raw_pnl=sp["addback"], addback_legs=sp["addback_legs"],
                         addback_unadjusted=sp["addback_unadjusted"], dropped_open_legs=sp["dropped_open_legs"],
                         addback_stale_marks=sp["addback_stale_marks"],
                         unpriced_open_legs=sp["unpriced_open_legs"],
                         unpriced_open_stale_close=sp["unpriced_open_stale_close"],
                         unpriced_weight_share=sp["unpriced_weight_share"],
                         shared_key_legs_unaccounted=sp["shared_key_legs_unaccounted"],
                         divergent_notional_unknown=sp["divergent_notional_unknown"])
                n_un = x["legs_lost_unaccounted"]
                if n_un >= SLEEVE_MIN_LOST_LEGS:
                    for label, sh in (("divergent legs", sp["unaccounted_share"]),
                                      ("divergent notional", sp["unaccounted_weight_share"])):
                        if sh is not None and sh > SLEEVE_MAX_LOST_EVIDENCE_SHARE:
                            lost_bad.append(f"{sh:.1%} of {label} ({n_un} lost legs the add-back cannot "
                                            f"account for, arm {arm} and {ctl})")
                    if sp["divergent_notional_unknown"]:
                        # Unknown notional cannot pass the notional guard silently.
                        lost_bad.append(f"divergent notional unknown ({n_un} lost legs the add-back cannot "
                                        f"account for)")
                elif sp["unpriced_open_legs"]:
                    # Amendment 7: below SLEEVE_MIN_LOST_LEGS, an unpriced open
                    # leg (a halted or delisted name, mostly losers) still
                    # withholds the verdict when it is a large share of the
                    # divergent notional, so one big unknown loss is never
                    # silently ignored. Unknown notional counts as over it.
                    sh = sp["unpriced_weight_share"]
                    if sh is None or sh > SLEEVE_MAX_LOST_EVIDENCE_SHARE:
                        lost_bad.append(("divergent notional unknown" if sh is None else
                                         f"{sh:.1%} of divergent notional")
                                        + f" in {sp['unpriced_open_legs']} open leg(s) with no usable close")
            reason = None
            if not frozen_shadow:
                reason = "shadow read not frozen: progress only"
            else:
                res = (shadow.get("results") or {}).get(arm) or {}
                x["shadow_sign"] = _sign(res.get("mean_d"))
                if cap is None:
                    reason = f"capacity unknown: {block['capacity_unknown_reason']}"
                elif _gap_bad(arm) or _gap_bad(ctl):
                    who = [f"{a} ({cap[a]['gaps']} of {n_read} read sessions not covered)"
                           for a in (arm, ctl) if _gap_bad(a)]
                    reason = "sleeve runner coverage: arm(s) " + ", ".join(who)
                elif cap[arm]["bound"] or cap[ctl]["bound"]:
                    who = [a for a in (arm, ctl) if cap[a]["bound"]]
                    reason = ("capacity-bound on the read sessions (capacity skips > "
                              f"{SLEEVE_MAX_CAPACITY_SKIP_SHARE:.0%} of attempted entries): arm(s) "
                              + ", ".join(who))
                elif pending_legs:
                    reason = "sleeve legs pending a stored close"
                elif x["sleeve_d_se"] is None:
                    reason = f"fewer than 2 book weeks ({x['weeks']})"
                elif x["nonzero_weeks"] < SLEEVE_MIN_DIVERGENT_WEEKS:
                    reason = (f"too few divergent sleeve weeks ({x['nonzero_weeks']} non-zero weeks of D "
                              f"< {SLEEVE_MIN_DIVERGENT_WEEKS})")
                elif x["sleeve_d_se"] < _DEGENERATE_STD:
                    reason = "sleeve did not diverge from control (degenerate SE)"
                elif x["shadow_sign"] is None:
                    reason = "shadow mean D unmeasured"
                elif x["shadow_sign"] == 0:
                    reason = "shadow mean D is 0"
                else:
                    # Hidden evidence leans toward the control (a veto keeps
                    # live): the sleeve contradicts when the book or the book
                    # with the dropped legs added back does. Open legs with no
                    # usable close are left out of both sides (amendment 7) and
                    # count as unaccounted lost evidence. Evidence-withholding
                    # guards (lost evidence) may only turn a False into None,
                    # never a True.
                    sign = x["shadow_sign"]
                    on_book = _contradicts(sign, x["sleeve_d"], x["sleeve_d_se"])
                    with_dropped = (x["sleeve_d_with_dropped"] is not None
                                    and _contradicts(sign, x["sleeve_d_with_dropped"], x["sleeve_d_se"]))
                    if on_book or with_dropped:
                        x["sleeve_contradicts"] = True
                        x["contradicts_fired"] = ("both" if on_book and with_dropped else "book" if on_book
                                                  else "with_dropped")
                    elif lost_bad:
                        reason = (f"lost evidence: more than {SLEEVE_MAX_LOST_EVIDENCE_SHARE:.0%} of the pooled "
                                  "divergent sleeve legs lost and not accounted for by the add-back: "
                                  + "; ".join(lost_bad))
                    else:
                        x["sleeve_contradicts"] = False
            x["contradicts_reason"] = reason
        arms[arm] = x
    block["arms"] = arms
    return _done()


def sleeve_read_path(study: RuleStudy) -> Path:
    """Where a study's frozen sleeve read is kept (Stage 3 reads only this)."""
    from settings import settings

    return Path(settings.OUTPUT_DIR) / "rule_studies" / f"{study.study_id}_sleeve_read.json"


def capacity_skips_path() -> Path:
    """The runner's capacity-skip log (one JSON object per line, appended each
    persisted cycle: a ``cycle_ran`` row per evaluated run sleeve, with its
    ``attempted`` entries, plus a row per capacity reason with a non-zero
    count)."""
    from execution.rule_arm_sleeves import CAPACITY_FILENAME, STATE_DIRNAME
    from settings import settings

    return Path(settings.OUTPUT_DIR) / STATE_DIRNAME / CAPACITY_FILENAME


def _publish_once(path: Path, text: str) -> bool:
    """Write-once publish: ``text`` goes to a unique temp file in ``path``'s
    directory, which is hard-linked to ``path`` (``os.link`` fails when the
    target exists, so two concurrent runs can never both freeze, nor one
    overwrite the other's read). True when this call published it, False when
    ``path`` already existed (the caller loads that one). Raises on any other
    error, including a filesystem without hard links (the read then stays
    pending and is retried). The temp file is always removed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _hide_sleeve_verdicts(block: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(block)
    for x in (out.get("arms") or {}).values():
        if "sleeve_contradicts" in x:
            x["shadow_sign"], x["sleeve_contradicts"] = None, None
    return out


def freeze_or_load_sleeve_read(study: RuleStudy, block: Dict[str, Any],
                               path: Optional[Path] = None) -> Dict[str, Any]:
    """The study's one frozen sleeve read, separate from the shadow read: once
    the shadow read is frozen and the sleeve read has no pending gap, it is
    written once (:func:`_publish_once`: a concurrent run that loses the race
    loads the winner's file) to ``path`` and every later run shows that file. A
    pending read is retried on the next run (``status`` pending, ``pending``
    says why); a frozen file that cannot be read is reported, never replaced,
    and then no contradicts value is shown. Never touches the shadow read."""
    path = path or sleeve_read_path(study)
    if path.exists():
        try:
            frozen = json.loads(path.read_text())
        except Exception as exc:  # noqa: BLE001 -- reported; never replaced
            out = _hide_sleeve_verdicts(block)
            out["status"] = SLEEVE_STATUS_PENDING
            out["frozen_read_error"] = f"{path}: {exc}"
            return out
        stale = _sleeve_frozen_is_stale(study, frozen) if isinstance(frozen, dict) else "unreadable"
        if stale is None:
            frozen["frozen_read_path"] = str(path)
            return frozen
        # Frozen for an older definition of the study (a re-base, changed
        # profiles): keep it for audit, then rebuild like the shadow read.
        try:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            os.replace(path, path.with_name(f"{path.stem}.stale-{stamp}{path.suffix}"))
        except FileNotFoundError:
            pass  # a concurrent run already retired it
        except Exception as exc:  # noqa: BLE001 -- reported; never replaced
            out = _hide_sleeve_verdicts(block)
            out["status"] = SLEEVE_STATUS_PENDING
            out["frozen_read_error"] = f"{path}: stale frozen sleeve read ({stale} changed) could not be retired: {exc}"
            return out
    if not block.get("shadow_frozen") or block.get("pending") or block.get("arms") is None:
        return block
    rec = dict(block, status=SLEEVE_STATUS_FROZEN)
    try:
        if not _publish_once(path, json.dumps(rec, default=str, indent=2)):
            # Another run froze it first: that file is the one read.
            return freeze_or_load_sleeve_read(study, block, path)
        return dict(rec, frozen_read_path=str(path))
    except Exception as exc:  # noqa: BLE001 -- not frozen: retried next run
        out = _hide_sleeve_verdicts(block)
        out["status"] = SLEEVE_STATUS_PENDING
        out["pending"] = f"could not write {path}: {exc}"
        return out


# ---------------------------------------------------------------------------
# Deferral studies (kind="deferral", S4)
# ---------------------------------------------------------------------------
#
# docs/experiments/s4_extended_hours_entries.md (the 2026-11-28 D2 note) and
# .claude/study_automation_d2_s4_implementation_plan.md section 3. One entry =
# one ``rule_shadow_deferrals`` row (written with arm A's leg in one
# transaction): A mirrors the real pre/post fill, B is the same entry deferred
# to the first usable regular cycle (``opened``), or no leg with a 0 return
# (``deferred_cancelled``, ``a_exited_first``: the pair is kept), or a dropped
# pair (``a_lost``, ``b_unpriced``, ``b_missed_session``, ``b_multiple_unavailable``:
# counted).
#
# Progress before the read point shows exactly the registered fields: the
# extended entries counted, legs per arm by status, weeks elapsed, the read
# point and the pending-B count (no d, mean, p, verdict, agreement rate or
# cancelled / exited-first count). Read point: the first ``planned_entries``
# entries all resolved, or the hard stop (then the cohort is the entries made
# at or before the hard-stop instant, 00:00 ET on the hard-stop date: one
# whose B had not resolved by that instant is dropped as pending, counted, and
# a later entry is excluded and disclosed, never waited on). At the read point
# a leg still open, or one that closed on the read day, is marked at the
# stored close of the last completed session before the read day (the S3 rule),
# with the exit cost via ``leg_returns``; that close
# must be later than the leg's entry instant, else (and while a close may
# still be stored) the read pends. d = net B - net A per usable pair,
# clustered by the ET ISO week of A's entry: the seeded wild-cluster sign-flip
# p of :func:`sign_flip_lower_bound` for ADOPT, its mirror (on -d) for the
# ``extended_better`` label inside KEEP only, and the 5th-percentile tail.

DEFERRAL_STATUS_PENDING = "pending"
DEFERRAL_STATUS_OPENED = "opened"
#: B has no leg and a 0 return; the pair is kept (registration, "Re-check at the open").
DEFERRAL_B_ZERO_STATUSES = ("deferred_cancelled", "a_exited_first")
#: The pair is dropped, counted by status.
DEFERRAL_DROPPED_STATUSES = ("a_lost", "b_unpriced", "b_missed_session", "b_multiple_unavailable")
DEFERRAL_KNOWN_STATUSES = frozenset(
    (DEFERRAL_STATUS_PENDING, DEFERRAL_STATUS_OPENED) + DEFERRAL_B_ZERO_STATUSES + DEFERRAL_DROPPED_STATUSES)
#: The report keys a deferral study's progress block holds before the read
#: point (reading 14), besides the registry facts.
DEFERRAL_PROGRESS_KEYS = ("entries", "legs_per_arm", "weeks_elapsed", "read_point", "pending_b")
#: The registry facts a frozen deferral read is only valid for (beyond
#: start_date, arms and rebased_at): the deferral-only identity keys.
DEFERRAL_IDENTITY_KEYS = ("kind", "min_usable_pairs", "min_effect")
#: A B entry price within this relative distance of the prior stored close
#: counts as "opened at the prior close" (PR 1 walkthrough: the vendor bar was
#: not yet published; disclosed, never corrected).
_PRIOR_CLOSE_REL_TOL = 1e-9
_DEFERRAL_DROP_KEYS = DEFERRAL_DROPPED_STATUSES + (
    "pending_at_hard_stop", "missing_leg", "row_lost", "mark_gap", "unpriced", "unknown_status")


def _is_deferral(study: Any) -> bool:
    return getattr(study, "kind", None) == KIND_DEFERRAL


def deferral_entries(deferrals: Optional[pd.DataFrame], study: RuleStudy) -> List[Dict[str, Any]]:
    """One record per deferral row of the study (one per extended entry), in
    entry order (A's ``source_entry_ts``, then symbol); a row whose entry time
    cannot be parsed is left out."""
    if deferrals is None or len(deferrals) == 0:
        return []
    df = deferrals
    if "study_id" in df.columns:
        df = df[df["study_id"].astype(str) == str(study.study_id)]
    out: Dict[Tuple[str, pd.Timestamp], Dict[str, Any]] = {}
    for r in df.to_dict("records"):
        ts = _ts(r.get("source_entry_ts"))
        if ts is None:
            continue
        key = (str(r.get("symbol") or "").upper(), ts)
        out.setdefault(key, dict(r, symbol=key[0], source_entry_ts=ts, status=str(r.get("status") or "")))
    return sorted(out.values(), key=lambda r: (r["source_entry_ts"], r["symbol"]))


def _session_close_utc(d: date) -> datetime:
    """The regular close of ET session ``d`` (aware UTC): 13:00 ET on a known
    half day, 16:00 otherwise. With the calendar unavailable it is 13:00, the
    earlier (stricter) close: a mark then waits rather than predate an entry."""
    try:
        from shared.market_hours import nyse_early_close

        early = nyse_early_close(d)
    except Exception:  # noqa: BLE001 -- unknown: the stricter close
        early = None
    hour = 16 if early is False else 13
    return datetime(d.year, d.month, d.day, hour, 0, tzinfo=_ET).astimezone(timezone.utc)


def _leg_entry_instant(leg: Mapping[str, Any]) -> Optional[pd.Timestamp]:
    """The later of the leg's source entry time and its open time (A: its real
    fill; B: the regular cycle that opened it)."""
    ts = [t for t in (_ts(leg.get("source_entry_ts")), _ts(leg.get("opened_at"))) if t is not None]
    return max(ts) if ts else None


def _mark_leg(leg: Mapping[str, Any], sym: StoredCloses, last_day: date, close_at: datetime,
              today: date) -> Tuple[str, Optional[float], bool]:
    """``(state, net, marked)`` of one leg at the read (S4 and S6; the S3 mark
    rule): ``ok`` with its net
    return, ``pending`` (the mark close is not later than the entry, or may
    still be stored), ``gap`` (the close is missing for good) or ``unpriced``.
    A leg closed before the read day keeps its stored ``net_ret``; an open leg,
    or one closed on the read day (or later), is marked at ``last_day``'s
    stored close with the exit cost (the S3 rule)."""
    status = leg.get("status")
    if status == "closed":
        x = _et_date(leg.get("exit_ts"))
        if x is None:
            return "unpriced", None, False
        if x < today:
            net = _finite(leg.get("net_ret"))
            return ("ok", net, False) if net is not None else ("unpriced", None, False)
    elif status != "open":
        return "unpriced", None, False
    entry = _leg_entry_instant(leg)
    if entry is None:
        return "unpriced", None, True
    if entry >= pd.Timestamp(close_at):
        # A post entry (or a B opened today) needs a LATER session's close.
        return "pending", None, True
    mark = sym.get(last_day)
    if mark is None:
        return sym.missing_kind(last_day), None, True
    _gross, net = leg_returns(leg.get("source_entry_price"), mark, qty=leg.get("qty"),
                              market_cap=leg.get("market_cap"))
    net_f = _finite(net)
    return ("ok", net_f, True) if net_f is not None else ("unpriced", None, True)


#: The S4 name of :func:`_mark_leg` (kept: the report re-exports it).
_deferral_mark = _mark_leg


def _mean(values: List[float]) -> Optional[float]:
    return float(np.mean(np.asarray(values, dtype=float))) if values else None


def _split(pairs: List[Mapping[str, Any]]) -> Dict[str, Any]:
    d = [p["d"] for p in pairs]
    return {"pairs": len(d), "mean_d": _mean(d)}


def _deferral_exploratory(pairs: List[Dict[str, Any]], study: RuleStudy, entries: List[Mapping[str, Any]],
                          decisions: Optional[pd.DataFrame], today: date,
                          stored: Mapping[str, StoredCloses]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(exploratory, disclosures)`` at the read. Exploratory never changes
    the verdict: d by decision session and by A's recorded spread (median
    split), the cancelled share and exited-first count, B's open lag, pairs
    whose legs opened under different multiples, and the coverage line.
    Disclosures: cancels where ``Action_Signal_Pre_Macro`` was still BUY
    (operator answer 2) and B legs opened at the prior stored close (the
    vendor's bar not yet published at the eligible cycle; PR 1 walkthrough)."""
    from execution.rule_shadow import DEFERRAL_BUY_SIGNALS

    by_session = {s: _split([p for p in pairs if p["session"] == s]) for s in ("pre", "post")}
    other = [p for p in pairs if p["session"] not in ("pre", "post")]
    if other:
        by_session["other"] = _split(other)
    known = [p for p in pairs if p["spread_bps"] is not None]
    median = float(np.median([p["spread_bps"] for p in known])) if known else None
    by_spread = {
        "median_bps": median,
        "below_median": _split([p for p in known if p["spread_bps"] < median]) if known else _split([]),
        "at_or_above_median": _split([p for p in known if p["spread_bps"] >= median]) if known else _split([]),
        "unknown_spread": len(pairs) - len(known),
    }
    cancelled = [p for p in pairs if p["status"] == "deferred_cancelled"]
    lags = [p["b_lag_hours"] for p in pairs if p["b_lag_hours"] is not None]
    mult_changed = sum(1 for p in pairs if len(p["multiples"]) == 2 and None not in p["multiples"]
                       and abs(p["multiples"][0] - p["multiples"][1]) > 1e-9)
    registered = float(study.control_value)
    off_registered = sum(1 for p in pairs for m in p["multiples"] if m is not None
                         and abs(m - registered) > 1e-9)
    coverage: Dict[str, Any] = {"study_entries": len(entries), "extended_taken_decisions": None,
                                "reason": None}
    if decisions is None:
        coverage["reason"] = "live entry decisions unreadable"
    else:
        df = decisions
        try:
            if "strategy_id" in df.columns:
                df = df[df["strategy_id"] == "main_pipeline"]
            df = df[(df["outcome"] == "taken") & df["session"].isin(["pre", "post"])]
            td = pd.to_datetime(df["trading_date"], errors="coerce").dt.date
            df = df[td.notna() & (td >= study.start_date) & (td <= today)]
            coverage["extended_taken_decisions"] = int(len(df))
        except Exception as exc:  # noqa: BLE001 -- exploratory: unavailable, never 0
            coverage["reason"] = f"coverage unavailable: {type(exc).__name__}"
    exploratory = {
        "d_by_session": by_session,
        "d_by_spread": by_spread,
        "cancelled": len(cancelled),
        "cancelled_share": (len(cancelled) / len(pairs)) if pairs else None,
        "exited_first": sum(1 for p in pairs if p["status"] == "a_exited_first"),
        "b_open_lag_hours": {"n": len(lags), "mean": _mean(lags),
                             "median": float(np.median(lags)) if lags else None},
        "pairs_opened_under_different_multiples": mult_changed,
        "legs_opened_off_registered_multiple": off_registered,
        "multiple_note": ("from the multiple each leg recorded at open (A vs B, and vs the registered "
                          f"{registered:g}); a change while both legs were open is not recorded per cycle"),
        "coverage": coverage,
    }
    prior_close = unchecked = 0
    for p in pairs:
        b = p.get("b_leg")
        if b is None:
            continue
        day = _et_date(b.get("opened_at"))
        px = _finite(b.get("source_entry_price"))
        sym = stored.get(p["symbol"])
        i = bisect.bisect_left(sym.dates, day) if (sym is not None and day is not None) else 0
        if px is None or sym is None or day is None or i == 0:
            unchecked += 1
            continue
        prev = sym.closes[sym.dates[i - 1]]
        if abs(px - prev) <= _PRIOR_CLOSE_REL_TOL * max(abs(prev), 1.0):
            prior_close += 1
    disclosures = {
        "cancelled_with_pre_macro_buy": sum(
            1 for p in cancelled if str(p.get("b_pre_macro_signal") or "").strip().upper() in DEFERRAL_BUY_SIGNALS),
        "b_opened_at_prior_close": prior_close,
        "b_prior_close_unchecked": unchecked,
        "b_prior_close_note": ("B legs whose entry price equals the stored close of the session before B's "
                               "open: the day's vendor bar was likely not yet published at the eligible "
                               "cycle, so B opened at the prior close. Disclosed, not corrected."),
    }
    return exploratory, disclosures


def _build_deferral_report(
    study: RuleStudy,
    legs: pd.DataFrame,
    deferrals: Optional[pd.DataFrame],
    real_closes: Optional[List[Mapping[str, Any]]],
    today: date,
    decisions: Optional[pd.DataFrame] = None,
    *,
    deferrals_error: Optional[str] = None,
    leg_closes: Optional[Mapping[str, Any]] = None,
    compute_results: bool = True,
    weeks_elapsed_fn: Callable[[RuleStudy, date], float] = weeks_elapsed,
    lower_bound_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """The deferral-study (S4) report; see the comment above."""
    lower_bound_fn = lower_bound_fn or sign_flip_lower_bound
    legs = legs if legs is not None else pd.DataFrame()
    weeks = weeks_elapsed_fn(study, today)
    hard_stop = weeks >= study.hard_stop_weeks
    planned = int(study.planned_entries)
    rep: Dict[str, Any] = {
        "kind": KIND_DEFERRAL,
        "study_id": study.study_id,
        "title": study.title,
        "doc_path": study.doc_path,
        "start_date": study.start_date.isoformat(),
        **freeze_identity(study),
        "today_et": today.isoformat(),
        "arms": dict(study.arms),
        "control_arm": study.control_arm,
        "planned_entries": planned,
        "min_usable_pairs": study.min_usable_pairs,
        "hard_stop_weeks": study.hard_stop_weeks,
        "hard_stop": bool(hard_stop),
        "report_only": True,
        "entries": None,
        "legs_per_arm": _leg_counts(legs, study),
        "weeks_elapsed": round(weeks, 2),
        "pending_b": None,
        "deferrals_unavailable": None,
        "read_point": False,
        "read_point_reason": None,
        "results": None,
        "recommended_arm": None,
    }
    if deferrals is None:
        # Which entries exist and which B rows resolved is unknown: no read.
        rep["deferrals_unavailable"] = deferrals_error or "deferral rows unavailable"
        return rep
    entries = deferral_entries(deferrals, study)
    # At the hard stop the cohort is the entries made by then (registration:
    # "the cohort is every entry resolved by then; those still pending are
    # dropped and counted"). An entry after the hard-stop instant is never in
    # it: it would otherwise join the cohort while the read pends and, as a
    # post entry or a B opened after the mark session, hold the freeze back
    # with ``marks_pending`` again and again (batch review 11).
    stop_at = _ts(hard_stop_instant(study)) if hard_stop else None
    eligible, post_stop = _cut_at_hard_stop(entries, stop_at)
    cohort = eligible[:planned]

    def _resolved_by_then(e: Mapping[str, Any]) -> bool:
        if e["status"] == DEFERRAL_STATUS_PENDING:
            return False
        if stop_at is None:
            return True
        # Resolved by the hard stop: a B that resolved after it (or whose
        # resolution time is unreadable) was still pending at the stop.
        at = _ts(e.get("resolved_at"))
        return at is not None and at <= stop_at

    resolved = len(eligible) >= planned and all(_resolved_by_then(e) for e in cohort)
    read_point = resolved or hard_stop
    rep.update(
        entries=len(entries),
        pending_b=sum(1 for e in entries if e["status"] == DEFERRAL_STATUS_PENDING),
        read_point=bool(read_point),
        read_point_reason=("planned entries reached and every cohort deferral resolved" if resolved
                           else "hard stop reached" if hard_stop else None),
    )
    if not read_point:
        return rep  # progress only: no d, no mean, no p, no verdict, no agreement rate
    rep["cohort_entries"] = len(cohort)
    if stop_at is not None:
        rep.update(_hard_stop_disclosure(stop_at, post_stop))
        rep["resolved_after_hard_stop"] = sum(
            1 for e in cohort if e["status"] != DEFERRAL_STATUS_PENDING and not _resolved_by_then(e))
    rep["shadow_agreement"] = shadow_agreement(entry_table(legs, study), study, real_closes, today)
    if not compute_results:
        rep["results_computed"] = False  # the API path: the read point only, nothing measured
        return rep
    if leg_closes is None:
        rep["marks_unavailable"] = "leg symbols' stored closes unavailable: open legs cannot be marked"
        return rep
    cal = session_days(today - timedelta(days=21), today)
    if not cal:
        rep["marks_unavailable"] = "no completed session before the read day"
        return rep
    last_day = cal[-1]
    close_at = _session_close_utc(last_day)
    rep["mark_session"] = last_day.isoformat()

    by_key: Dict[Tuple[str, str, pd.Timestamp], Mapping[str, Any]] = {}
    if not legs.empty:
        for leg in legs[legs["study_id"] == study.study_id].to_dict("records"):
            ts = _ts(leg.get("source_entry_ts"))
            if ts is not None:
                by_key[(str(leg.get("arm")), str(leg.get("symbol")).upper(), ts)] = leg
    stored: Dict[str, StoredCloses] = {}

    def _closes(sym_name: str) -> StoredCloses:
        if sym_name not in stored:
            got = leg_closes.get(sym_name)
            stored[sym_name] = got if isinstance(got, StoredCloses) else StoredCloses(got, today)
        return stored[sym_name]

    ctl, treat = study.control_arm, study.treatment_arms[0]
    dropped = {k: 0 for k in _DEFERRAL_DROP_KEYS}
    pairs: List[Dict[str, Any]] = []
    pending_legs = 0
    marked = 0
    for e in cohort:
        st = e["status"]
        if not _resolved_by_then(e):
            dropped["pending_at_hard_stop"] += 1
            continue
        if st in DEFERRAL_DROPPED_STATUSES:
            dropped[st] += 1
            continue
        if st not in DEFERRAL_KNOWN_STATUSES:
            dropped["unknown_status"] += 1
            continue
        key = (e["symbol"], e["source_entry_ts"])
        a = by_key.get((ctl,) + key)
        b = by_key.get((treat,) + key) if st == DEFERRAL_STATUS_OPENED else None
        if a is None or (st == DEFERRAL_STATUS_OPENED and b is None):
            dropped["missing_leg"] += 1
            continue
        if "row_lost" in (a.get("status"), (b or {}).get("status")):
            dropped["row_lost"] += 1
            continue
        sym = _closes(e["symbol"])
        marks = [_mark_leg(leg, sym, last_day, close_at, today) for leg in (a, b) if leg is not None]
        states = {m[0] for m in marks}
        if "pending" in states:
            pending_legs += sum(1 for m in marks if m[0] == "pending")
            continue
        if "gap" in states:
            dropped["mark_gap"] += 1
            continue
        if "unpriced" in states:
            dropped["unpriced"] += 1
            continue
        net_a = float(marks[0][1])
        net_b = float(marks[1][1]) if b is not None else 0.0
        marked += int(any(m[2] for m in marks))
        iso = e["source_entry_ts"].tz_convert(_ET).isocalendar()
        lag = None
        if b is not None:
            t_b = _ts(b.get("opened_at"))
            if t_b is not None:
                lag = (t_b - e["source_entry_ts"]).total_seconds() / 3600.0
        pairs.append({
            "symbol": e["symbol"], "status": st, "d": net_b - net_a, "net_a": net_a, "net_b": net_b,
            "week": f"{iso[0]}-W{iso[1]:02d}", "session": str(e.get("decision_session") or ""),
            "spread_bps": _finite(e.get("ext_spread_bps")), "b_lag_hours": lag,
            "b_pre_macro_signal": e.get("b_pre_macro_signal"), "b_leg": b,
            "multiples": ((_finite(a.get("atr_multiple")), _finite(b.get("atr_multiple"))) if b is not None
                          else (_finite(a.get("atr_multiple")),)),
        })
    if pending_legs:
        # Never frozen, and nothing measured is shown until every mark exists.
        rep["marks_pending"] = (f"{pending_legs} legs need a close later than their entry that is not "
                                f"stored yet (mark session {last_day.isoformat()})")
        return rep

    d = [p["d"] for p in pairs]
    wk = [p["week"] for p in pairs]
    net_a = [p["net_a"] for p in pairs]
    net_b = [p["net_b"] for p in pairs]
    kw = dict(alpha=study.one_sided_alpha, draws=study.bootstrap_draws, seed=study.bootstrap_seed)
    inf = lower_bound_fn(d, wk, **kw)
    mirror = lower_bound_fn([-x for x in d], wk, **kw)
    p_up, p_low = inf.get("p_value"), mirror.get("p_value")
    p5_b, p5_a = _pct(net_b, TAIL_PCT), _pct(net_a, TAIL_PCT)
    tail_ok = None if (p5_b is None or p5_a is None) else bool(p5_b >= p5_a - _DEGENERATE_STD)
    exploratory, disclosures = _deferral_exploratory(pairs, study, eligible, decisions,
                                                     _coverage_through(today, stop_at), stored)
    agreement = rep["shadow_agreement"]
    rate = agreement.get("rate")
    n_min = int(study.min_usable_pairs or 0)
    eff = float(study.min_effect)
    alpha = float(study.one_sided_alpha)
    mean_d = inf.get("mean")
    res: Dict[str, Any] = {
        "multiple": float(study.arms[treat]),
        "pairs": len(d),
        "min_usable_pairs": n_min,
        "dropped": dropped,
        "marked_to_market": marked,
        "mean_d": mean_d,
        "min_effect": eff,
        "p_value": p_up,
        "p_value_lower": p_low,
        "lower_bound": inf.get("lower_bound"),
        "lower_bound_level": 1.0 - alpha,
        "clusters": inf.get("clusters"),
        "inference_note": inf.get("reason"),
        "p5_arm": p5_b,
        "p5_control": p5_a,
        "tail_no_worse": tail_ok,
        "verdict_sub_reason": None,
        "exploratory": exploratory,
        "disclosures": disclosures,
    }
    if rate is not None and rate < study.min_shadow_agreement:
        res["verdict"] = VERDICT_SHADOW_INVALID
        res["verdict_reason"] = f"A-shadow agreement {rate:.1%} < {study.min_shadow_agreement:.0%}"
    elif len(d) < n_min:
        # Operator answer 3: freezes even with the agreement unavailable.
        res["verdict"] = VERDICT_UNDERPOWERED
        res["verdict_reason"] = (f"{len(d)} usable pairs < {n_min} needed: not measured"
                                 + ("" if rate is not None
                                    else f" (shadow agreement unavailable: {agreement.get('reason')})"))
    elif rate is None:
        res["verdict"] = None
        res["verdict_reason"] = f"shadow agreement unavailable: {agreement.get('reason')}"
    elif (mean_d is not None and mean_d >= eff - _DEGENERATE_STD and p_up is not None and p_up < alpha
          and tail_ok):
        res["verdict"] = VERDICT_ADOPT
        res["verdict_reason"] = (f"mean d >= {eff:g}, one-sided p < {alpha:g} and B's 5th-percentile trade "
                                 "no worse than A's: defer extended BUYs to the open (report-only)")
    else:
        res["verdict"] = VERDICT_KEEP
        if mean_d is not None and mean_d <= -eff + _DEGENERATE_STD and p_low is not None and p_low < alpha:
            res["verdict_sub_reason"] = "extended_better"
            res["verdict_reason"] = (f"mean d <= -{eff:g} with the mirrored p < {alpha:g}: extended entries "
                                     "are the better rule; keep them")
        elif p_up is None:
            res["verdict_reason"] = (f"inference unavailable ({inf.get('reason')}); cannot adopt, keep the "
                                     "extended entries")
        else:
            res["verdict_reason"] = "decision rule not met; keep the extended entries"
    rep["results"] = {treat: res}
    if res["verdict"] == VERDICT_ADOPT:
        rep["recommended_arm"] = treat
    rep["adoption_note"] = ("report-only: no paper setting turns extended BUYs off, so an ADOPT is a "
                            "recommendation the operator applies (the S3 arm H rule); auto-adoption writes nothing")
    return rep


def _load_deferrals(store: Any, study: RuleStudy) -> Tuple[Optional[pd.DataFrame], Optional[str]]:
    """``(deferral rows, None)`` or ``(None, reason)``: a strict read of the
    study's ``rule_shadow_deferrals`` rows (a store without the method or the
    read failing is unavailable, never "no entries")."""
    fn = getattr(store, "read_deferrals", None) if store is not None else None
    if not callable(fn):
        return None, "RuleShadowStore.read_deferrals is not available"
    try:
        return fn(study.study_id, strict=True), None
    except Exception as exc:  # noqa: BLE001 -- reported; never frozen as an empty read
        return None, f"deferral rows unreadable: {type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Sizing studies (kind="sizing", S6)
# ---------------------------------------------------------------------------
#
# docs/experiments/s6_sizing.md (the 2026-11-28 D2 notes) and
# .claude/study_automation_d2_s6_implementation_plan.md section 3. One entry =
# one ``rule_shadow_sizing`` row (written with both legs in one transaction):
# both legs open at the real fill with the real qty, so they have the same
# return r_i (arm A's leg ``net_ret``, or its mark by the S3 rule; a B return
# that differs is counted, A's is kept). w_A is the live weight the cycle
# logged, w_B the probe as live applies it (w_B = w_A on a probe entry).
#
#   d_i = reference_equity x (w_B - w_A) x r_i   (dollars per $100k)
#
# The cohort is the first ``planned_entries`` (100) sizing rows by entry time;
# a dropped pair (row_lost, a mark gap, an unreadable weight, a missing leg)
# still counts toward the 100 and is itself counted. Divergent: |w_B - w_A| >
# 1e-9 (weights only, never returns). Progress before the read point shows
# exactly the registered fields: entries, legs per arm, the divergent count,
# weeks elapsed and the read point (no d, mean, p, verdict or agreement rate).
#
# Read point: the 100th entry is recorded, or the hard stop (26 weeks). With
# the complete cohort holding fewer than ``min_divergent`` (25) divergent
# entries, or at the hard stop with fewer than 100 entries or 25 divergent,
# the read is UNDERPOWERED from the weights alone (operator answer 3: it
# freezes even with the agreement unavailable and needs no mark). Otherwise
# every cohort leg must be closed or have a stored mark close later than its
# entry, else the read pends. Verdicts in order: SHADOW_INVALID (agreement
# measurable and < 0.90) -> UNDERPOWERED -> pending (agreement unavailable) ->
# NOT_COMPARABLE (sum w_B > max_weight_ratio x sum w_A over all cohort rows'
# recorded weights) -> ADOPT (the seeded week-clustered sign-flip lower bound
# of mean d > 0 and B's 5th-percentile dollar outcome no worse than A's) ->
# KEEP (``kelly_better`` when the mirrored bound on -d is > 0).

VERDICT_NOT_COMPARABLE = "NOT_COMPARABLE"
#: Two weights differ when they are more than this apart (plan section 3).
SIZING_DIVERGENT_TOL = 1e-9
#: The report keys a sizing study's progress block holds before the read
#: point, besides the registry facts (plan section 3).
SIZING_PROGRESS_KEYS = ("entries", "legs_per_arm", "divergent_pairs_in_cohort", "weeks_elapsed", "read_point")
#: The registry facts a frozen sizing read is only valid for (beyond
#: start_date, arms and rebased_at): the sizing-only identity keys.
SIZING_IDENTITY_KEYS = ("kind", "reference_equity", "max_weight_ratio")
#: A B leg whose return differs from A's by more than this is counted.
_SIZING_RETURN_TOL = 1e-12
_SIZING_DROP_KEYS = ("weight_unreadable", "missing_leg", "row_lost", "mark_gap", "unpriced")


def _is_sizing(study: Any) -> bool:
    return getattr(study, "kind", None) == KIND_SIZING


def sizing_entries(sizing: Optional[pd.DataFrame], study: RuleStudy) -> List[Dict[str, Any]]:
    """One record per ``rule_shadow_sizing`` row of the study, in entry order
    (``source_entry_ts``, then symbol), with ``w_a`` / ``w_b`` as finite
    floats (None when unreadable: such an entry stays in the cohort and its
    pair is dropped as ``weight_unreadable``) and ``divergent``. A row whose
    entry time cannot be parsed is left out."""
    if sizing is None or len(sizing) == 0:
        return []
    df = sizing
    if "study_id" in df.columns:
        df = df[df["study_id"].astype(str) == str(study.study_id)]
    out: Dict[Tuple[str, pd.Timestamp], Dict[str, Any]] = {}
    for r in df.to_dict("records"):
        ts = _ts(r.get("source_entry_ts"))
        if ts is None:
            continue
        key = (str(r.get("symbol") or "").upper(), ts)
        w_a, w_b = _finite(r.get("w_a")), _finite(r.get("w_b"))
        if w_a is not None and w_a <= 0:
            w_a = None  # the collection never writes one: unreadable, never a weight
        if w_b is not None and w_b < 0:
            w_b = None
        div = None if (w_a is None or w_b is None) else abs(w_b - w_a) > SIZING_DIVERGENT_TOL
        out.setdefault(key, dict(r, symbol=key[0], source_entry_ts=ts, w_a=w_a, w_b=w_b, divergent=div))
    return sorted(out.values(), key=lambda r: (r["source_entry_ts"], r["symbol"]))


def _sizing_weight_totals(rows: List[Mapping[str, Any]]) -> Dict[str, Any]:
    """Sums of the recorded weights (outcome-free), the guard's input."""
    readable = [r for r in rows if r["w_a"] is not None and r["w_b"] is not None]
    return {
        "entries": len(rows),
        "readable": len(readable),
        "unreadable": len(rows) - len(readable),
        "sum_w_a": float(sum(r["w_a"] for r in readable)),
        "sum_w_b": float(sum(r["w_b"] for r in readable)),
    }


def _sizing_exploratory(pairs: List[Dict[str, Any]], cohort: List[Mapping[str, Any]], study: RuleStudy,
                        entries: List[Mapping[str, Any]], decisions: Optional[pd.DataFrame],
                        today: date) -> Dict[str, Any]:
    """Exploratory, at the read only; never changes the verdict: mean weight
    per arm, the divergent share, d per unit of total weight, legs per probe
    value, pairs whose legs opened under different multiples (or off the
    registered one), ``sizing_source`` counts, the sizing-path split, B's
    withholding reasons, entry-snapshot weight mismatches and the coverage
    line (main_pipeline taken decisions since the start vs the study's
    entries). ``pairs`` may be empty (a weights-only verdict)."""
    readable = [e for e in cohort if e["w_a"] is not None and e["w_b"] is not None]
    n_div = sum(1 for e in readable if e["divergent"])

    def _counts(field_name: str, rows: Iterable[Mapping[str, Any]]) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for e in rows:
            v = e.get(field_name)
            k = "unknown" if v is None or (isinstance(v, float) and not math.isfinite(v)) else str(v)
            out[k] = out.get(k, 0) + 1
        return dict(sorted(out.items()))

    by_probe: Dict[str, int] = {}
    for e in cohort:
        p = _finite(e.get("probe_setting"))
        k = "unknown" if p is None else f"{p:g}"
        by_probe[k] = by_probe.get(k, 0) + 1
    by_path: Dict[str, List[Dict[str, Any]]] = {}
    for p in pairs:
        k = str(p.get("sizing_path") or "unknown")
        by_path.setdefault(k, []).append(p)
    path_split = {k: {"pairs": len(v), "divergent": sum(1 for p in v if p["divergent"]),
                      "mean_d": _mean([p["d"] for p in v])} for k, v in sorted(by_path.items())}
    registered = float(study.arms[study.control_arm])
    mult_changed = sum(1 for p in pairs if None not in p["multiples"]
                       and abs(p["multiples"][0] - p["multiples"][1]) > 1e-9)
    off_registered = sum(1 for p in pairs for m in p["multiples"] if m is not None and abs(m - registered) > 1e-9)
    mismatch = unknown_snap = 0
    for e in cohort:
        snap = _finite(e.get("snapshot_weight"))
        if snap is None or e["w_a"] is None:
            unknown_snap += 1
        elif abs(snap - e["w_a"]) > SIZING_DIVERGENT_TOL:
            mismatch += 1
    sum_d = sum(p["d"] for p in pairs)
    total_w = sum(p["w_a"] + p["w_b"] for p in pairs)
    coverage: Dict[str, Any] = {"study_entries": len(entries), "taken_decisions": None, "reason": None}
    if decisions is None:
        coverage["reason"] = "live entry decisions unreadable"
    else:
        try:
            df = decisions
            if "strategy_id" in df.columns:
                df = df[df["strategy_id"] == "main_pipeline"]
            df = df[df["outcome"] == "taken"]
            td = pd.to_datetime(df["trading_date"], errors="coerce").dt.date
            df = df[td.notna() & (td >= study.start_date) & (td <= today)]
            coverage["taken_decisions"] = int(len(df))
        except Exception as exc:  # noqa: BLE001 -- exploratory: unavailable, never 0
            coverage["reason"] = f"coverage unavailable: {type(exc).__name__}"
    return {
        "mean_weight_a": _mean([e["w_a"] for e in readable]),
        "mean_weight_b": _mean([e["w_b"] for e in readable]),
        "divergent_share": (n_div / len(readable)) if readable else None,
        "d_per_unit_total_weight": (sum_d / (float(study.reference_equity) * total_w)
                                    if pairs and total_w >= _DEGENERATE_STD else None),
        "d_per_unit_note": "sum d / (reference_equity x sum (w_A + w_B)) over the usable pairs",
        "entries_per_probe_setting": dict(sorted(by_probe.items())),
        "sizing_source": _counts("sizing_source", cohort),
        "w_b_reason": _counts("w_b_reason", cohort),
        "sizing_path": path_split,
        "sizing_path_entries": _counts("sizing_path", cohort),
        "pairs_opened_under_different_multiples": mult_changed,
        "legs_opened_off_registered_multiple": off_registered,
        "multiple_note": ("from the multiple each leg recorded at open (A vs B, and vs the registered "
                          f"{registered:g}); both legs stop at the live multiple each cycle, and a change while "
                          "they were open is not recorded per cycle"),
        "snapshot_weight_mismatches": mismatch,
        "snapshot_weight_unknown": unknown_snap,
        "gross_cap_note": ("arm B ignores the paper probe's MAX_PORTFOLIO_GROSS budget (shadow legs hold no "
                           "capital): a cycle where live would have run out of probe gross is not modelled"),
        "coverage": coverage,
    }


def _build_sizing_report(
    study: RuleStudy,
    legs: pd.DataFrame,
    sizing: Optional[pd.DataFrame],
    real_closes: Optional[List[Mapping[str, Any]]],
    today: date,
    decisions: Optional[pd.DataFrame] = None,
    *,
    sizing_error: Optional[str] = None,
    leg_closes: Optional[Mapping[str, Any]] = None,
    compute_results: bool = True,
    weeks_elapsed_fn: Callable[[RuleStudy, date], float] = weeks_elapsed,
    lower_bound_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """The sizing-study (S6) report; see the comment above."""
    lower_bound_fn = lower_bound_fn or sign_flip_lower_bound
    legs = legs if legs is not None else pd.DataFrame()
    weeks = weeks_elapsed_fn(study, today)
    hard_stop = weeks >= study.hard_stop_weeks
    planned = int(study.planned_entries)
    n_div_min = int(study.min_divergent)
    ctl, treat = study.control_arm, study.treatment_arms[0]
    rep: Dict[str, Any] = {
        "kind": KIND_SIZING,
        "study_id": study.study_id,
        "title": study.title,
        "doc_path": study.doc_path,
        "start_date": study.start_date.isoformat(),
        **freeze_identity(study),
        "today_et": today.isoformat(),
        "arms": dict(study.arms),
        "control_arm": ctl,
        "planned_entries": planned,
        "min_divergent": n_div_min,
        "hard_stop_weeks": study.hard_stop_weeks,
        "hard_stop": bool(hard_stop),
        "entries": None,
        "legs_per_arm": _leg_counts(legs, study),
        "divergent_pairs_in_cohort": None,
        "weeks_elapsed": round(weeks, 2),
        "sizing_unavailable": None,
        "read_point": False,
        "read_point_reason": None,
        "results": None,
        "recommended_arm": None,
    }
    if sizing is None:
        # Which entries exist and what each arm weighed is unknown: no read.
        rep["sizing_unavailable"] = sizing_error or "sizing rows unavailable"
        return rep
    entries = sizing_entries(sizing, study)
    # At the hard stop the cohort is the entries made by then (registration:
    # "UNDERPOWERED: the hard stop came short of n or of 25 divergent
    # pairs"): one made after the hard-stop instant never enters it, so a
    # late read cannot complete a cohort the hard stop left short, nor wait
    # on a post-stop entry's marks (batch review 11, as S4).
    stop_at = _ts(hard_stop_instant(study)) if hard_stop else None
    eligible, post_stop = _cut_at_hard_stop(entries, stop_at)
    cohort = eligible[:planned]
    n_div = sum(1 for e in cohort if e["divergent"])
    complete = len(eligible) >= planned
    read_point = complete or hard_stop
    underpowered = read_point and (len(cohort) < planned or n_div < n_div_min)
    rep.update(
        entries=len(entries),
        divergent_pairs_in_cohort={treat: n_div},
        read_point=bool(read_point),
        read_point_reason=(
            (f"planned entries reached with {n_div} divergent (< {n_div_min}): underpowered from the weights"
             if underpowered else "planned entries and divergent pairs reached") if complete
            else "hard stop reached" if hard_stop else None),
    )
    if not read_point:
        return rep  # progress only: no d, no mean, no p, no verdict, no agreement rate
    rep["cohort_entries"] = len(cohort)
    if stop_at is not None:
        rep.update(_hard_stop_disclosure(stop_at, post_stop))
    rep["shadow_agreement"] = shadow_agreement(entry_table(legs, study), study, real_closes, today)
    if not compute_results:
        rep["results_computed"] = False  # the API path: the read point only, nothing measured
        return rep

    agreement = rep["shadow_agreement"]
    rate = agreement.get("rate")
    eq = float(study.reference_equity)
    ratio = float(study.max_weight_ratio)
    alpha = float(study.one_sided_alpha)
    totals = _sizing_weight_totals(cohort)
    guard_hit = totals["sum_w_b"] > ratio * totals["sum_w_a"] + _DEGENERATE_STD
    res: Dict[str, Any] = {
        "multiple": float(study.arms[treat]),
        "reference_equity": eq,
        "cohort_entries": len(cohort),
        "divergent": n_div,
        "min_divergent": n_div_min,
        "weights": dict(totals, max_weight_ratio=ratio, ratio=(totals["sum_w_b"] / totals["sum_w_a"]
                                                                if totals["sum_w_a"] >= _DEGENERATE_STD
                                                                else None)),
        "pairs": None,
        "dropped": None,
        "marked_to_market": None,
        "b_return_mismatch": None,
        "mean_d": None,
        "lower_bound": None,
        "lower_bound_level": 1.0 - alpha,
        "lower_bound_kelly": None,
        "p_value": None,
        "clusters": None,
        "inference_note": None,
        "p5_arm": None,
        "p5_control": None,
        "tail_no_worse": None,
        "verdict": None,
        "verdict_reason": None,
        "verdict_sub_reason": None,
    }

    def _done(exploratory_pairs: List[Dict[str, Any]]) -> Dict[str, Any]:
        res["exploratory"] = _sizing_exploratory(exploratory_pairs, cohort, study, eligible, decisions,
                                                  _coverage_through(today, stop_at))
        rep["results"] = {treat: res}
        if res["verdict"] == VERDICT_ADOPT:
            rep["recommended_arm"] = treat
        rep["adoption_note"] = ("an ADOPT writes PAPER_PIPELINE_FLAT_PROBE_SIZING=True (paper only: every "
                                "main_pipeline paper BUY sized at the probe as live applies it; never the "
                                "advisory path or the Robinhood queue), with an audit row and --rollback")
        return rep

    if rate is not None and rate < study.min_shadow_agreement:
        res["verdict"] = VERDICT_SHADOW_INVALID
        res["verdict_reason"] = f"A-shadow agreement {rate:.1%} < {study.min_shadow_agreement:.0%}"
        return _done([])
    if underpowered:
        # Operator answer 3: decided from the weights alone (never a return),
        # and it freezes even with the agreement unavailable.
        res["verdict"] = VERDICT_UNDERPOWERED
        why = (f"{len(cohort)} entries / {n_div} divergent (< {planned} / {n_div_min}) at the hard stop"
               if not complete else f"the complete {planned}-entry cohort has {n_div} divergent (< {n_div_min})")
        res["verdict_reason"] = (f"{why}: not measured"
                                 + ("" if rate is not None
                                    else f" (shadow agreement unavailable: {agreement.get('reason')})"))
        return _done([])
    if rate is None:
        res["verdict_reason"] = f"shadow agreement unavailable: {agreement.get('reason')}"
        rep["results"] = {treat: res}  # pending: never frozen, hidden by freeze_or_load_read
        return rep
    if guard_hit:
        res["verdict"] = VERDICT_NOT_COMPARABLE
        res["verdict_reason"] = (f"sum w_B {totals['sum_w_b']:.4f} > {ratio:g} x sum w_A {totals['sum_w_a']:.4f} "
                                 f"over the {totals['readable']} cohort entries with readable weights: arm B "
                                 "carries more exposure, so a dollar difference is not comparable; nothing "
                                 "recommended")
        return _done([])

    if leg_closes is None:
        rep["marks_unavailable"] = "leg symbols' stored closes unavailable: open legs cannot be marked"
        return rep
    cal = session_days(today - timedelta(days=21), today)
    if not cal:
        rep["marks_unavailable"] = "no completed session before the read day"
        return rep
    last_day = cal[-1]
    close_at = _session_close_utc(last_day)
    rep["mark_session"] = last_day.isoformat()
    by_key: Dict[Tuple[str, str, pd.Timestamp], Mapping[str, Any]] = {}
    if not legs.empty:
        for leg in legs[legs["study_id"] == study.study_id].to_dict("records"):
            ts = _ts(leg.get("source_entry_ts"))
            if ts is not None:
                by_key[(str(leg.get("arm")), str(leg.get("symbol")).upper(), ts)] = leg
    stored: Dict[str, StoredCloses] = {}

    def _closes(sym_name: str) -> StoredCloses:
        if sym_name not in stored:
            got = leg_closes.get(sym_name)
            stored[sym_name] = got if isinstance(got, StoredCloses) else StoredCloses(got, today)
        return stored[sym_name]

    dropped = {k: 0 for k in _SIZING_DROP_KEYS}
    pairs: List[Dict[str, Any]] = []
    pending_legs = marked = mismatch = b_unmarked = 0
    for e in cohort:
        if e["w_a"] is None or e["w_b"] is None:
            dropped["weight_unreadable"] += 1
            continue
        key = (e["symbol"], e["source_entry_ts"])
        a, b = by_key.get((ctl,) + key), by_key.get((treat,) + key)
        if a is None:
            dropped["missing_leg"] += 1
            continue
        if "row_lost" in (a.get("status"), (b or {}).get("status")):
            dropped["row_lost"] += 1
            continue
        sym = _closes(e["symbol"])
        state, net, was_marked = _mark_leg(a, sym, last_day, close_at, today)
        if state == "pending":
            pending_legs += 1
            continue
        if state == "gap":
            dropped["mark_gap"] += 1
            continue
        if state != "ok" or net is None:
            dropped["unpriced"] += 1
            continue
        if b is None:
            b_unmarked += 1
        else:
            b_state, b_net, _bm = _mark_leg(b, sym, last_day, close_at, today)
            if b_state != "ok" or b_net is None:
                b_unmarked += 1
            elif abs(b_net - net) > _SIZING_RETURN_TOL:
                mismatch += 1  # A's return is kept (reading 5)
        marked += int(was_marked)
        r = float(net)
        pairs.append({
            "symbol": e["symbol"], "w_a": e["w_a"], "w_b": e["w_b"], "r": r, "divergent": bool(e["divergent"]),
            "d": eq * (e["w_b"] - e["w_a"]) * r, "dollars_a": eq * e["w_a"] * r, "dollars_b": eq * e["w_b"] * r,
            "week": _week_key(e["source_entry_ts"].tz_convert(_ET).date()),
            "sizing_path": e.get("sizing_path"),
            "multiples": (_finite(a.get("atr_multiple")), _finite((b or {}).get("atr_multiple"))),
        })
    if pending_legs:
        # Never frozen, and nothing measured is shown until every mark exists.
        rep["marks_pending"] = (f"{pending_legs} legs need a close later than their entry that is not "
                                f"stored yet (mark session {last_day.isoformat()})")
        return rep

    d = [p["d"] for p in pairs]
    wk = [p["week"] for p in pairs]
    kw = dict(alpha=alpha, draws=study.bootstrap_draws, seed=study.bootstrap_seed)
    inf = lower_bound_fn(d, wk, **kw)
    mirror = lower_bound_fn([-x for x in d], wk, **kw)
    lb, lb_k = inf.get("lower_bound"), mirror.get("lower_bound")
    p5_b = _pct([p["dollars_b"] for p in pairs], TAIL_PCT)
    p5_a = _pct([p["dollars_a"] for p in pairs], TAIL_PCT)
    tail_ok = None if (p5_b is None or p5_a is None) else bool(p5_b >= p5_a - _DEGENERATE_STD)
    usable = _sizing_weight_totals([{"w_a": p["w_a"], "w_b": p["w_b"]} for p in pairs])
    res.update(
        pairs=len(d), dropped=dropped, marked_to_market=marked, b_return_mismatch=mismatch,
        b_unmarked=b_unmarked, usable_weights={k: usable[k] for k in ("sum_w_a", "sum_w_b")},
        mean_d=inf.get("mean"), lower_bound=lb, lower_bound_kelly=lb_k, p_value=inf.get("p_value"),
        clusters=inf.get("clusters"), inference_note=inf.get("reason"), p5_arm=p5_b, p5_control=p5_a,
        tail_no_worse=tail_ok,
    )
    if lb is not None and lb > 0 and tail_ok:
        res["verdict"] = VERDICT_ADOPT
        res["verdict_reason"] = ("lower bound of mean d > 0 and B's 5th-percentile dollar outcome no worse than "
                                 "A's: size every paper BUY at the probe")
    else:
        res["verdict"] = VERDICT_KEEP
        if lb_k is not None and lb_k > 0:
            res["verdict_sub_reason"] = "kelly_better"
            res["verdict_reason"] = ("the mirrored lower bound (on -d) is > 0: the live Kelly weight did better; "
                                     "keep it")
        elif lb is None:
            res["verdict_reason"] = (f"inference unavailable ({inf.get('reason')}); cannot adopt, keep the live "
                                     "weight")
        else:
            res["verdict_reason"] = "decision rule not met; keep the live weight"
    return _done(pairs)


def _load_sizing(store: Any, study: RuleStudy) -> Tuple[Optional[pd.DataFrame], Optional[str]]:
    """``(sizing rows, None)`` or ``(None, reason)``: a strict read of the
    study's ``rule_shadow_sizing`` rows (a store without the method or the
    read failing is unavailable, never "no entries")."""
    fn = getattr(store, "read_sizing", None) if store is not None else None
    if not callable(fn):
        return None, "RuleShadowStore.read_sizing is not available"
    try:
        return fn(study.study_id, strict=True), None
    except Exception as exc:  # noqa: BLE001 -- reported; never frozen as an empty read
        return None, f"sizing rows unreadable: {type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Exit-rules studies (kind="exit_rules", S5)
# ---------------------------------------------------------------------------
#
# S2's exit read (study automation D2, S5 plan section 4) with the arms
# differing in the exit RULE: A = the live exits (signal, then the fixed
# k_act x ATR stop), B = A + a trailing stop, C = A + a time stop. Every arm's
# multiple is k_act, the live multiple in force at activation (the resolved
# ``arms``). Per entry d_X = net_X - net_A (``arm_pairs``, ``_leg_net``: an
# open leg is marked at its ``last_price``, so the read never waits on stored
# bars). Cohort: the first ``planned_entries`` (120) entries by entry time; at
# the hard stop only those made at or before its instant (``_cut_at_hard_stop``,
# disclosed). Read point (operator answer 5, NO early read): the cohort is full
# and every treatment arm has ``min_divergent`` (25) divergent pairs in it, or
# the hard stop (30 weeks). A complete cohort with an arm short of 25 waits for
# the hard stop, for every arm. The shadow agreement stays over every entry.
# Verdict per arm, in order: SHADOW_INVALID (agreement measured and < 0.90) ->
# UNDERPOWERED (cohort short of 120, or the arm short of 25 divergent pairs;
# it freezes even with the agreement unavailable) -> pending (agreement
# unavailable: never frozen) -> ADOPT (the seeded sign-flip one-sided
# 1 - alpha lower bound of mean d > 0 and the arm's 5th-percentile trade no
# worse than A's) -> KEEP. Two ADOPT arms: the higher lower bound is
# recommended. An ADOPT writes the arm's one paper-only key (D2 S5 PR 3:
# B PAPER_PIPELINE_TRAILING_STOP_ENABLED, C PAPER_PIPELINE_TIME_STOP_SESSIONS;
# ``rule_study_promotion``, its ``adoption_note``). Before
# the read point the report holds the registered progress only
# (:data:`EXIT_RULES_PROGRESS_KEYS`); a pending read shows no result.

#: The report keys an exit-rules study's progress block holds before the read
#: point, besides the registry facts (plan section 4, registration line 133:
#: entries, legs per arm by status, the divergent count per arm, the shadow
#: agreement; plus weeks, the read point, the hard stop, S2's guard disclosure
#: and k_act). Never a d, a mean, a bound, a verdict, a close reason, a time-stop
#: count, a high-water value, a wait or an exit price.
EXIT_RULES_PROGRESS_KEYS = ("entries", "legs_per_arm", "divergent_pairs_in_cohort", "guard_blocked_per_arm",
                            "row_lost_share", "shadow_agreement", "weeks_elapsed", "read_point",
                            "read_point_reason", "hard_stop", "activation_multiple")
#: The registry facts a frozen exit-rules read is only valid for (beyond
#: start_date, arms and rebased_at); a missing key counts as stale.
EXIT_RULES_IDENTITY_KEYS = ("kind", "exit_profiles", "multiple_at_activation", "activation_multiple")
#: Two high-water marks differ when they are more than this apart (relative).
_MARK_REL_TOL = 1e-9
_EXIT_SESSIONS = ("regular", "pre", "post")


def _is_exit_rules(study: Any) -> bool:
    return getattr(study, "kind", None) == KIND_EXIT_RULES


def activation_multiple(study: Any) -> Optional[float]:
    """k_act: the ``PAPER_PIPELINE_ATR_STOP_MULTIPLE`` the activation record
    saw (``activation_controls``), for an exit-rules study with
    ``multiple_at_activation``; None otherwise, or when the recorded value is
    missing, non-numeric, non-finite or <= 0 (``resolve_queued`` never
    resolves such a study active)."""
    if not _is_exit_rules(study) or not getattr(study, "multiple_at_activation", False):
        return None
    raw = dict(getattr(study, "activation_controls", None) or {}).get(EXIT_RULES_MULTIPLE_KEY)
    if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    v = float(raw)
    return v if math.isfinite(v) and v > 0 else None


def _exit_profile_dicts(study: Any) -> Dict[str, Dict[str, Any]]:
    import dataclasses

    return {str(a): dataclasses.asdict(p) for a, p in dict(getattr(study, "exit_profiles", {}) or {}).items()}


def _exit_rules_exploratory(cohort: List[Mapping[str, Any]], study: RuleStudy) -> Dict[str, Any]:
    """Exploratory, at the read only; never changes a verdict (plan section 4):
    per arm the closes by ``exit_session`` and by close reason, the time-stop
    closes and the summed ``time_stop_wait_cycles``, the mark's guard skips;
    per treatment arm the non-divergent pairs whose high-water marks differ
    from A's (a consistency check: the arms see one price path, so a pair that
    exits the same way carries the same mark; it should read 0)."""
    def _legs(arm: str) -> List[Mapping[str, Any]]:
        return [e["arms"][arm] for e in cohort if arm in e["arms"]]

    def _int_sum(legs: List[Mapping[str, Any]], col: str) -> int:
        return int(sum(int(v) for v in (_finite(leg.get(col)) for leg in legs) if v is not None))

    per_arm: Dict[str, Any] = {}
    for arm in study.arm_ids:
        legs = _legs(arm)
        closed = [leg for leg in legs if leg.get("status") == "closed"]
        by_session: Dict[str, int] = {}
        by_reason: Dict[str, int] = {}
        for leg in closed:
            sess = str(leg.get("exit_session") or "")
            k = sess if sess in _EXIT_SESSIONS else "unknown"
            by_session[k] = by_session.get(k, 0) + 1
            r = str(leg.get("close_reason") or "unknown")
            by_reason[r] = by_reason.get(r, 0) + 1
        per_arm[arm] = {
            "closes_by_exit_session": dict(sorted(by_session.items())),
            "close_reasons": dict(sorted(by_reason.items())),
            "time_stops": sum(1 for leg in closed if leg.get("close_reason") == TIME_STOP_CLOSE_REASON),
            "time_stop_wait_cycles": _int_sum(legs, "time_stop_wait_cycles"),
            "mark_guard_skips": _int_sum(legs, "high_water_guard_skips"),
        }
    ctl = study.control_arm
    marks: Dict[str, Dict[str, int]] = {}
    for arm in study.treatment_arms:
        differ = unknown = compared = 0
        for e in cohort:
            a, x = e["arms"].get(ctl), e["arms"].get(arm)
            if a is None or x is None or "row_lost" in (a.get("status"), x.get("status")) or not _same_exit(a, x):
                continue
            ma, mx = _finite(a.get("high_water_price")), _finite(x.get("high_water_price"))
            if ma is None or mx is None:
                unknown += 1
                continue
            compared += 1
            if abs(ma - mx) > _MARK_REL_TOL * max(1.0, abs(ma)):
                differ += 1
        marks[arm] = {"compared": compared, "differ": differ, "unknown": unknown}
    return {
        "per_arm": per_arm,
        "non_divergent_pairs_marks_differ": marks,
        "marks_note": ("non-divergent pairs (same exit as A) whose high-water marks differ from A's; the arms "
                       "see one price path, so this should read 0"),
    }


def _build_exit_rules_report(
    study: RuleStudy,
    legs: pd.DataFrame,
    real_closes: Optional[List[Mapping[str, Any]]],
    today: date,
    *,
    compute_results: bool = True,
    weeks_elapsed_fn: Callable[[RuleStudy, date], float] = weeks_elapsed,
    lower_bound_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """The exit-rules-study (S5) report; see the comment above."""
    lower_bound_fn = lower_bound_fn or sign_flip_lower_bound
    legs = legs if legs is not None else pd.DataFrame()
    entries = entry_table(legs, study)
    weeks = weeks_elapsed_fn(study, today)
    hard_stop = weeks >= study.hard_stop_weeks
    planned, n_div_min = int(study.planned_entries), int(study.min_divergent)
    stop_at = _ts(hard_stop_instant(study)) if hard_stop else None
    eligible, post_stop = _cut_at_hard_stop(entries, stop_at)
    cohort = eligible[:planned]
    leg_counts = _leg_counts(legs, study)
    divergent = {arm: divergent_count(cohort, study, arm) for arm in study.treatment_arms}
    agreement = shadow_agreement(entries, study, real_closes, today)
    n_reached = len(eligible) >= planned
    div_reached = all(v >= n_div_min for v in divergent.values())
    read_point = (n_reached and div_reached) or hard_stop
    row_lost_share = {
        arm: (c["row_lost"] / c["total"]) if c["total"] else None for arm, c in leg_counts.items()
    }
    rep: Dict[str, Any] = {
        "kind": KIND_EXIT_RULES,
        "study_id": study.study_id,
        "title": study.title,
        "doc_path": study.doc_path,
        "start_date": study.start_date.isoformat(),
        **freeze_identity(study),
        "today_et": today.isoformat(),
        "arms": dict(study.arms),
        "control_arm": study.control_arm,
        "planned_entries": planned,
        "min_divergent": n_div_min,
        "hard_stop_weeks": study.hard_stop_weeks,
        "hard_stop": bool(hard_stop),
        "report_only": True,
        "entries": len(entries),
        "legs_per_arm": leg_counts,
        "divergent_pairs_in_cohort": divergent,
        "guard_blocked_per_arm": guard_blocked_counts(entries, cohort, study),
        "row_lost_share": row_lost_share,
        "shadow_agreement": agreement,
        "weeks_elapsed": round(weeks, 2),
        "read_point": bool(read_point),
        "read_point_reason": (
            "planned entries and divergent pairs reached" if (n_reached and div_reached)
            else "hard stop reached" if hard_stop else None
        ),
        "results": None,
        "recommended_arm": None,
    }
    if not read_point:
        return rep  # progress only: no d, no mean, no bound, no verdict
    rep["cohort_entries"] = len(cohort)
    if stop_at is not None:
        rep.update(_hard_stop_disclosure(stop_at, post_stop))
    if not compute_results:
        rep["results_computed"] = False  # the API path: the read point only, nothing measured
        return rep

    rate = agreement.get("rate")
    results: Dict[str, Any] = {}
    adopt: List[Tuple[float, str]] = []
    for arm in study.treatment_arms:
        p = arm_pairs(cohort, study, arm)
        inf = lower_bound_fn(p["d"], p["weeks"], alpha=study.one_sided_alpha,
                             draws=study.bootstrap_draws, seed=study.bootstrap_seed)
        p5_x, p5_a = _pct(p["net_x"], TAIL_PCT), _pct(p["net_a"], TAIL_PCT)
        tail_ok = None if (p5_x is None or p5_a is None) else bool(p5_x >= p5_a - _DEGENERATE_STD)
        sum_hold_x = float(sum(p["hold_x"])) if p["hold_x"] else None
        sum_hold_a = float(sum(p["hold_a"])) if p["hold_a"] else None
        res: Dict[str, Any] = {
            "multiple": float(study.arms[arm]),
            "exit_profile": _exit_profile_dicts(study).get(arm),
            "pairs": inf["n"],
            "dropped": p["dropped"],
            "divergent": p["divergent"],
            "divergent_in_cohort": divergent[arm],
            "min_divergent": n_div_min,
            "marked_to_market": p["marked_to_market"],
            "mean_d": inf["mean"],
            "lower_bound": inf["lower_bound"],
            "lower_bound_level": 1.0 - study.one_sided_alpha,
            "p_value": inf.get("p_value"),
            "clusters": inf["clusters"],
            "inference_note": inf["reason"],
            "p5_arm": p5_x,
            "p5_control": p5_a,
            "tail_no_worse": tail_ok,
            "exploratory": {
                "mean_holding_days_arm": (sum_hold_x / len(p["hold_x"])) if p["hold_x"] else None,
                "mean_holding_days_control": (sum_hold_a / len(p["hold_a"])) if p["hold_a"] else None,
                "net_per_capital_day_arm": (float(sum(p["net_x"])) / sum_hold_x
                                            if sum_hold_x is not None and sum_hold_x >= _DEGENERATE_STD else None),
                "net_per_capital_day_control": (float(sum(p["net_a"])) / sum_hold_a
                                                if sum_hold_a is not None and sum_hold_a >= _DEGENERATE_STD
                                                else None),
                "divergence_rate": (p["divergent"] / inf["n"]) if inf["n"] else None,
            },
            "row_lost_warning": bool((row_lost_share.get(arm) or 0.0) > ROW_LOST_WARN_SHARE
                                     or (row_lost_share.get(study.control_arm) or 0.0) > ROW_LOST_WARN_SHARE),
            "verdict": None,
            "verdict_reason": None,
        }
        if rate is not None and rate < study.min_shadow_agreement:
            res["verdict"] = VERDICT_SHADOW_INVALID
            res["verdict_reason"] = f"A-shadow agreement {rate:.1%} < {study.min_shadow_agreement:.0%}"
        elif len(cohort) < planned or divergent[arm] < n_div_min:
            # Freezes even with the agreement unavailable (reading 8); the same
            # divergence count as the read-point test (row_lost excluded).
            res["verdict"] = VERDICT_UNDERPOWERED
            res["verdict_reason"] = (
                f"hard stop with {len(cohort)} entries / {divergent[arm]} divergent "
                f"(< {planned} / {n_div_min}): not measured"
                + ("" if rate is not None else f" (shadow agreement unavailable: {agreement.get('reason')})"))
        elif rate is None:
            # Pending: never frozen, and hidden by freeze_or_load_read.
            res["verdict_reason"] = f"shadow agreement unavailable: {agreement.get('reason')}"
        elif inf["lower_bound"] is not None and inf["lower_bound"] > 0 and tail_ok:
            res["verdict"] = VERDICT_ADOPT
            res["verdict_reason"] = "lower bound > 0 and 5th-percentile trade no worse than control"
            adopt.append((float(inf["lower_bound"]), arm))
        elif inf["lower_bound"] is None:
            res["verdict"] = VERDICT_KEEP
            res["verdict_reason"] = (f"inference unavailable ({inf['reason']}); "
                                     "cannot adopt, keep the live exits")
        else:
            res["verdict"] = VERDICT_KEEP
            res["verdict_reason"] = "decision rule not met; keep the live exits"
        results[arm] = res
    rep["results"] = results
    rep["exploratory"] = _exit_rules_exploratory(cohort, study)
    if adopt:
        rep["recommended_arm"] = max(adopt)[1]
    # What an ADOPT writes (D2 S5 PR 3, ``rule_study_promotion``): one
    # paper-only key per arm, named from the registered exit profiles (arm B
    # PAPER_PIPELINE_TRAILING_STOP_ENABLED=True, arm C
    # PAPER_PIPELINE_TIME_STOP_SESSIONS=20), as S6's note names its key.
    writes: List[str] = []
    for p_arm, prof in sorted(dict(getattr(study, "exit_profiles", {}) or {}).items()):
        if p_arm == study.control_arm:
            continue
        if getattr(prof, "trailing", False):
            writes.append(f"arm {p_arm} writes {EXIT_RULES_TRAILING_KEY}=True")
        n_sessions = getattr(prof, "time_stop_sessions", None)
        if n_sessions:
            writes.append(f"arm {p_arm} writes {EXIT_RULES_TIME_STOP_KEY}={int(n_sessions)}")
    what = "; ".join(writes) if writes else "the arm's exit-rule key"
    rep["adoption_note"] = (f"an ADOPT writes one key ({what}; paper only: main_pipeline's live paper exits, "
                            "never the advisory path or the Robinhood queue), via rule_study_promotion, with "
                            "an audit row and --rollback")
    return rep


def _build_entry_report(
    study: RuleStudy,
    legs: pd.DataFrame,
    decisions: Optional[pd.DataFrame],
    today: date,
    observed_sessions: Optional[Iterable[Any]] = None,
    observed_error: Optional[str] = None,
    benchmark: Optional[pd.Series] = None,
    *,
    leg_closes: Optional[Mapping[str, Any]] = None,
    compute_results: bool = True,
    weeks_elapsed_fn: Callable[[RuleStudy, date], float] = weeks_elapsed,
    lower_bound_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """The entry-study (shadow) report. The paper-sleeve read is separate
    (:func:`build_sleeve_read`) and never part of it."""
    return _build_entry_core(
        study, legs, decisions, today, observed_sessions, observed_error, benchmark,
        leg_closes=leg_closes, compute_results=compute_results,
        weeks_elapsed_fn=weeks_elapsed_fn, lower_bound_fn=lower_bound_fn)


def build_report(
    study: RuleStudy,
    legs: pd.DataFrame,
    real_closes: Optional[List[Mapping[str, Any]]],
    today: date,
    decisions: Optional[pd.DataFrame] = None,
    *,
    observed_sessions: Optional[Iterable[Any]] = None,
    observed_error: Optional[str] = None,
    benchmark: Optional[pd.Series] = None,
    leg_closes: Optional[Mapping[str, Any]] = None,
    compute_results: bool = True,
    weeks_elapsed_fn: Optional[Callable[[RuleStudy, date], float]] = None,
    lower_bound_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    deferrals: Optional[pd.DataFrame] = None,
    deferrals_error: Optional[str] = None,
    sizing: Optional[pd.DataFrame] = None,
    sizing_error: Optional[str] = None,
) -> Dict[str, Any]:
    """Progress, and at the read point the verdicts. Only entry studies read
    ``decisions`` (the ``entry_decisions`` frame; None = unreadable),
    ``observed_sessions`` (ET session strings the study ran unpaused; None =
    unavailable, ``observed_error`` says why), ``benchmark`` (the
    benchmark's stored daily closes) and ``leg_closes`` (``{symbol: stored
    daily closes}`` of the legs' symbols, a Series or a :class:`StoredCloses`,
    for the calendar-time book; None = unavailable, the read pends).

    With ``compute_results`` False (the API path) the read point is still
    computed but ``results`` and ``recommended_arm`` stay None and no
    bootstrap or benchmark adjustment runs. ``weeks_elapsed_fn`` /
    ``lower_bound_fn`` default to this module's :func:`weeks_elapsed` /
    :func:`sign_flip_lower_bound`; the CLI passes the names from its own
    namespace so a test that patches the script still takes effect.

    Deferral studies (S4) read ``deferrals`` (the study's
    ``rule_shadow_deferrals`` rows; None = unreadable, ``deferrals_error``
    says why: no read), ``real_closes`` (the agreement), ``leg_closes`` (the
    marks; None = unavailable, the read pends) and ``decisions`` (a coverage
    count only): :func:`_build_deferral_report`.

    Sizing studies (S6) read ``sizing`` (the study's ``rule_shadow_sizing``
    rows; None = unreadable, ``sizing_error`` says why: no read),
    ``real_closes`` (the agreement), ``leg_closes`` (the marks; None =
    unavailable, the read pends) and ``decisions`` (a coverage count only):
    :func:`_build_sizing_report`.

    Exit-rules studies (S5) read the legs and ``real_closes`` (the agreement)
    only; open legs are marked at their ``last_price``:
    :func:`_build_exit_rules_report`.

    The paper-sleeve read is not part of this report: see
    :func:`build_sleeve_read` (the CLI builds it after the shadow read)."""
    weeks_elapsed_fn = weeks_elapsed_fn or weeks_elapsed
    lower_bound_fn = lower_bound_fn or sign_flip_lower_bound
    if study.kind == KIND_SIZING:
        return _build_sizing_report(study, legs, sizing, real_closes, today, decisions,
                                    sizing_error=sizing_error, leg_closes=leg_closes,
                                    compute_results=compute_results, weeks_elapsed_fn=weeks_elapsed_fn,
                                    lower_bound_fn=lower_bound_fn)
    if study.kind == KIND_DEFERRAL:
        return _build_deferral_report(study, legs, deferrals, real_closes, today, decisions,
                                      deferrals_error=deferrals_error, leg_closes=leg_closes,
                                      compute_results=compute_results, weeks_elapsed_fn=weeks_elapsed_fn,
                                      lower_bound_fn=lower_bound_fn)
    if study.kind == KIND_EXIT_RULES:
        return _build_exit_rules_report(study, legs, real_closes, today, compute_results=compute_results,
                                        weeks_elapsed_fn=weeks_elapsed_fn, lower_bound_fn=lower_bound_fn)
    if study.kind == KIND_ENTRY:
        return _build_entry_report(study, legs, decisions, today, observed_sessions,
                                   observed_error, benchmark, leg_closes=leg_closes,
                                   compute_results=compute_results,
                                   weeks_elapsed_fn=weeks_elapsed_fn, lower_bound_fn=lower_bound_fn)
    entries = entry_table(legs, study)
    weeks = weeks_elapsed_fn(study, today)
    hard_stop = weeks >= study.hard_stop_weeks
    # At the hard stop the cohort is the entries made by then (operator,
    # 2026-11-29: "read what exists" is what exists AT the hard stop, as S4/S6
    # in batch review 11). An entry after the hard-stop instant never enters
    # it, so a read still pending past the stop (agreement or a verdict
    # unavailable) cannot fill a cohort the stop left short and turn
    # UNDERPOWERED into a measured verdict. Before the hard stop nothing is cut.
    stop_at = _ts(hard_stop_instant(study)) if hard_stop else None
    eligible, post_stop = _cut_at_hard_stop(entries, stop_at)
    cohort = eligible[: study.planned_entries]
    leg_counts = _leg_counts(legs, study)
    divergent = {arm: divergent_count(cohort, study, arm) for arm in study.treatment_arms}
    # The agreement checks the A-shadow against live over every entry, as the
    # S4/S6 reads do: it validates the mechanism, it is not the cohort.
    agreement = shadow_agreement(entries, study, real_closes, today)
    n_reached = len(eligible) >= study.planned_entries
    div_reached = all(v >= study.min_divergent for v in divergent.values())
    read_point = (n_reached and div_reached) or hard_stop
    row_lost_share = {
        arm: (c["row_lost"] / c["total"]) if c["total"] else None for arm, c in leg_counts.items()
    }
    rep: Dict[str, Any] = {
        "study_id": study.study_id,
        "title": study.title,
        "doc_path": study.doc_path,
        "start_date": study.start_date.isoformat(),
        **freeze_identity(study),
        "today_et": today.isoformat(),
        "arms": dict(study.arms),
        "control_arm": study.control_arm,
        "entries": len(entries),
        "planned_entries": study.planned_entries,
        "min_divergent": study.min_divergent,
        "legs_per_arm": leg_counts,
        "divergent_pairs_in_cohort": divergent,
        "guard_blocked_per_arm": guard_blocked_counts(entries, cohort, study),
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
    if stop_at is not None:
        # Past the hard stop only (before it the report is unchanged).
        rep["cohort_entries"] = len(cohort)
        rep.update(_hard_stop_disclosure(stop_at, post_stop))
    if not read_point or not compute_results:
        return rep  # progress only: no d, no mean, no verdict

    rate = agreement.get("rate")
    results: Dict[str, Any] = {}
    adopt: List[Tuple[float, str]] = []
    for arm in study.treatment_arms:
        p = arm_pairs(cohort, study, arm)
        inf = lower_bound_fn(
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


def _iso_utc(dt: Any) -> Optional[str]:
    return None if dt is None else dt.replace(tzinfo=timezone.utc).isoformat()


def _load_closed_trades(strategy_ids: Iterable[str]) -> List[Dict[str, Any]]:
    """The paper account's closed trades of the given strategy ids, newest
    exit first, in ``get_full_closed_trades``' row shape (the columns the
    reads use). ONE filtered query, no row cap; raises on a database error (a
    fresh read-only DB without the table means none)."""
    from sqlalchemy import inspect as sa_inspect

    from data.paper_account_store import PaperAccountStore, PaperClosedTrade
    from db_config import session_scope

    ids = sorted({str(s) for s in strategy_ids})
    if not ids:
        return []
    store = PaperAccountStore(readonly=True)
    stores: List[Tuple[str, Any]] = [("main", store)]
    if any(i != "main_pipeline" for i in ids):
        # Sleeve trades close on BOTH ledgers from the paper-sleeves switch
        # (legacy on main, new on the sleeves ledger; S3 amendment 9). Pooled,
        # each row tagged with its ledger; main_pipeline is on main only.
        from execution.paper_sleeves_ledger import sleeves_reader_store

        sl = sleeves_reader_store(main_engine=store.engine)
        if sl is not None:
            stores.append(("sleeves", sl))
    out: List[Dict[str, Any]] = []
    for ledger, st in stores:
        want = ids if ledger == "main" else [i for i in ids if i != "main_pipeline"]
        try:
            has_table = sa_inspect(st.engine).has_table("paper_closed_trades")
        except Exception:  # noqa: BLE001 -- as get_full_closed_trades' read-only cold start: none yet
            if ledger == "main":
                return []
            raise
        if not has_table or not want:
            continue
        with session_scope(st.Session) as session:
            q = (st.query_closed_trades(session)
                 .filter(PaperClosedTrade.strategy_id.in_(want))
                 .order_by(PaperClosedTrade.exit_ts.desc()))
            for t in q.all():
                out.append({
                    "trade_id": t.trade_id, "strategy_id": t.strategy_id, "symbol": t.symbol,
                    "side": (t.side or "").upper(), "qty": t.qty,
                    "entry_ts": _iso_utc(t.entry_ts), "entry_price": t.entry_price,
                    "exit_ts": _iso_utc(t.exit_ts), "exit_price": t.exit_price,
                    "commission": t.commission, "realized_pnl": t.realized_pnl,
                    "realized_pnl_pct": t.realized_pnl_pct, "close_reason": t.close_reason,
                    "entry_snapshot_id": getattr(t, "entry_snapshot_id", None),
                    "ledger": ledger,
                })
    if len(stores) > 1:
        def _tid_key(v: Any) -> Tuple[int, Any]:
            f = _finite(v)
            return (0, f) if f is not None else (1, str(v))

        # Newest exit first; on a tie main before sleeves, then trade id (F4).
        out.sort(key=lambda r: (0 if r["ledger"] == "main" else 1, _tid_key(r.get("trade_id"))))
        out.sort(key=lambda r: r.get("exit_ts") or "", reverse=True)
    return out


_NOT_GIVEN: Any = object()


def _load_real_closes(rows: Any = _NOT_GIVEN) -> Optional[List[Mapping[str, Any]]]:
    """The real main_pipeline closed trades (the S2 agreement input); None when
    unreadable. ``rows`` (the CLI's one shared closed-trades read, None when it
    failed) is filtered instead of reading again."""
    if rows is _NOT_GIVEN:
        try:
            rows = _load_closed_trades(["main_pipeline"])
        except Exception as exc:  # noqa: BLE001 -- agreement reported as unavailable
            logger.warning("rule study: real main_pipeline closes unreadable: %s", exc)
            return None
    if rows is None:
        return None
    return [r for r in rows if str(r.get("strategy_id") or "") == "main_pipeline"]


def _open_entry_fees(store: Any, ids: List[str]) -> Dict[Tuple[str, str], Optional[float]]:
    """``{(strategy_id, SYMBOL): entry fees still on the open qty}`` from
    ``paper_positions`` (database only). A DB without the column gives {}
    (logged): every open sleeve leg's fees are then unknown, never 0, and the
    book estimates them with the cost model (``fees_estimated``)."""
    from sqlalchemy import inspect as sa_inspect

    from data.paper_account_store import PaperPosition
    from db_config import session_scope

    insp = sa_inspect(store.engine)
    if not ids or not insp.has_table("paper_positions"):
        return {}
    if "entry_fees" not in {c["name"] for c in insp.get_columns("paper_positions")}:
        logger.warning("rule study: paper_positions has no entry_fees column; open sleeve legs' "
                       "entry costs are estimated by the cost model.")
        return {}
    with session_scope(store.Session) as session:
        rows = (session.query(PaperPosition.strategy_id, PaperPosition.symbol, PaperPosition.entry_fees)
                .filter(PaperPosition.qty != 0, PaperPosition.strategy_id.in_(ids)).all())
    return {(str(sid), str(sym).upper()): _finite(fees) for sid, sym, fees in rows if sid and sym}


def _snapshot_market_cap(raw: Any) -> Optional[float]:
    """The decision row's market cap the runner put in an entry snapshot's
    ``key_indicators_json`` (``rule_arm.market_cap``); None when absent."""
    try:
        ind = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    arm = ind.get("rule_arm") if isinstance(ind, dict) else None
    mc = _finite(arm.get("market_cap")) if isinstance(arm, dict) else None
    return mc if mc is not None and mc > 0 else None


def _snapshot_sleeve_cash(raw: Any) -> Optional[float]:
    """The sleeve cash the runner recorded at entry (``key_indicators_json
    ["sleeve_cash"]``); None when absent or not a positive number."""
    try:
        ind = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    c = _finite(ind.get("sleeve_cash")) if isinstance(ind, dict) else None
    return c if c is not None and c > 0 else None


def _sleeve_market_caps(store: Any, ids: List[str], snapshot_ids: Iterable[Any]
                        ) -> Tuple[Dict[str, Optional[float]], Dict[Tuple[str, str], Optional[float]]]:
    """:func:`_sleeve_snapshot_fields` without the sleeve cash."""
    by_snap, by_key, _c1, _c2 = _sleeve_snapshot_fields(store, ids, snapshot_ids)
    return by_snap, by_key


def _sleeve_snapshot_fields(store: Any, ids: List[str], snapshot_ids: Iterable[Any]
                            ) -> Tuple[Dict[str, Optional[float]], Dict[Tuple[str, str], Optional[float]],
                                       Dict[str, Optional[float]], Dict[Tuple[str, str], Optional[float]]]:
    """``({snapshot_id: market cap}, {(strategy_id, SYMBOL): market cap})``
    from the entry snapshots of the given closed trades and of the open
    sleeve positions (database only). A DB without the snapshot table gives
    nothing (every market cap None: the cost model's unknown-cap tier)."""
    from sqlalchemy import inspect as sa_inspect

    from data.paper_account_store import PaperEntrySnapshot, PaperPosition
    from db_config import session_scope

    insp = sa_inspect(store.engine)
    if not insp.has_table("paper_entry_snapshots"):
        return {}, {}, {}, {}
    snaps = sorted({str(x) for x in snapshot_ids if x})
    by_snap: Dict[str, Optional[float]] = {}
    by_key: Dict[Tuple[str, str], Optional[float]] = {}
    cash_snap: Dict[str, Optional[float]] = {}
    cash_key: Dict[Tuple[str, str], Optional[float]] = {}
    with session_scope(store.Session) as session:
        for i in range(0, len(snaps), 500):
            for sid_, raw in (session.query(PaperEntrySnapshot.snapshot_id, PaperEntrySnapshot.key_indicators_json)
                              .filter(PaperEntrySnapshot.snapshot_id.in_(snaps[i:i + 500])).all()):
                by_snap[str(sid_)] = _snapshot_market_cap(raw)
                cash_snap[str(sid_)] = _snapshot_sleeve_cash(raw)
        if ids and insp.has_table("paper_positions"):
            rows = (session.query(PaperPosition.strategy_id, PaperPosition.symbol,
                                  PaperEntrySnapshot.key_indicators_json)
                    .outerjoin(PaperEntrySnapshot, PaperEntrySnapshot.snapshot_id == PaperPosition.entry_snapshot_id)
                    .filter(PaperPosition.qty != 0, PaperPosition.strategy_id.in_(ids)).all())
            for sid_, sym, raw in rows:
                if sid_ and sym:
                    by_key[(str(sid_), str(sym).upper())] = _snapshot_market_cap(raw)
                    cash_key[(str(sid_), str(sym).upper())] = _snapshot_sleeve_cash(raw)
    return by_snap, by_key, cash_snap, cash_key


def sleeve_strategy_ids(study: RuleStudy) -> List[str]:
    from execution.rule_arm_ids import rule_arm_id

    return [rule_arm_id(study.study_id, a) for a in sleeve_run_arms(study)]


def _load_sleeve_legs(
    study: RuleStudy, closed_rows: Optional[List[Mapping[str, Any]]], closed_error: Optional[str] = None,
) -> Tuple[Optional[Dict[str, List[Dict[str, Any]]]], Optional[str]]:
    """``({arm: [leg]}, None)`` or ``(None, reason)``: each run sleeve's trades
    as legs (:func:`sleeve_legs_from_rows`) from the shared closed-trades read
    and the open positions straight from ``paper_positions``
    (``open_positions_by_strategy``, ``open_position_entry_ts_by_strategy`` and
    the entry fees: database only, no quote fetch, no marking)."""
    if closed_rows is None:
        return None, closed_error or "sleeve closed trades unreadable"
    try:
        from data.paper_account_store import PaperAccountStore

        from execution.paper_sleeves_ledger import sleeves_reader_store

        ids = sleeve_strategy_ids(study)
        id_set = set(ids)
        store = PaperAccountStore(readonly=True)
        # Both ledgers from the paper-sleeves switch (legacy legs on main, new
        # ones on the sleeves ledger); each closed row's entry snapshot is
        # read from the ledger that row came from.
        stores = [("main", store)]
        sl = sleeves_reader_store(main_engine=store.engine)
        if sl is not None:
            stores.append(("sleeves", sl))
        mine = [r for r in closed_rows if str(r.get("strategy_id") or "") in id_set]
        opens: Dict[str, List[Any]] = {}
        # Keyed by (ledger, strategy_id, SYMBOL), each open position tagged with
        # its ledger (batch review 15, br016): an arm holding one name on both
        # ledgers keeps each leg's own entry time, fees, cap and cash.
        entry_ts: Dict[Tuple[str, str, str], Any] = {}
        fees: Dict[Tuple[str, str, str], Optional[float]] = {}
        caps: Dict[Tuple[str, str, str], Optional[float]] = {}
        cash_key: Dict[Tuple[str, str, str], Optional[float]] = {}
        snap_by_ledger: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {}
        for ledger, st in stores:
            for sid_, lst in (st.open_positions_by_strategy(ids) or {}).items():
                opens.setdefault(sid_, []).extend(dict(p, ledger=ledger) for p in lst or [])
            for (k_sid, k_sym), v in (st.open_position_entry_ts_by_strategy(ids) or {}).items():
                entry_ts[(ledger, str(k_sid), str(k_sym).upper())] = v
            for (k_sid, k_sym), v in _open_entry_fees(st, ids).items():
                fees[(ledger, k_sid, k_sym)] = v
            led_rows = [r for r in mine if str(r.get("ledger") or "main") == ledger]
            by_snap, caps_l, cash_snap, cash_key_l = _sleeve_snapshot_fields(
                st, ids, (r.get("entry_snapshot_id") for r in led_rows))
            for (k_sid, k_sym), v in caps_l.items():
                caps[(ledger, k_sid, k_sym)] = v
            for (k_sid, k_sym), v in cash_key_l.items():
                cash_key[(ledger, k_sid, k_sym)] = v
            snap_by_ledger[ledger] = (by_snap, cash_snap)
        rows = []
        for r in mine:
            by_snap, cash_snap = snap_by_ledger.get(str(r.get("ledger") or "main"), ({}, {}))
            snap = str(r.get("entry_snapshot_id") or "")
            rows.append(dict(r, market_cap=by_snap.get(snap), sleeve_cash=cash_snap.get(snap)))
        return sleeve_legs_from_rows(study, rows, opens, entry_ts, fees, caps, cash_key), None
    except Exception as exc:  # noqa: BLE001 -- the sleeve read pends; never the shadow read
        logger.warning("rule study: sleeve positions unreadable: %s", exc)
        return None, f"sleeve positions unreadable: {type(exc).__name__}: {exc}"


def _load_capacity_skips(path: Optional[Path] = None) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    """``(records, None)`` or ``(None, reason)`` from the runner's capacity-skip
    log. A missing file, an unreadable file or any malformed line (a line
    must be a JSON object with a ``strategy_id``, a ``session_date`` and a
    non-negative integer ``count``) is capacity UNKNOWN, never "no skips"."""
    path = path or capacity_skips_path()
    try:
        if not path.exists():
            return None, f"capacity skip log {path} missing"
        text = path.read_text()
    except Exception as exc:  # noqa: BLE001
        return None, f"capacity skip log unreadable: {type(exc).__name__}: {exc}"
    out: List[Dict[str, Any]] = []
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            return None, f"capacity skip log line {i} is not JSON"
        count = rec.get("count") if isinstance(rec, dict) else None
        if (not isinstance(rec, dict) or not rec.get("strategy_id") or not rec.get("session_date")
                or isinstance(count, bool) or not isinstance(count, int) or count < 0):
            return None, f"capacity skip log line {i} malformed"
        out.append(rec)
    return out, None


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
        if "no such table" in msg or ("unable to open database file" in msg and _entry_decision_db_absent()):
            # The decision log was never created: truthfully empty, not a failed
            # read. Only a confirmed-absent DB file or a missing table counts:
            # "unable to open database file" alone is also raised for transient
            # faults (permissions, too many open files, a missing directory), and
            # an empty frame then could freeze an all-NOT_MEASURED read at the
            # hard stop.
            from data.entry_decision_store import FRAME_COLUMNS

            return pd.DataFrame(columns=FRAME_COLUMNS), None
        return None, f"live entry decisions unreadable: {type(exc).__name__}: {exc}"


def _entry_decision_db_absent() -> bool:
    """True only when the entry-decision log's DB is a SQLite file that does
    not exist (resolved the way ``EntryDecisionStore`` resolves it). Any other
    case, including an unresolvable URL or a non-file backend, is False."""
    try:
        from sqlalchemy.engine import make_url

        from data import entry_decision_store as eds

        url = make_url(eds.resolve_database_url())
        if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
            return False
        return not Path(url.database).expanduser().exists()
    except Exception:  # noqa: BLE001 -- unknown: not confirmed absent
        return False


def _load_observed_sessions(store: Any, study: RuleStudy) -> Tuple[Optional[set], Optional[str], bool]:
    """``(observed ET session strings, reason, raised)`` from
    ``RuleShadowStore.observed_sessions(study_id)``: the sessions on which the
    entry study actually ran unpaused. None with a reason when the store or
    the method is missing (``raised`` False: the read pends) or the call
    raises (``raised`` True: the report is DATA UNAVAILABLE, exit 2)."""
    fn = getattr(store, "observed_sessions", None) if store is not None else None
    if not callable(fn):
        return None, "RuleShadowStore.observed_sessions is not available", False
    from execution.rule_studies import study_rebased_at, study_starts_at

    rebased = study_rebased_at(study) is not None
    try:
        # strict=True: a DB error must raise (DATA UNAVAILABLE), never come
        # back as an empty set that reads as "no sessions observed". A
        # re-based study counts only runs at or after its cutoff: a session
        # observed only by the old arms' cycles is not observed.
        got = (fn(study.study_id, strict=True, since=study_starts_at(study)) if rebased
               else fn(study.study_id, strict=True))
    except Exception as exc:  # noqa: BLE001 -- reported; never frozen
        return None, f"observed sessions unreadable: {type(exc).__name__}: {exc}", True
    if got is None:
        return None, "observed sessions unavailable", False
    return {str(x)[:10] for x in got}, None, False


def _bars_lookback(since: date, today: date) -> int:
    """Calendar days of stored bars to read: the study window plus the beta window."""
    return max(30, (today - since).days + _BARS_PRE_START_DAYS)


def _load_leg_closes(symbols: Iterable[str], since: date, today: date) -> Optional[Dict[str, Optional[pd.Series]]]:
    """``{symbol: stored daily closes}`` of the legs' symbols from
    ``HistoricalStore(readonly=True).read_stored_bars`` (stored bars only: no
    fetch, no network). One symbol's failure leaves it None (its closes are then
    missing, counted, never fabricated); None overall when the store cannot be
    opened (the entry read then pends)."""
    try:
        from data.historical_store import HistoricalStore
        from execution.entry_decision_read import close_series

        store = HistoricalStore(readonly=True)
    except Exception as exc:  # noqa: BLE001 -- leg closes unavailable: the read pends
        logger.warning("rule study: stored bars unreadable: %s", exc)
        return None
    lookback = _bars_lookback(since, today)
    out: Dict[str, Optional[pd.Series]] = {}
    for sym in sorted({str(x).upper() for x in symbols}):
        try:
            out[sym] = close_series(store.read_stored_bars(sym, lookback))
        except Exception as exc:  # noqa: BLE001 -- one symbol never aborts the read
            logger.warning("rule study: stored closes for %s unreadable: %s", sym, exc)
            out[sym] = None
    return out


def _load_benchmark_closes(symbol: Optional[str], since: date, today: date) -> Optional[pd.Series]:
    """The benchmark's STORED daily closes (``HistoricalStore.read_stored_bars``,
    the same read and ``close_series`` helper as
    ``scripts/fill_entry_decision_outcomes.py``, via its bootstrap-free copy in
    ``execution/entry_decision_read.py``; no fetch, no network). None
    when nothing is stored or the read fails: the entry read then pends."""
    if not symbol:
        return None
    try:
        from data.historical_store import HistoricalStore
        # The API-importable copy (no bootstrap), identical to the fill script's.
        from execution.entry_decision_read import close_series

        closes = close_series(HistoricalStore(readonly=True).read_stored_bars(symbol, _bars_lookback(since, today)))
        return closes if closes is not None and len(closes) else None
    except Exception:  # noqa: BLE001 -- benchmark unavailable: the read pends
        return None


def frozen_read_path(study: RuleStudy) -> Path:
    """Where a study's one read is kept once the read point is reached."""
    from settings import settings

    return Path(settings.OUTPUT_DIR) / "rule_studies" / f"{study.study_id}_read.json"


def read_pending_reason(rep: Mapping[str, Any]) -> Optional[str]:
    """Why a read-point report must not be frozen yet: the shadow agreement or
    an arm's verdict is unavailable (a transient gap, not a finding).

    Entry studies also pend while the observed sessions or the benchmark
    closes are unavailable. One exception keeps an entry study from pending
    forever: at the hard stop, an agreement that is unavailable only because
    too few live entries exist is a finding (every arm NOT_MEASURED), and that
    read may freeze."""
    ag = rep.get("shadow_agreement") or {}
    if rep.get("kind") == KIND_SIZING:
        return _sizing_pending_reason(rep, ag)
    if rep.get("kind") == KIND_DEFERRAL:
        return _deferral_pending_reason(rep, ag)
    if rep.get("kind") == KIND_EXIT_RULES:
        return _exit_rules_pending_reason(rep, ag)
    if rep.get("kind") == KIND_ENTRY:
        if rep.get("sessions_unavailable"):
            return f"observed sessions unavailable: {rep['sessions_unavailable']}"
        if rep.get("benchmark_unavailable"):
            return f"benchmark unavailable: {rep['benchmark_unavailable']}"
        if rep.get("results") is None and rep.get("results_computed", True):
            return "no results computed"
        final_at_stop = bool(rep.get("hard_stop") and ag.get("insufficient_entries"))
        if ag.get("rate") is None and not final_at_stop:
            return f"shadow agreement unavailable: {ag.get('reason')}"
    elif ag.get("rate") is None:
        return f"shadow agreement unavailable: {ag.get('reason')}"
    for arm, r in sorted((rep.get("results") or {}).items()):
        if r.get("verdict") is None:
            return f"arm {arm} verdict unavailable: {r.get('verdict_reason')}"
    return None


def _deferral_pending_reason(rep: Mapping[str, Any], ag: Mapping[str, Any]) -> Optional[str]:
    """:func:`read_pending_reason` for a deferral study (S4): its deferral
    rows or the marks are unavailable, a mark close is not stored yet, no
    results were computed, or the verdict is unavailable (the agreement is
    unavailable with at least ``min_usable_pairs`` usable pairs; with fewer
    the verdict is UNDERPOWERED and the read freezes, operator answer 3). On
    the API path (results not computed) only the agreement is known."""
    for key, label in (("deferrals_unavailable", "deferral rows unavailable"),
                       ("marks_unavailable", "marks unavailable"),
                       ("marks_pending", "marks pending")):
        if rep.get(key):
            return f"{label}: {rep[key]}"
    if rep.get("results") is None:
        if rep.get("results_computed", True):
            return "no results computed"
        if ag.get("rate") is None:
            return (f"shadow agreement unavailable: {ag.get('reason')} (fewer than "
                    f"{rep.get('min_usable_pairs')} usable pairs would still freeze as UNDERPOWERED)")
        return None
    for arm, r in sorted((rep.get("results") or {}).items()):
        if r.get("verdict") is None:
            return f"arm {arm} verdict unavailable: {r.get('verdict_reason')}"
    return None


def _sizing_pending_reason(rep: Mapping[str, Any], ag: Mapping[str, Any]) -> Optional[str]:
    """:func:`read_pending_reason` for a sizing study (S6): its sizing rows or
    the marks are unavailable, a mark close is not stored yet, no results were
    computed, or the verdict is unavailable (the agreement is unavailable on a
    powered cohort; an UNDERPOWERED cohort freezes even then, operator answer
    3). On the API path (results not computed) only the agreement is known:
    it is pending while that is unavailable, unless the weights alone already
    make the read UNDERPOWERED."""
    for key, label in (("sizing_unavailable", "sizing rows unavailable"),
                       ("marks_unavailable", "marks unavailable"),
                       ("marks_pending", "marks pending")):
        if rep.get(key):
            return f"{label}: {rep[key]}"
    if rep.get("results") is None:
        if rep.get("results_computed", True):
            return "no results computed"
        if ag.get("rate") is None:
            div = (rep.get("divergent_pairs_in_cohort") or {})
            n_div = min(div.values()) if div else None
            weak = (rep.get("cohort_entries") is not None and rep.get("planned_entries") is not None
                    and (rep["cohort_entries"] < rep["planned_entries"]
                         or (n_div is not None and n_div < (rep.get("min_divergent") or 0))))
            if not weak:
                return f"shadow agreement unavailable: {ag.get('reason')}"
        return None
    for arm, r in sorted((rep.get("results") or {}).items()):
        if r.get("verdict") is None:
            return f"arm {arm} verdict unavailable: {r.get('verdict_reason')}"
    return None


def _exit_rules_pending_reason(rep: Mapping[str, Any], ag: Mapping[str, Any]) -> Optional[str]:
    """:func:`read_pending_reason` for an exit-rules study (S5): no results
    were computed, or an arm's verdict is unavailable (the agreement is
    unavailable for an arm that is not UNDERPOWERED; an UNDERPOWERED arm
    freezes even then, reading 8). On the API path (results not computed)
    only the agreement and the counts are known: pending while the agreement
    is unavailable, unless every treatment arm is already UNDERPOWERED from
    the counts (the cohort short of ``planned_entries``, or each arm short of
    ``min_divergent``)."""
    if rep.get("results") is None:
        if rep.get("results_computed", True):
            return "no results computed"
        rate = ag.get("rate")
        if rate is None:
            div = rep.get("divergent_pairs_in_cohort") or {}
            short = rep.get("cohort_entries") is not None and rep.get("planned_entries") is not None and (
                rep["cohort_entries"] < rep["planned_entries"]
                or (bool(div) and all(v < (rep.get("min_divergent") or 0) for v in div.values())))
            if not short:
                return f"shadow agreement unavailable: {ag.get('reason')}"
        return None
    for arm, r in sorted((rep.get("results") or {}).items()):
        if r.get("verdict") is None:
            return f"arm {arm} verdict unavailable: {r.get('verdict_reason')}"
    return None


def freeze_identity(study: RuleStudy) -> Dict[str, Any]:
    """The registry facts a frozen read is only valid for, embedded in every
    report: ``rebased_at`` (ISO-8601 UTC string, or None for a study with no
    re-base) and ``entry_profiles`` (``{arm_id: EntryArmProfile as a plain
    dict}``; ``{}`` for a study without them). :func:`freeze_or_load_read`
    treats a stored file whose ``start_date``, ``arms``, ``rebased_at`` or
    ``entry_profiles`` differ from these as stale. A deferral study (S4) also
    embeds ``kind``, ``min_usable_pairs`` and ``min_effect``
    (:data:`DEFERRAL_IDENTITY_KEYS`), a sizing study (S6) ``kind``,
    ``reference_equity`` and ``max_weight_ratio``
    (:data:`SIZING_IDENTITY_KEYS`); a stored read of either kind is stale
    when any of its keys differs or is missing."""
    import dataclasses

    from execution.rule_studies import study_rebased_at

    cut = study_rebased_at(study)
    out: Dict[str, Any] = {
        "rebased_at": cut.isoformat() if cut is not None else None,
        "entry_profiles": {str(a): dataclasses.asdict(p) for a, p in study.entry_profiles.items()},
    }
    if _is_deferral(study):
        # The deferral-only identity keys (as in ``definition_identity``), for
        # that kind alone so no S2/S3 report or frozen read changes.
        out.update(kind=KIND_DEFERRAL, min_usable_pairs=study.min_usable_pairs, min_effect=study.min_effect)
    if _is_sizing(study):
        # Likewise the sizing-only identity keys (S6, SIZING_IDENTITY_KEYS).
        out.update(kind=KIND_SIZING, reference_equity=study.reference_equity,
                   max_weight_ratio=study.max_weight_ratio)
    if _is_exit_rules(study):
        # And the exit-rules-only ones (S5, EXIT_RULES_IDENTITY_KEYS): the
        # arms' rules, the operator's "multiple at activation" decision and
        # k_act itself (the frozen read's ``arms`` are the resolved k_act too).
        out.update(kind=KIND_EXIT_RULES, exit_profiles=_exit_profile_dicts(study),
                   multiple_at_activation=bool(study.multiple_at_activation),
                   activation_multiple=activation_multiple(study))
    return out


def _frozen_is_stale(study: RuleStudy, frozen: Mapping[str, Any]) -> Optional[str]:
    """Why a stored frozen read no longer matches the registry (a re-base, a
    changed arm or profile), else None. A legacy file without ``rebased_at``
    counts as ``rebased_at=None``; one without ``entry_profiles`` is not
    judged on them (it predates the key)."""
    ident = freeze_identity(study)
    if frozen.get("start_date") != study.start_date.isoformat():
        return "start_date"
    try:
        if json.loads(json.dumps(frozen.get("arms"))) != json.loads(json.dumps(dict(study.arms))):
            return "arms"
    except (TypeError, ValueError):
        return "arms"
    if frozen.get("rebased_at") != ident["rebased_at"]:
        return "rebased_at"
    if "entry_profiles" in frozen and frozen.get("entry_profiles") != ident["entry_profiles"]:
        return "entry_profiles"
    if _is_deferral(study) or _is_sizing(study) or _is_exit_rules(study):
        keys = (DEFERRAL_IDENTITY_KEYS if _is_deferral(study)
                else SIZING_IDENTITY_KEYS if _is_sizing(study) else EXIT_RULES_IDENTITY_KEYS)
        for key in keys:
            # Missing counts as changed: every deferral / sizing / exit-rules read embeds them (fail closed).
            if key not in frozen or json.loads(json.dumps(frozen.get(key))) != json.loads(json.dumps(ident[key])):
                return key
    return None


def _sleeve_frozen_is_stale(study: RuleStudy, frozen: Mapping[str, Any]) -> Optional[str]:
    """:func:`_frozen_is_stale` for a frozen sleeve read (whose ``arms`` holds
    per-arm results, not the registry's arms): ``start_date`` (when stored),
    ``rebased_at`` (a file without it counts as None) and ``entry_profiles``
    (when stored)."""
    ident = freeze_identity(study)
    if "start_date" in frozen and frozen.get("start_date") != study.start_date.isoformat():
        return "start_date"
    if frozen.get("rebased_at") != ident["rebased_at"]:
        return "rebased_at"
    if "entry_profiles" in frozen and frozen.get("entry_profiles") != ident["entry_profiles"]:
        return "entry_profiles"
    return None


def _null_top_exploratory(out: Dict[str, Any]) -> None:
    """An exit-rules read (S5) carries its exploratory block beside
    ``results`` (per arm close reasons, time stops, marks): hidden with the
    results whenever they are. A no-op for every other kind (no such key)."""
    if "exploratory" in out:
        out["exploratory"] = None


def freeze_or_load_read(
    study: RuleStudy, rep: Dict[str, Any], path: Optional[Path] = None,
    *, data_unavailable: Optional[str] = None,
) -> Dict[str, Any]:
    """The pre-registered single read. The first report at the read point is
    written to ``path`` (atomically); every later run prints that frozen read
    instead of recomputing, so the verdict cannot drift as legs keep moving.
    The write is once-only (:func:`_publish_once`): a concurrent run that
    loses the race loads the winner's file. Before the read point nothing is written. A frozen file that cannot be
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
            _null_top_exploratory(out)
            out["frozen_read_error"] = f"{path}: {exc}"
            return out
        stale = _frozen_is_stale(study, frozen) if isinstance(frozen, dict) else "unreadable"
        if stale is None:
            frozen.pop("sleeves", None)  # the shadow read never carries the sleeve read
            frozen["frozen_read_path"] = str(path)
            return frozen
        # The registry moved on (a re-base, changed arms): that read answers
        # an older study. Keep it for audit, then rebuild from the new one.
        try:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            os.replace(path, path.with_name(f"{path.stem}.stale-{stamp}{path.suffix}"))
        except FileNotFoundError:
            pass  # a concurrent run already retired it
        except Exception as exc:  # noqa: BLE001
            out = dict(rep)
            out["results"], out["recommended_arm"] = None, None
            _null_top_exploratory(out)
            out["frozen_read_error"] = f"{path}: stale frozen read ({stale} changed) could not be retired: {exc}"
            return out
    if data_unavailable:
        out = dict(rep)
        out["results"], out["recommended_arm"] = None, None
        _null_top_exploratory(out)
        out["data_unavailable"] = data_unavailable
        if out.get("read_point"):
            out["read_pending"] = data_unavailable
        return out
    if not rep.get("read_point"):
        return rep
    pending = read_pending_reason(rep)
    # Entry (S3), deferral (S4), sizing (S6) and exit-rules (S5) reads show no
    # D, p or verdict until frozen (S5 reading 10: a pending read hides its results).
    entry = rep.get("kind") in (KIND_ENTRY, KIND_DEFERRAL, KIND_SIZING, KIND_EXIT_RULES)
    if pending is not None:
        out = dict(rep, read_pending=pending)
        if entry:  # an entry read shows no D, p or verdict until it is frozen
            out["results"], out["recommended_arm"], out["recommendation_note"] = None, None, None
            _null_top_exploratory(out)
        return out
    try:
        text = json.dumps({k: v for k, v in rep.items() if k != "sleeves"}, default=str, indent=2)
        if not _publish_once(path, text):
            # Another run froze it first (write-once): print that read instead.
            return freeze_or_load_read(study, rep, path, data_unavailable=data_unavailable)
        rep = dict(rep, frozen_read_path=str(path))
    except Exception as exc:  # noqa: BLE001 -- still print the read; say it was not frozen
        rep = dict(rep, frozen_read_error=f"could not write {path}: {exc}")
        if entry:  # not frozen: the next run recomputes, so nothing is shown now
            rep["results"], rep["recommended_arm"], rep["recommendation_note"] = None, None, None
            _null_top_exploratory(rep)
    return rep
