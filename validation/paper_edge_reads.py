"""The rules of the paper lab's 12-month edge read, study A1's read and study O1's read (pure: no file, database or clock).

``docs/experiments/lab_README.md`` ("Two reads per group" and the edge-read note of 2026-12-27),
``a1_agent_picks.md`` and ``o1_options_shadow.md``. ``scripts/paper_study_reads.py`` collects the inputs, and calls
these only once a read is due.
"""
from __future__ import annotations

import math
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

from validation.lab_stats import moving_block_bootstrap_mean

# Edge read (lab_README)
EDGE_MIN_OBS = 200
DROP_P_WORSE = 0.10
BACKTEST_P = 0.05
ADOPT, DROP, INCONCLUSIVE = "adopt", "drop", "inconclusive"

# A1
A1_LOOKS = (252, 504)
A1_P = 0.0075
A1_MIN_DECIDED = 0.80
A1_MAX_A_MISSING = 0.20
A1_MIN_TWIN_EXPOSURE = 0.30
_DEGENERATE = 1e-12


def _positive(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0


def paired_returns(a: Mapping[str, Any], b: Mapping[str, Any], sessions: Sequence[str]) -> Tuple[pd.Series, Dict[str, int]]:
    """``r_a - r_b`` between consecutive sessions where both NAVs exist (ascending ``sessions``). A span over missing days is
    one observation. Also ``{"gaps": spans longer than one session, "missing": sessions without both NAVs}``."""
    usable = [(i, d) for i, d in enumerate(sessions) if _positive(a.get(d)) and _positive(b.get(d))]
    values, index, gaps = [], [], 0
    for (i, p), (j, d) in zip(usable, usable[1:]):
        values.append((a[d] / a[p] - 1.0) - (b[d] / b[p] - 1.0))
        index.append(d)
        gaps += 1 if j - i > 1 else 0
    return pd.Series(values, index=index, dtype=float), {"gaps": gaps, "missing": len(sessions) - len(usable)}


def edge_window_end(observation_dates: Sequence[str], anchor: str) -> Optional[str]:
    """The first observation on or after ``anchor`` (the due date's last session), or the ``EDGE_MIN_OBS``-th observation when
    that is later; None while no observation reaches the due date. Never the day the read runs."""
    reached = next((d for d in observation_dates if d >= anchor), None)
    if reached is None or len(observation_dates) < EDGE_MIN_OBS:
        return reached
    return max(reached, observation_dates[EDGE_MIN_OBS - 1])


def paused_sessions(rows: Sequence[Mapping[str, Any]], sleeve_id: str, sessions: Sequence[str]) -> int:
    """Sessions after a stop's session through its un-pause day. ``rows``: ``{sleeve_id, session_date, unpaused}`` (ET dates,
    ``unpaused`` None while still paused)."""
    mine = [r for r in rows if r.get("sleeve_id") == sleeve_id]
    return sum(1 for d in sessions
               if any(r["session_date"] < d and (r["unpaused"] is None or d <= r["unpaused"]) for r in mine))


def has_yahoo_leg(trade: Mapping[str, Any], yahoo: Sequence[Mapping[str, Any]], slack: Any) -> bool:
    """Any Yahoo-priced fill of the trade's symbol while its position was open (``ts``, ``entry_ts``, ``exit_ts``: datetimes).
    An unknown entry time counts every earlier one."""
    start, end = trade.get("entry_ts"), trade.get("exit_ts")
    return any(y["symbol"] == trade["symbol"] and (start is None or y["ts"] >= start - slack)
               and (end is None or y["ts"] <= end + slack) for y in yahoo)


def closed_trade_summary(trades: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    pct = [t["realized_pnl_pct"] for t in trades if t.get("realized_pnl_pct") is not None]
    pnl = [t.get("realized_pnl") for t in trades]
    return {"n": len(trades), "mean_realized_pnl_pct": statistics.fmean(pct) if pct else None,
            "realized_pnl": float(sum(pnl)) if trades and all(v is not None for v in pnl) else None}


def daily_returns(nav: Mapping[str, float], sessions: Sequence[str]) -> Dict[str, float]:
    return {d: nav[d] / nav[p] - 1.0 for p, d in zip(sessions, sessions[1:]) if _positive(nav.get(p)) and _positive(nav.get(d))}


def correlation(a: Mapping[str, float], b: Mapping[str, float], *, min_obs: int = 20) -> Optional[float]:
    days = sorted(set(a) & set(b))
    if len(days) < min_obs:
        return None
    x, y = pd.Series([a[d] for d in days]), pd.Series([b[d] for d in days])
    if x.std() < _DEGENERATE or y.std() < _DEGENERATE:
        return None
    return float(x.corr(y))


def pooled_max_drawdown(navs: Mapping[str, Mapping[str, float]], sessions: Sequence[str]) -> Optional[float]:
    """Max drawdown (negative or 0) of the sleeves pooled. Each day's return pools the sleeves marked on it and the day before,
    so a sleeve that starts later adds no jump."""
    level, peak, worst, seen = 1.0, 1.0, 0.0, False
    for p, d in zip(sessions, sessions[1:]):
        both = [n for n in navs.values() if _positive(n.get(p)) and _positive(n.get(d))]
        if not both:
            continue
        seen = True
        level *= sum(n[d] for n in both) / sum(n[p] for n in both)
        peak = max(peak, level)
        worst = min(worst, level / peak - 1.0)
    return worst if seen else None


def backtest_condition(report: Mapping[str, Any]) -> Dict[str, Any]:
    """"Beat its control on d_t, one-sided p < 0.05" from the frozen backtest's primary read (its alpha where that is the
    primary metric, as ``lab_guards.read_p_value``)."""
    pr = report.get("primary_read") or {}
    d = (pr.get("alpha") if pr.get("metric") == "alpha_vs_control" else pr.get("d_t")) or {}
    p, mean = d.get("p_better"), d.get("mean_daily", d.get("alpha_daily", d.get("mean_annualized", d.get("alpha_annualized"))))
    if not (isinstance(p, (int, float)) and math.isfinite(p) and isinstance(mean, (int, float)) and math.isfinite(mean)):
        return {"passes": False, "p_better": None, "mean": None, "reason": d.get("reason") or "the read has no one-sided p and mean"}
    ok = mean > 0 and p < BACKTEST_P
    return {"passes": bool(ok), "p_better": p, "mean": mean, "reason": None if ok else "not better than its control at p < 0.05"}


def edge_statistic(d: pd.Series) -> Dict[str, Any]:
    """The registered bootstrap on the paper d_t."""
    return moving_block_bootstrap_mean(d)


def edge_decision(*, fidelity: str, paper: Optional[Mapping[str, Any]], gate: bool, backtest: bool, holm: bool,
                  lottery: bool) -> Tuple[str, List[str]]:
    """``(outcome, reasons)``. ``fidelity`` is "passed" or "failed_twice"; ``paper`` is the bootstrap of the paper d_t, or None
    when it could not be measured (only a twice-failed group is decided without it)."""
    if fidelity == "failed_twice":
        return DROP, ["its fidelity read failed twice"]
    p_worse = (paper or {}).get("p_worse")
    mean = (paper or {}).get("mean_daily")
    if p_worse is None or mean is None:
        raise ValueError("the paper d_t was not measured")
    if mean < 0 and p_worse <= DROP_P_WORSE:
        return DROP, ["its paper d_t is significantly negative"]
    reasons = [text for ok, text in ((gate, "the arm did not pass the backtest gate"),
                                     (backtest, "the backtest did not beat its control at p < 0.05"),
                                     (holm, "Holm did not pass"), (lottery, "it did not beat the lottery")) if not ok]
    return (INCONCLUSIVE, reasons) if reasons else (ADOPT, [])


# ---------------------------------------------------------------------------
# A1
# ---------------------------------------------------------------------------

def a1_series(marks: Mapping[str, Mapping[str, Any]], arm_cash: float, picks: str, twin: str) -> List[Dict[str, Any]]:
    """One row per usable mark after NAV(0): ``{"date", "d", "a" (or None), "ratio", "exposure": (picks, twin)}``.
    ``marks``: ``{date: mark}``, already one line per date."""
    if not _positive(arm_cash):
        raise ValueError("the arms' seeded cash is unknown")
    previous = {picks: (float(arm_cash), 0.0), twin: (float(arm_cash), 0.0)}  # (nav, invested share)
    rows: List[Dict[str, Any]] = []
    for day in sorted(marks):
        arms = marks[day].get("arms") or {}
        now = {}
        for arm in (picks, twin):
            book = arms.get(arm) or {}
            nav = book.get("nav")
            if not _positive(nav):
                break
            cash, accrued = book.get("cash"), book.get("accrued_dividends")
            known = all(isinstance(v, (int, float)) and math.isfinite(v) for v in (cash, accrued))
            now[arm] = (float(nav), 1.0 - (cash + accrued) / nav if known else None)
        if len(now) != 2:
            continue
        rp, rt = (now[a][0] / previous[a][0] - 1.0 for a in (picks, twin))
        ep, et = previous[picks][1], previous[twin][1]
        ratio = ep / et if ep is not None and et is not None and et >= A1_MIN_TWIN_EXPOSURE else None
        rows.append({"date": day, "d": rp - rt, "a": None if ratio is None else rp - ratio * rt, "ratio": ratio,
                     "exposure": (now[picks][1], now[twin][1])})
        previous = now
    return rows


def _passes(stat: Mapping[str, Any]) -> int:
    """+1 better, -1 worse, 0 neither."""
    better, worse = stat.get("p_better"), stat.get("p_worse")
    if better is not None and better < A1_P and stat.get("mean_daily", 0) > 0:
        return 1
    if worse is not None and worse < A1_P and stat.get("mean_daily", 0) < 0:
        return -1
    return 0


def a1_look(rows: Sequence[Mapping[str, Any]], *, look: int, sessions: int, decided: int) -> Dict[str, Any]:
    """The decision table at look 1 or 2, on the first ``A1_LOOKS[look - 1]`` rows. ``sessions``: NYSE sessions from the
    start to the last row used; ``decided``: those with a plan."""
    n = A1_LOOKS[look - 1]
    used = list(rows[:n])
    if len(used) < n:
        raise ValueError(f"look {look} needs {n} usable returns")
    d = edge_statistic(pd.Series([r["d"] for r in used], index=[r["date"] for r in used]))
    a_rows = [r for r in used if r["a"] is not None]
    a_missing = 1.0 - len(a_rows) / n
    a = edge_statistic(pd.Series([r["a"] for r in a_rows], index=[r["date"] for r in a_rows], dtype=float))
    d_sign = _passes(d)
    a_sign = _passes(a) if a_missing <= A1_MAX_A_MISSING else 0
    share = decided / sessions if sessions > 0 else 0.0
    if share < A1_MIN_DECIDED:
        outcome, final = "inconclusive: too few sessions had a decision", look == 2
    elif d_sign and a_sign == d_sign:
        outcome, final = f"the agent picks {'better' if d_sign > 0 else 'worse'} than the score", True
    elif d_sign:
        outcome, final = (f"the agent did {'better' if d_sign > 0 else 'worse'}, not shown to be picking; exposure may explain it",
                          True)
    else:
        outcome, final = "inconclusive", look == 2
    ratios = [r["ratio"] for r in used if r["ratio"] is not None]
    exposure = [[r["exposure"][i] for r in used if r["exposure"][i] is not None] for i in (0, 1)]
    return {"look": look, "n": n, "outcome": outcome, "final": final, "d": d, "a": a, "a_missing_share": a_missing,
            "largest_ratio": max(ratios) if ratios else None, "sessions": sessions, "decided": decided,
            "mean_exposure_picks": statistics.fmean(exposure[0]) if exposure[0] else None,
            "mean_exposure_twin": statistics.fmean(exposure[1]) if exposure[1] else None,
            "first": used[0]["date"], "last": used[-1]["date"]}


# ---------------------------------------------------------------------------
# O1
# ---------------------------------------------------------------------------

def o1_summary(trades: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Numbers only for one arm's closed trades: no test and no verdict."""
    out: Dict[str, Any] = {"closed": len(trades)}
    for key in ("d_pct", "d_raw_pct"):
        values = [float(t[key]) for t in trades if isinstance(t.get(key), (int, float)) and math.isfinite(t[key])]
        out[key] = {"n": len(values), "mean": statistics.fmean(values) if values else None,
                    "median": statistics.median(values) if values else None,
                    "above_zero": sum(1 for v in values if v > _DEGENERATE)}
    return out
