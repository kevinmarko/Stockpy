"""Paper lab books that rank on prices only: the shared equal-weight control,
L5 (short-term reversal) and L6 (low volatility).

Phase 1 of the paper lab, PR 1 of the L5-L9 plan
(``.claude/paper_lab_l5_l9_phase1_implementation_plan.md``). The arm rules are
the registered ones in ``docs/experiments/l5_short_term_reversal.md`` and
``docs/experiments/l6_low_volatility.md``; the accounting, the cost model and
the timing convention are ``validation/lab_books.py``'s, reused unchanged.

Pure pandas/numpy plus an injected cost model: no network, no database.

Two steps, kept apart on purpose
--------------------------------
1. **Schedules** (``l5_schedules``, ``l6_schedules``,
   ``equal_weight_schedule``): which names each arm holds from each fill day.
   They read closes only up to each signal day and compute no return.
   ``scripts/lab_backtest.py --coverage-only`` stops here, so the membership
   counts and the name turnover can be checked before any result exists
   (the plan's no-peeking rule).
2. **Books** (``build_l5_books``, ``build_l6_books``): the schedules run
   through ``lab_books.simulate_book``, net of ``TieredCostModel`` costs.

Timing
------
* Equal weight and L6: signal at the last session of each month, fill at the
  next session's close (``lab_books.month_end_signal_days``).
* L5: signal at the last session of each calendar week, fill at the next
  session's close. Between monthly universe dates the weekly ranking uses the
  latest universe built on or before the signal day (the study file's rule).

A name without the lookback a rule needs is not ranked, never given a filler
score (CONSTRAINT #4).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from validation import lab_books
from validation.lab_books import (
    BookResult,
    _DEGENERATE_STD,
    _equal_weights,
    banded_selection,
    fill_days,
    random_selection,
    rank_members,
    simulate_book,
)

__all__ = [
    "EQUAL_WEIGHT_SLEEVE_ID",
    "L5Params",
    "L6Params",
    "week_end_signal_days",
    "universe_asof",
    "short_term_return",
    "trailing_vol",
    "losers_count",
    "weekly_loser_ranks",
    "equal_weight_schedule",
    "l5_schedules",
    "l6_schedules",
    "name_turnover",
    "from_first_holding",
    "beta_alpha",
    "build_l5_books",
    "build_l6_books",
]

#: The shared equal-weight control's sleeve id (L5, L6, L8 and L9's e_t).
EQUAL_WEIGHT_SLEEVE_ID: str = "lab/control/equal_weight"

Schedule = Dict[pd.Timestamp, Dict[str, float]]


@dataclass(frozen=True)
class L5Params:
    """L5's registered rule (``l5_short_term_reversal.md``); fixed, not tuned."""

    #: Sessions in the reversal window (Jegadeesh 1990; Lehmann 1990).
    window: int = 5
    #: The bottom tenth of the ranked universe is held.
    frac: float = 0.10
    #: At least this many names (10% of the 500-name universe), so a short
    #: universe does not shrink the book below the registered 50 names.
    min_names: int = 50


@dataclass(frozen=True)
class L6Params:
    """L6's registered rule (``l6_low_volatility.md``); fixed, not tuned."""

    #: Sessions of daily log returns in the volatility window.
    window: int = 252
    #: Fewest finite returns in the window for a name to be ranked.
    min_returns: int = 200
    #: Enter the lowest 20%, exit only when a held name leaves the lowest 40%.
    enter_frac: float = 0.20
    exit_frac: float = 0.40


# ---------------------------------------------------------------------------
# Calendar and universe
# ---------------------------------------------------------------------------

def week_end_signal_days(calendar: pd.DatetimeIndex, start: Optional[pd.Timestamp] = None) -> List[pd.Timestamp]:
    """The last session of each calendar week (Monday to Sunday) in ``calendar``.

    A week ending in a holiday uses its last real session. The final week is
    kept only if a later session exists, so its signal day is a completed
    week, not "today".
    """
    cal = pd.DatetimeIndex(sorted(pd.DatetimeIndex(calendar).unique()))
    if cal.empty:
        return []
    weeks = cal.to_period("W-SUN")
    last = pd.Series(cal, index=cal).groupby(weeks).max()
    final = cal[-1]
    out: List[pd.Timestamp] = []
    for day in last.tolist():
        day = pd.Timestamp(day)
        if day == final:
            continue
        if start is not None and day < pd.Timestamp(start):
            continue
        out.append(day)
    return out


def universe_asof(universe: Mapping[pd.Timestamp, Sequence[str]], day: pd.Timestamp) -> Optional[Tuple[str, ...]]:
    """The latest universe built on or before ``day``; ``None`` before the first."""
    day = pd.Timestamp(day)
    dates = [pd.Timestamp(d) for d in universe if pd.Timestamp(d) <= day]
    if not dates:
        return None
    return tuple(universe[max(dates)])


# ---------------------------------------------------------------------------
# Scores
# ---------------------------------------------------------------------------

def short_term_return(closes: pd.DataFrame, window: int = 5) -> pd.DataFrame:
    """Total return over the last ``window`` sessions: ``close_t / close_{t-window} - 1``.

    NaN unless every close from t-window to t is finite and positive, so a
    gap in the bars never passes for a full window. The value on day t uses
    closes up to t only.
    """
    if window < 1:
        raise ValueError("window must be at least 1")
    c = closes.where(closes > 0)
    ret = c / c.shift(window) - 1.0
    full = c.notna().astype(float).rolling(window + 1, min_periods=window + 1).sum() >= window + 1
    return ret.where(full)


def trailing_vol(closes: pd.DataFrame, window: int = 252, min_returns: int = 200) -> pd.DataFrame:
    """Sample standard deviation of daily log returns over the ``window``
    sessions ending on day t, with at least ``min_returns`` finite returns.

    A degenerate (near-zero) deviation is NaN, not a score (CLAUDE.md
    degenerate-std guard). The value on day t uses closes up to t only.
    """
    if not 2 <= min_returns <= window:
        raise ValueError("need 2 <= min_returns <= window")
    c = closes.where(closes > 0)
    logret = np.log(c / c.shift(1))
    logret = logret.replace([np.inf, -np.inf], np.nan)
    sd = logret.rolling(window, min_periods=min_returns).std(ddof=1)
    return sd.where(sd >= _DEGENERATE_STD)


def losers_count(n_ranked: int, frac: float = 0.10, min_names: int = 50) -> int:
    """Names L5 holds out of ``n_ranked``: the bottom ``frac``, at least
    ``min_names``, never more than were ranked."""
    if n_ranked <= 0:
        return 0
    return min(n_ranked, max(int(math.floor(frac * n_ranked + 1e-9)), min_names, 1))


# ---------------------------------------------------------------------------
# Schedules (no returns)
# ---------------------------------------------------------------------------

def equal_weight_schedule(
    calendar: pd.DatetimeIndex,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    exec_lag: int = 1,
) -> Schedule:
    """``lab/control/equal_weight``: every universe member at each monthly
    signal day, equal weight, filled at the next session."""
    signals = sorted(pd.Timestamp(s) for s in universe)
    fills = fill_days(calendar, signals, exec_lag)
    return {fills[s]: _equal_weights(sorted(universe[s])) for s in signals if s in fills}


def random_schedule(
    calendar: pd.DatetimeIndex,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    exec_lag: int = 1,
) -> Schedule:
    """The shared random control (``lab/control/random``), monthly, as in L1."""
    signals = sorted(pd.Timestamp(s) for s in universe)
    fills = fill_days(calendar, signals, exec_lag)
    return {fills[s]: _equal_weights(random_selection(universe[s], s)) for s in signals if s in fills}


def weekly_loser_ranks(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    window: int = 5,
    exec_lag: int = 1,
) -> Iterator[Tuple[pd.Timestamp, pd.Timestamp, Tuple[str, ...], List[str]]]:
    """``(signal day, fill day, universe members, ranked names)`` for each weekly signal that has a
    fill: the latest universe ranked by ``window``-session return, biggest loser first. The one
    ranking of L5 and L17."""
    first_universe = min((pd.Timestamp(d) for d in universe), default=None)
    if first_universe is None:
        return
    cal = pd.DatetimeIndex(closes.index)
    signals = week_end_signal_days(cal, start=first_universe)
    fills = fill_days(cal, signals, exec_lag)
    scores = short_term_return(closes, window)
    cols = set(map(str, scores.columns))
    for s in signals:
        if s not in fills:
            continue
        members = universe_asof(universe, s) or ()
        # Biggest losers first: rank on the negated return.
        yield s, fills[s], members, rank_members(-scores.loc[s], [m for m in members if m in cols])


def l5_schedules(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    params: L5Params = L5Params(),
    exec_lag: int = 1,
) -> Dict[str, Any]:
    """L5's ``losers`` schedule: each week, the bottom of the latest universe
    by ``window``-session return, equal weight, whole book replaced.

    Returns ``{"losers": schedule, "log": [...]}``; the log has one row per
    weekly signal day (universe size, names ranked, names held).
    """
    sched: Schedule = {}
    log: List[Dict[str, Any]] = []
    for s, fill, members, ranked in weekly_loser_ranks(closes, universe, params.window, exec_lag):
        held = sorted(ranked[: losers_count(len(ranked), params.frac, params.min_names)])
        sched[fill] = _equal_weights(held)
        log.append({"signal_day": s.strftime("%Y-%m-%d"), "universe": len(members),
                    "ranked": len(ranked), "held": len(held)})
    return {"losers": sched, "log": log}


def l6_schedules(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    params: L6Params = L6Params(),
    exec_lag: int = 1,
) -> Dict[str, Any]:
    """L6's ``low_vol`` schedule: monthly, the lowest ``enter_frac`` by
    trailing volatility enters, a held name stays while in the lowest
    ``exit_frac`` (``lab_books.banded_selection``), equal weight.

    Returns ``{"low_vol": schedule, "log": [...]}``.
    """
    cal = pd.DatetimeIndex(closes.index)
    signals = sorted(pd.Timestamp(s) for s in universe)
    fills = fill_days(cal, signals, exec_lag)
    vol = trailing_vol(closes, params.window, params.min_returns)
    cols = set(map(str, vol.columns))
    sched: Schedule = {}
    log: List[Dict[str, Any]] = []
    held: List[str] = []
    for s in signals:
        if s not in fills:
            continue
        members = [m for m in universe[s] if m in cols]
        # Least volatile first: rank on the negated volatility.
        ranked = rank_members(-vol.loc[s], members)
        held = banded_selection(ranked, held, params.enter_frac, params.exit_frac) if ranked else []
        sched[fills[s]] = _equal_weights(sorted(held))
        log.append({"signal_day": s.strftime("%Y-%m-%d"), "universe": len(universe[s]),
                    "ranked": len(ranked), "held": len(held)})
    return {"low_vol": sched, "log": log}


def name_turnover(schedule: Schedule) -> Dict[str, Any]:
    """Share of the book's names replaced at each fill, from the names alone
    (no prices, no returns): ``|new - old| / max(len(new), 1)``. The first
    fill is not counted (it buys from cash)."""
    fills = sorted(schedule)
    rates: List[float] = []
    prev: Optional[set] = None
    for f in fills:
        names = set(schedule[f])
        if prev is not None:
            rates.append(len(names - prev) / max(len(names), 1))
        prev = names
    held = [len(schedule[f]) for f in fills]
    return {
        "fills": len(fills),
        "mean_names_held": float(np.mean(held)) if held else None,
        "min_names_held": int(min(held)) if held else None,
        "mean_name_turnover_per_fill": float(np.mean(rates)) if rates else None,
    }


# ---------------------------------------------------------------------------
# Exploratory: beta and alpha (L6)
# ---------------------------------------------------------------------------

def beta_alpha(treatment: pd.Series, control: pd.Series, start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """OLS beta of ``treatment`` on ``control`` (daily) and the annualized
    alpha ``mean(t - beta * c) * 252``, on their common finite days from
    ``start``. ``None`` with fewer than 2 days or a degenerate control."""
    frame = pd.concat([pd.Series(treatment, dtype=float).rename("t"),
                       pd.Series(control, dtype=float).rename("c")], axis=1, join="inner")
    frame = frame.replace([np.inf, -np.inf], np.nan).dropna()
    if start is not None:
        frame = frame.loc[pd.Timestamp(start):]
    if len(frame) < 2:
        return {"beta": None, "alpha_annualized": None, "days": int(len(frame))}
    var_c = float(frame["c"].var(ddof=1))
    if not math.isfinite(var_c) or var_c < _DEGENERATE_STD ** 2:
        return {"beta": None, "alpha_annualized": None, "days": int(len(frame))}
    beta = float(frame["t"].cov(frame["c"]) / var_c)
    alpha = float((frame["t"] - beta * frame["c"]).mean() * lab_books.TRADING_DAYS_PER_YEAR)
    return {"beta": beta, "alpha_annualized": alpha, "days": int(len(frame))}


# ---------------------------------------------------------------------------
# Books
# ---------------------------------------------------------------------------

def from_first_holding(schedule: Schedule) -> Schedule:
    """Drop the empty fills before an arm's first non-empty one. An empty
    target is a fill into cash, so without this an arm still in its warm-up
    would "start" holding nothing and pull the comparison window earlier."""
    out = dict(schedule)
    for f in sorted(out):
        if out[f]:
            break
        del out[f]
    return out


def _later_start(*books: BookResult) -> Optional[pd.Timestamp]:
    """The session after the later of the arms' first fills. On a fill day
    an arm earns nothing yet and pays its buy-in cost (``simulate_book``), so
    the read starts once both arms are invested: "returns from the session
    after" (lab_README.md phase-1 choice 2; batch review #7)."""
    starts = [b.start for b in books]
    if any(s is None for s in starts):
        return None
    t = max(starts)
    idx = books[0].returns.index
    later = idx[idx > t]
    return pd.Timestamp(later[0]) if len(later) else None


def build_l5_books(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    cost_model: Any,
    *,
    sleeve_cash: float = 5_000.0,
    params: L5Params = L5Params(),
    exec_lag: int = 1,
    trade_prices: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """L5's arms: ``losers`` (treatment), ``equal_weight`` (the shared
    control) and the shared random ``control`` (secondary), all net of costs.

    The comparison starts the session after the later of the two arms'
    first fills, so d_t is never read while one arm is still in cash.
    """
    cal = pd.DatetimeIndex(closes.index)
    sch = l5_schedules(closes, universe, params, exec_lag)
    books = {
        "losers": simulate_book("losers", closes, from_first_holding(sch["losers"]), cost_model,
                                sleeve_cash, trade_prices),
        "equal_weight": simulate_book("equal_weight", closes, equal_weight_schedule(cal, universe, exec_lag),
                                      cost_model, sleeve_cash, trade_prices),
        "control": simulate_book("control", closes, random_schedule(cal, universe, exec_lag),
                                 cost_model, sleeve_cash, trade_prices),
    }
    return {"books": books, "comparison_start": _later_start(books["losers"], books["equal_weight"]),
            "log": sch["log"], "params": params}


def build_l6_books(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    cost_model: Any,
    *,
    sleeve_cash: float = 5_000.0,
    params: L6Params = L6Params(),
    exec_lag: int = 1,
    trade_prices: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """L6's arms: ``low_vol`` (treatment), ``equal_weight`` and the random
    ``control``. The comparison starts the session after the later first
    fill (low_vol's, after its volatility warm-up)."""
    cal = pd.DatetimeIndex(closes.index)
    sch = l6_schedules(closes, universe, params, exec_lag)
    books = {
        "low_vol": simulate_book("low_vol", closes, from_first_holding(sch["low_vol"]), cost_model,
                                 sleeve_cash, trade_prices),
        "equal_weight": simulate_book("equal_weight", closes, equal_weight_schedule(cal, universe, exec_lag),
                                      cost_model, sleeve_cash, trade_prices),
        "control": simulate_book("control", closes, random_schedule(cal, universe, exec_lag),
                                 cost_model, sleeve_cash, trade_prices),
    }
    return {"books": books, "comparison_start": _later_start(books["low_vol"], books["equal_weight"]),
            "log": sch["log"], "params": params}
