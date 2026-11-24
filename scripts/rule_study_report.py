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

Usage: python scripts/rule_study_report.py [--study s2_atr_stop] [--json]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, datetime, timezone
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
from execution.rule_studies import RULE_STUDIES, RuleStudy, active_studies, get_study  # noqa: E402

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
    """Mean of d and its one-sided ``1 - alpha`` lower bound from a wild
    cluster (Rademacher sign-flip) bootstrap of the mean deviation."""
    n = len(d)
    if n == 0:
        return {"n": 0, "mean": None, "lower_bound": None, "clusters": 0,
                "reason": "no usable pairs"}
    arr = np.asarray(d, dtype=float)
    mean = float(arr.mean())
    resid = pd.Series(arr - mean).groupby(pd.Series(clusters)).sum().to_numpy(dtype=float)
    g = int(len(resid))
    if g < 2 or float(np.std(resid)) < _DEGENERATE_STD:
        # One cluster cannot be sign-flipped meaningfully; all-equal d has no spread.
        if g < 2:
            return {"n": n, "mean": mean, "lower_bound": None, "clusters": g,
                    "reason": "fewer than 2 entry-week clusters"}
        # No spread across weeks means no measurable uncertainty, not zero
        # uncertainty: report no bound (inference unavailable), never the mean.
        return {"n": n, "mean": mean, "lower_bound": None, "clusters": g,
                "reason": "degenerate spread across week clusters: lower bound unavailable"}
    rng = np.random.default_rng(int(seed))
    signs = rng.choice(np.array([-1.0, 1.0]), size=(int(draws), g))
    # Elementwise multiply-sum, not ``@``: Accelerate BLAS on macOS raises spurious
    # FP warnings in small matmuls; the result is the same.
    dev = (signs * resid[None, :]).sum(axis=1) / n
    q = float(np.quantile(dev, 1.0 - float(alpha)))
    return {"n": n, "mean": mean, "lower_bound": mean - q, "clusters": g, "reason": None}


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


def build_report(
    study: RuleStudy,
    legs: pd.DataFrame,
    real_closes: Optional[List[Mapping[str, Any]]],
    today: date,
) -> Dict[str, Any]:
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


def format_report(rep: Dict[str, Any]) -> str:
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
    unavailable = legs_error or (None if real is not None else "real main_pipeline closes unreadable")
    today = _today_et()
    reports = [
        freeze_or_load_read(s, build_report(s, legs, real, today), data_unavailable=unavailable)
        for s in studies if s is not None
    ]
    if args.json:
        print(json.dumps(reports, default=str, indent=2))
    else:
        print("\n\n".join(format_report(r) for r in reports) if reports else "No rule studies registered.")
    # Non-zero when a report could not load its data (never a silent empty read).
    return 2 if any(r.get("data_unavailable") for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
