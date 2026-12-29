"""Scores logged advisory calls against SPY: is the advice right more than luck?

Pure math over ``AdviceCallStore.score_frame()`` (no DB, no network). One home for
what "right" means, so the web app, the MCP tools and the docs say the same thing.

What counts as right, at each horizon (5, 20, 60 NYSE sessions, close to close,
dividends included, trading costs ignored):

* BUY: the stock beat SPY.
* SELL: the stock did worse than SPY.
* HOLD on a stock you own: it did not trail SPY by more than the margin (keeping
  it cost you little).
* HOLD on a stock you don't own: it did not beat SPY by more than the margin (you
  missed little by not buying).
* HOLD with holdings unknown that day: not judged.

``HOLD_MARGIN`` is a chosen convention, not a measurement: HOLD claims "nothing
worth doing", so it needs room for ordinary movement, and that room grows with
time. ``vs doing nothing`` is the second yardstick: a BUY that rose, a SELL that
fell, whatever SPY did.

How luck is kept out of it:

* Daily calls on one stock share most of their window, so each stock counts once
  per window (``thin_non_overlapping``): 20 daily BUYs are about one 20-day call.
* Calls made in the same weeks share one market, so the 95% range treats each
  horizon-long period as one draw (clustered, with a one-lag term for windows that
  run into the next period) and uses a t value for that many periods.
* Under ``MIN_CALLS`` separate calls or ``MIN_PERIODS`` separate periods the
  verdict is ``not_enough_data``, whatever the hit rate looks like.
* ``baseline_rate`` runs the same test on every stock logged that day. A test that
  60% of stocks pass makes a 60% hit rate worthless.

Undue or unmeasurable outcomes are left out and counted, never scored as 0
(CONSTRAINT #4).
"""
from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from execution.entry_decision_stats import session_positions, thin_non_overlapping

HORIZONS: Tuple[int, ...] = (5, 20, 60)
MAIN_HORIZON = 20
ACTIONS: Tuple[str, ...] = ("BUY", "SELL", "HOLD")
HOLD_MARGIN: Dict[int, float] = {5: 0.02, 20: 0.04, 60: 0.07}
MIN_CALLS = 30
MIN_PERIODS = 10

NOT_ENOUGH = "not_enough_data"
BETTER = "better"
WORSE = "worse"
UNCLEAR = "unclear"

DEFINITIONS: Dict[str, str] = {
    "BUY": "Right when the stock beat SPY.",
    "SELL": "Right when the stock did worse than SPY.",
    "HOLD": ("Right when nothing was missed: a stock you own didn't trail SPY by more than the margin, "
             "and one you don't own didn't beat it by more. The margin is 2% over 5 days, 4% over 20 and 7% over 60."),
}
CAVEATS: Tuple[str, ...] = (
    "Trading costs and taxes are not counted.",
    "Repeat calls on one stock count once per window, because their results overlap.",
    "The verdict is looked at every day, so a narrow win can still be luck.",
)


def _round(value: Any, digits: int = 6) -> Optional[float]:
    f = float(value)
    return round(f, digits) if math.isfinite(f) else None


def clustered_interval(values: np.ndarray, periods: np.ndarray) -> Tuple[float, Optional[Tuple[float, float]]]:
    """Mean of ``values`` and its 95% range with each period as one draw.

    CR1 clustered variance plus a Bartlett one-lag term between neighbouring
    periods, never below the plain clustered one; t with (periods - 1) degrees of
    freedom. The range is None with fewer than 2 periods."""
    n = len(values)
    mean = float(np.mean(values))
    labels, codes = np.unique(periods, return_inverse=True)
    g = len(labels)
    if g < 2:
        return mean, None
    from scipy import stats

    sums = np.bincount(codes, weights=values - mean, minlength=g)
    neighbours = np.diff(labels) == 1
    lagged = float(np.sum(sums[1:][neighbours] * sums[:-1][neighbours]))
    plain = float(np.sum(sums ** 2))
    half = float(stats.t.ppf(0.975, g - 1)) * math.sqrt(g / (g - 1) * max(plain, plain + lagged)) / n
    return mean, (mean - half, mean + half)


def _test(action: str, excess: np.ndarray, is_held: np.ndarray, margin: float) -> np.ndarray:
    """1.0 right, 0.0 wrong per row, NaN when it can't be judged. ``is_held`` is
    1.0 / 0.0 / NaN (unknown); only HOLD reads it."""
    if action == "BUY":
        right = excess > 0
    elif action == "SELL":
        right = excess < 0
    else:
        right = np.where(is_held == 1.0, excess >= -margin, excess <= margin)
    known = np.isfinite(excess) & (np.isfinite(is_held) if action == "HOLD" else True)
    return np.where(known, right.astype(float), np.nan)


def _pool_rates(day: pd.DataFrame, action: str, margin: float) -> Dict[str, pd.Series]:
    """Session -> share of ALL stocks logged that day passing the action's test."""
    excess = day["_excess"].to_numpy(dtype=float)

    def rate(held: float) -> pd.Series:
        passed = _test(action, excess, np.full(len(excess), held), margin)
        return pd.Series(passed, index=day["session_date"].to_numpy()).groupby(level=0).mean()

    return {"held": rate(1.0), "not_held": rate(0.0)}


def _verdict(action: str, h: int, n: int, periods: int, mean: float, ci: Optional[Tuple[float, float]]) -> Tuple[str, str]:
    if n < MIN_CALLS or periods < MIN_PERIODS or ci is None:
        return NOT_ENOUGH, (f"Not enough data yet: {min(n, MIN_CALLS)} of {MIN_CALLS} separate calls, "
                            f"{min(periods, MIN_PERIODS)} of {MIN_PERIODS} separate {h}-day periods.")
    if action == "HOLD":
        what = (f"HOLDs passed {abs(mean):.0%} {'more' if mean >= 0 else 'less'} often than a stock picked at random "
                f"from the same days (95% range {ci[0]:+.0%} to {ci[1]:+.0%})")
    else:
        # ``mean`` is already in the call's favour: a SELL is right when the stock lags.
        ahead = (mean >= 0) == (action == "BUY")
        what = (f"the stocks {'beat' if ahead else 'trailed'} SPY by {abs(mean):.1%} on average "
                f"(95% range {ci[0]:+.1%} to {ci[1]:+.1%} in the call's favor)")
    if ci[0] > 0:
        return BETTER, f"Working so far: {what}."
    if ci[1] < 0:
        return WORSE, f"Not working: {what}."
    return UNCLEAR, f"No clear edge: {what}."


def _score(day_pool: pd.DataFrame, calls: pd.DataFrame, action: str, h: int) -> Dict[str, Any]:
    margin = HOLD_MARGIN[h]
    held = calls["_held"].to_numpy(dtype=float)
    hit = _test(action, calls["_excess"].to_numpy(dtype=float), held, margin)
    judged = np.isfinite(hit) & np.isfinite(calls["_pos"].to_numpy(dtype=float))
    out: Dict[str, Any] = {
        "horizon": h, "calls_logged": int(len(calls)), "calls_measured": int(judged.sum()),
        "calls_scored": 0, "periods": 0, "right": 0, "hit_rate": None, "hit_ci": None, "baseline_rate": None,
        "avg_vs_spy": None, "edge": None, "edge_ci": None, "right_vs_nothing": None, "avg_return": None,
    }
    judged_calls = calls[judged]
    keep = thin_non_overlapping(judged_calls["_pos"].to_numpy(), judged_calls["symbol"].to_numpy(), h)
    kept, hit, held = judged_calls[keep], hit[judged][keep], held[judged][keep]
    n = len(kept)
    if not n:
        out["verdict"], out["verdict_text"] = _verdict(action, h, 0, 0, float("nan"), None)
        return out
    period = (kept["_pos"].to_numpy(dtype=float) // h).astype(int)
    excess = kept["_excess"].to_numpy(dtype=float)
    returns = kept["_ret"].to_numpy(dtype=float)
    rates = _pool_rates(day_pool, action, margin)
    base = np.where(held == 1.0, rates["held"].reindex(kept["session_date"]).to_numpy(dtype=float),
                    rates["not_held"].reindex(kept["session_date"]).to_numpy(dtype=float))
    hit_rate, hit_ci = clustered_interval(hit, period)
    edge_values = {"BUY": excess, "SELL": -excess, "HOLD": hit - base}[action]
    edge, edge_ci = clustered_interval(edge_values, period)
    periods = int(len(np.unique(period)))
    verdict, text = _verdict(action, h, n, periods, edge, edge_ci)
    enough = verdict != NOT_ENOUGH
    out.update(
        calls_scored=n, periods=periods, right=int(hit.sum()), hit_rate=_round(hit_rate),
        # A range from a handful of periods looks exact and isn't: shown only once there is enough.
        hit_ci=[_round(max(0.0, hit_ci[0])), _round(min(1.0, hit_ci[1]))] if enough and hit_ci else None,
        baseline_rate=_round(np.mean(base)), avg_vs_spy=_round(np.mean(excess)), edge=_round(edge),
        edge_ci=[_round(edge_ci[0]), _round(edge_ci[1])] if enough and edge_ci else None,
        right_vs_nothing=None if action == "HOLD" else int(np.sum(returns > 0 if action == "BUY" else returns < 0)),
        avg_return=_round(np.mean(returns)), verdict=verdict, verdict_text=text,
    )
    return out


def build_scorecard(calls: pd.DataFrame) -> Dict[str, Any]:
    """The whole scorecard as plain JSON-safe values. ``calls`` is
    ``AdviceCallStore.score_frame()``."""
    df = calls.copy()
    df["_pos"] = session_positions(df["session_date"]) if len(df) else np.array([], dtype=float)
    df["_held"] = pd.to_numeric(df["is_held"].map({True: 1.0, False: 0.0}), errors="coerce")
    status = df["fill_status"]
    by_action: Dict[str, Dict[str, Any]] = {a: {} for a in ACTIONS}
    for h in HORIZONS:
        ret = pd.to_numeric(df[f"fwd_ret_{h}d"], errors="coerce")
        spy = pd.to_numeric(df[f"spy_ret_{h}d"], errors="coerce")
        measured = df.assign(_ret=ret, _excess=(ret - spy))
        pool = measured.drop_duplicates(["session_date", "symbol"])
        for action in ACTIONS:
            by_action[action][str(h)] = _score(pool, measured[measured["action"] == action], action, h)
    actions: Dict[str, Any] = {}
    for action in ACTIONS:
        rows = df["action"] == action
        actions[action] = {
            "definition": DEFINITIONS[action],
            "calls_logged": int(rows.sum()),
            "holding_unknown": int((rows & df["_held"].isna()).sum()) if action == "HOLD" else None,
            "by_horizon": by_action[action],
            "summary": _summary(action, by_action[action]),
        }
    filled_at = pd.to_datetime(df["filled_at"], errors="coerce").max() if len(df) else None
    return {
        "horizons": list(HORIZONS), "main_horizon": MAIN_HORIZON, "min_calls": MIN_CALLS, "min_periods": MIN_PERIODS,
        "hold_margins": {str(h): m for h, m in HOLD_MARGIN.items()},
        "calls_logged": int(len(df)), "symbols": int(df["symbol"].nunique()),
        "first_session": str(df["session_date"].min()) if len(df) else None,
        "last_session": str(df["session_date"].max()) if len(df) else None,
        "last_updated_at": filled_at.isoformat() + "Z" if filled_at is not None and pd.notna(filled_at) else None,
        "waiting": int((status.isna() | (status == "pending")).sum()),
        "unmeasurable": int(status.isin(["no_bars", "not_a_session"]).sum()),
        "actions": actions,
        "caveats": list(CAVEATS),
    }


def _summary(action: str, by_horizon: Dict[str, Dict[str, Any]]) -> str:
    """One sentence to show beside a new call: the 20-day record, or the 5-day one
    until a 20-day result exists."""
    row = next((by_horizon[str(h)] for h in (MAIN_HORIZON, min(HORIZONS)) if by_horizon[str(h)]["calls_scored"]), None)
    if row is None:
        return f"No {action} call has been scored yet. The first results come 5 trading days after a call is saved."
    h, n = row["horizon"], row["calls_scored"]
    text = f"Past {action} calls were right {row['right']} of {n} times over {h} days ({row['hit_rate']:.0%})"
    if row["verdict"] == NOT_ENOUGH:
        return f"{text}. That's too few to judge: {row['verdict_text'].split(': ', 1)[1]}"
    lo, hi = row["hit_ci"]
    return (f"{text}, range {lo:.0%} to {hi:.0%}. The same test passes for {row['baseline_rate']:.0%} of all "
            f"logged stocks. {row['verdict_text']}")


def track_records(scorecard: Dict[str, Any]) -> Dict[str, str]:
    """Action -> the sentence shown beside a new call."""
    return {action: block["summary"] for action, block in (scorecard.get("actions") or {}).items()}

