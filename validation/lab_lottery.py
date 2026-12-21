"""Paper lab L9: the random-strategy lottery (the luck benchmark).

Phase 1 of the paper lab, PR 3 of the L5-L9 plan
(``.claude/paper_lab_l5_l9_phase1_implementation_plan.md``). The rules are
the registered ones in ``docs/experiments/l9_random_lottery.md``; where the
study file leaves a detail open, its dated note of 2026-11-27 (written before
any backtest data was read) says how it is read here. The accounting, the cost
model and the timing convention are ``validation/lab_books.py``'s, and the
e_t baseline is the shared ``lab/control/equal_weight`` arm from
``validation/lab_price_books.py``, all reused unchanged.

**L9 is a benchmark only.** None of its strategies is ever adopted, promoted,
turned into a Pilot, a paper sleeve or a lab arm, whatever its result.

Pure pandas/numpy plus an injected cost model: no network, no database.

The pieces
----------
* :func:`draw_strategies`: the registered generator (``random.Random`` with
  seed 2026112509, ``choice`` in the stated field order, repeats skipped).
  Its output is pinned to the study file's 20-row table by
  ``tests/test_lab_lottery.py``.
* Six factors (``FACTORS``), each a pure function of data on or before the
  signal close. A name is scored only when all ``L + 1`` adjusted closes of
  its window are present and positive (CONSTRAINT #4: a gap is never a
  score).
* :func:`lottery_schedules`: which names each strategy holds from each fill
  day, computing no return (``scripts/lab_backtest.py --study l9
  --coverage-only`` stops here).
* :func:`build_lottery_books`: the schedules run through
  ``lab_books.simulate_book``, net of ``TieredCostModel`` costs, plus the
  equal-weight control.
* :func:`lottery_distribution`: per window, each strategy's statistics, their
  median and 90th percentile, and the count that pass the gate.

Timing
------
Strategy k's signal days are every ``H`` sessions of the calendar from its
first rebalance (the first session, on or after the first universe build, at
which the calendar holds ``L + 1`` sessions). Each signal fills at the next
session's close (``exec_lag=1``) and the whole book is replaced by the top N,
equal weight. Between monthly universe builds the latest universe built on or
before the signal day is used (``lab_price_books.universe_asof``).
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from validation import lab_books, lab_stats
from validation.lab_books import BookResult, _DEGENERATE_STD, _equal_weights, fill_days, rank_members, simulate_book
from validation.lab_price_books import (
    EQUAL_WEIGHT_SLEEVE_ID,
    from_first_holding,
    equal_weight_schedule,
    name_turnover,
    universe_asof,
)

__all__ = [
    "SEED",
    "N_STRATEGIES",
    "FACTOR_NAMES",
    "LOOKBACKS",
    "DIRECTIONS",
    "HOLDS",
    "TOP_NS",
    "FACTORS",
    "DISTRIBUTION_STATS",
    "LotteryStrategy",
    "LotteryBars",
    "draw_strategies",
    "factor_return",
    "factor_volatility",
    "factor_max_daily_return",
    "factor_high_proximity",
    "factor_trend_gap",
    "factor_dollar_volume",
    "rebalance_signal_days",
    "lottery_schedules",
    "build_lottery_books",
    "window_stats",
    "lottery_distribution",
    "WAVE2_SEED",
    "WAVE2_N_STRATEGIES",
    "draw_wave2_strategies",
    "alpha_vs_equal_weight",
    "wave2_lottery_guard",
]

#: The registered seed (``l9_random_lottery.md``, "Generator").
SEED: int = 2026112509
#: The registered number of strategies. Fixed: never redrawn or extended.
N_STRATEGIES: int = 20

# The grammar, in the order the study file lists each field's choices. The
# order matters: ``random.choice`` picks by index.
FACTOR_NAMES: Tuple[str, ...] = (
    "return", "volatility", "max_daily_return", "high_proximity", "trend_gap", "dollar_volume",
)
LOOKBACKS: Tuple[int, ...] = (5, 21, 63, 126, 252)
DIRECTIONS: Tuple[int, ...] = (+1, -1)
HOLDS: Tuple[int, ...] = (5, 21, 63)
TOP_NS: Tuple[int, ...] = (25, 50, 100)

Schedule = Dict[pd.Timestamp, Dict[str, float]]


@dataclass(frozen=True)
class LotteryStrategy:
    """One draw: (factor, lookback L, direction, hold H, top N)."""

    id: str
    factor: str
    lookback: int
    direction: int
    hold: int
    top_n: int

    def as_tuple(self) -> Tuple[str, int, int, int, int]:
        return (self.factor, self.lookback, self.direction, self.hold, self.top_n)

    def as_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "factor": self.factor, "lookback": self.lookback,
                "direction": "+" if self.direction > 0 else "-", "hold": self.hold, "top_n": self.top_n}


def draw_strategies(seed: int = SEED, n: int = N_STRATEGIES) -> List[LotteryStrategy]:
    """The registered generator: ``random.Random(seed)``; for each draw, in
    this order, ``choice`` of factor, L, direction (+1 then -1), H and N; a
    tuple already drawn is skipped and drawing continues until there are
    ``n``. Ids are ``R01``, ``R02``, ... in draw order."""
    space = len(FACTOR_NAMES) * len(LOOKBACKS) * len(DIRECTIONS) * len(HOLDS) * len(TOP_NS)
    if not 0 <= n <= space:
        raise ValueError(f"n must be between 0 and {space} (the grammar's distinct tuples)")
    rng = random.Random(seed)
    seen: set = set()
    out: List[LotteryStrategy] = []
    while len(out) < n:
        t = (
            rng.choice(list(FACTOR_NAMES)),
            rng.choice(list(LOOKBACKS)),
            rng.choice(list(DIRECTIONS)),
            rng.choice(list(HOLDS)),
            rng.choice(list(TOP_NS)),
        )
        if t in seen:
            continue
        seen.add(t)
        out.append(LotteryStrategy(f"R{len(out) + 1:02d}", *t))
    return out


# ---------------------------------------------------------------------------
# Factors
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LotteryBars:
    """The three wide frames (dates by symbols) the factors read.

    ``adj_close``: dividend-adjusted closes, for returns and the five price
    factors. ``raw_close`` and ``volume``: as-traded closes and volumes, for
    ``dollar_volume`` (and, in the runner, the universe and costs).
    """

    adj_close: pd.DataFrame
    raw_close: pd.DataFrame
    volume: pd.DataFrame


def _positive(adj: pd.DataFrame) -> pd.DataFrame:
    return adj.where(adj > 0)


def _full_window(adj: pd.DataFrame, lookback: int) -> pd.DataFrame:
    """True on day t when all ``lookback + 1`` closes t-L .. t are present
    and positive (the study file's "all L+1 closes in the window")."""
    if lookback < 1:
        raise ValueError("lookback must be at least 1")
    c = _positive(adj)
    return c.notna().astype(float).rolling(lookback + 1, min_periods=lookback + 1).sum() >= lookback + 1


def factor_return(bars: LotteryBars, lookback: int) -> pd.DataFrame:
    """Total return over the last L sessions: ``close_t / close_{t-L} - 1``."""
    c = _positive(bars.adj_close)
    return (c / c.shift(lookback) - 1.0).where(_full_window(bars.adj_close, lookback))


def factor_volatility(bars: LotteryBars, lookback: int) -> pd.DataFrame:
    """Sample standard deviation (ddof 1) of the L daily log returns ending on
    day t. A degenerate (near-zero) deviation is NaN, not a score."""
    if lookback < 2:
        raise ValueError("volatility needs at least 2 returns")
    c = _positive(bars.adj_close)
    lr = np.log(c / c.shift(1)).replace([np.inf, -np.inf], np.nan)
    sd = lr.rolling(lookback, min_periods=lookback).std(ddof=1)
    return sd.where(sd >= _DEGENERATE_STD).where(_full_window(bars.adj_close, lookback))


def factor_max_daily_return(bars: LotteryBars, lookback: int) -> pd.DataFrame:
    """Largest simple daily return among the L returns ending on day t."""
    c = _positive(bars.adj_close)
    r = c / c.shift(1) - 1.0
    return r.rolling(lookback, min_periods=lookback).max().where(_full_window(bars.adj_close, lookback))


def factor_high_proximity(bars: LotteryBars, lookback: int) -> pd.DataFrame:
    """Close over the highest close of the last L sessions (t-L+1 .. t); at
    most 1, and 1 on a new L-session high."""
    c = _positive(bars.adj_close)
    return (c / c.rolling(lookback, min_periods=lookback).max()).where(_full_window(bars.adj_close, lookback))


def factor_trend_gap(bars: LotteryBars, lookback: int) -> pd.DataFrame:
    """Close over the mean close of the last L sessions (t-L+1 .. t), minus 1."""
    c = _positive(bars.adj_close)
    return (c / c.rolling(lookback, min_periods=lookback).mean() - 1.0).where(_full_window(bars.adj_close, lookback))


def factor_dollar_volume(bars: LotteryBars, lookback: int) -> pd.DataFrame:
    """Median daily dollar volume over the last L sessions, from as-traded
    closes times volume. A day with a missing as-traded close or volume is
    missing (never zero), so the name is not scored that day; a reported
    volume of 0 is a real zero. The adjusted-close window rule applies too,
    so every factor ranks the same eligible names."""
    adj = bars.adj_close
    raw = bars.raw_close.reindex(index=adj.index, columns=adj.columns)
    vol = bars.volume.reindex(index=adj.index, columns=adj.columns)
    dv = raw.where(raw > 0) * vol.where(vol >= 0)
    med = dv.rolling(lookback, min_periods=lookback).median()
    return med.where(_full_window(adj, lookback))


#: Factor name to function. Looked up at call time, so tests can swap one in.
FACTORS: Dict[str, Callable[[LotteryBars, int], pd.DataFrame]] = {
    "return": factor_return,
    "volatility": factor_volatility,
    "max_daily_return": factor_max_daily_return,
    "high_proximity": factor_high_proximity,
    "trend_gap": factor_trend_gap,
    "dollar_volume": factor_dollar_volume,
}


# ---------------------------------------------------------------------------
# Schedules (no returns)
# ---------------------------------------------------------------------------

def rebalance_signal_days(calendar: pd.DatetimeIndex, first_universe: pd.Timestamp,
                          lookback: int, hold: int) -> List[pd.Timestamp]:
    """Every ``hold`` sessions from the first rebalance: the first session on
    or after ``first_universe`` at which the calendar holds ``lookback + 1``
    sessions (index ``>= lookback``)."""
    if hold < 1:
        raise ValueError("hold must be at least 1")
    cal = pd.DatetimeIndex(sorted(pd.DatetimeIndex(calendar).unique()))
    if cal.empty:
        return []
    first = int(cal.searchsorted(pd.Timestamp(first_universe), side="left"))
    anchor = max(first, int(lookback))
    return [pd.Timestamp(d) for d in cal[anchor::hold]]


def _score_frames(bars: LotteryBars, strategies: Sequence[LotteryStrategy]) -> Dict[Tuple[str, int], pd.DataFrame]:
    frames: Dict[Tuple[str, int], pd.DataFrame] = {}
    for s in strategies:
        key = (s.factor, s.lookback)
        if key not in frames:
            if s.factor not in FACTORS:
                raise ValueError(f"unknown factor {s.factor!r}")
            frames[key] = FACTORS[s.factor](bars, s.lookback)
    return frames


def lottery_schedules(
    bars: LotteryBars,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    strategies: Optional[Sequence[LotteryStrategy]] = None,
    exec_lag: int = 1,
) -> Dict[str, Any]:
    """Each strategy's schedule: at each signal day the top N of the latest
    universe by ``direction * factor``, equal weight, whole book replaced.

    Returns ``{"schedules": {id: schedule}, "log": {id: [...]}}``; each log
    row is one signal day (universe size, names ranked, names held). Fewer
    ranked names than N holds every ranked name; none holds cash.
    """
    strategies = list(strategies) if strategies is not None else draw_strategies()
    cal = pd.DatetimeIndex(bars.adj_close.index)
    first_universe = min((pd.Timestamp(d) for d in universe), default=None)
    schedules: Dict[str, Schedule] = {}
    logs: Dict[str, List[Dict[str, Any]]] = {}
    if first_universe is None:
        return {"schedules": {s.id: {} for s in strategies}, "log": {s.id: [] for s in strategies}}
    frames = _score_frames(bars, strategies)
    for strat in strategies:
        scores = frames[(strat.factor, strat.lookback)]
        cols = set(map(str, scores.columns))
        signals = rebalance_signal_days(cal, first_universe, strat.lookback, strat.hold)
        fills = fill_days(cal, signals, exec_lag)
        sched: Schedule = {}
        log: List[Dict[str, Any]] = []
        for s in signals:
            if s not in fills:
                continue
            members = universe_asof(universe, s) or ()
            # direction +1 holds the highest values, -1 the lowest.
            ranked = rank_members(float(strat.direction) * scores.loc[s], [m for m in members if m in cols])
            held = sorted(ranked[: min(strat.top_n, len(ranked))])
            sched[fills[s]] = _equal_weights(held)
            log.append({"signal_day": s.strftime("%Y-%m-%d"), "universe": len(members),
                        "ranked": len(ranked), "held": len(held)})
        schedules[strat.id] = sched
        logs[strat.id] = log
    return {"schedules": schedules, "log": logs}


def membership_summary(schedules: Mapping[str, Schedule], logs: Mapping[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    """Membership counts and name turnover per strategy, from names alone."""
    out: Dict[str, Any] = {}
    for sid, sched in schedules.items():
        row = dict(name_turnover(sched))
        log = logs.get(sid) or []
        ranked = [r["ranked"] for r in log]
        row.update({
            "signals": len(log),
            "first_signal_day": log[0]["signal_day"] if log else None,
            "min_ranked": int(min(ranked)) if ranked else None,
            "max_ranked": int(max(ranked)) if ranked else None,
        })
        out[sid] = row
    return out


# ---------------------------------------------------------------------------
# Books
# ---------------------------------------------------------------------------

def build_lottery_books(
    bars: LotteryBars,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    cost_model: Any,
    *,
    strategies: Optional[Sequence[LotteryStrategy]] = None,
    sleeve_cash: float = 5_000.0,
    exec_lag: int = 1,
    trade_prices: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """Every strategy's book plus ``equal_weight`` (the shared control, the
    e_t baseline), all net of costs. Costs price each trade at the as-traded
    close (``trade_prices``, default ``bars.raw_close``).

    ``common_start`` is the session after the latest first fill among the
    strategies and the control: the full window over which the 20 values
    are comparable, with every arm already invested.
    """
    strategies = list(strategies) if strategies is not None else draw_strategies()
    closes = bars.adj_close
    cal = pd.DatetimeIndex(closes.index)
    tp = trade_prices if trade_prices is not None else bars.raw_close
    sch = lottery_schedules(bars, universe, strategies, exec_lag)
    books: Dict[str, BookResult] = {}
    for strat in strategies:
        books[strat.id] = simulate_book(strat.id, closes, from_first_holding(sch["schedules"][strat.id]),
                                        cost_model, sleeve_cash, tp)
    books["equal_weight"] = simulate_book("equal_weight", closes, equal_weight_schedule(cal, universe, exec_lag),
                                          cost_model, sleeve_cash, tp)
    starts = {k: b.start for k, b in books.items()}
    common = None
    if not any(v is None for v in starts.values()):
        # The session after the latest first fill: on its fill day an arm
        # earns nothing yet and pays its buy-in, so every strategy and the
        # control are invested from here (as L5/L6, batch review #7).
        later = cal[cal > max(starts.values())]
        common = pd.Timestamp(later[0]) if len(later) else None
    return {"books": books, "starts": starts, "common_start": common, "log": sch["log"],
            "schedules": sch["schedules"], "strategies": strategies,
            "control_sleeve_id": EQUAL_WEIGHT_SLEEVE_ID}


# ---------------------------------------------------------------------------
# Statistics and the null distribution
# ---------------------------------------------------------------------------

#: The statistics the distribution reports, per strategy and per window.
DISTRIBUTION_STATS: Tuple[str, ...] = (
    "sharpe", "cagr", "max_drawdown", "mean_turnover_per_fill", "total_cost",
    "e_t_mean_annualized", "e_t_sharpe",
)


def _slice(series: pd.Series, start: Optional[pd.Timestamp], end: Optional[pd.Timestamp]) -> pd.Series:
    s = series.dropna()
    return s.loc[pd.Timestamp(start) if start is not None else None:pd.Timestamp(end) if end is not None else None]


def window_stats(book: BookResult, control: BookResult, start: Optional[pd.Timestamp],
                 end: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """One strategy over ``start`` .. ``end``, on the days both it and the
    control have a net return: net Sharpe, CAGR, max drawdown, turnover per
    fill, total cost, and e_t = strategy - control (annualized mean, Sharpe).
    ``None`` for anything not measurable (too few days, a constant series)."""
    from validation.lab_stats import annualized_sharpe, max_drawdown

    frame = pd.concat([_slice(book.returns, start, end).rename("r"),
                       _slice(control.returns, start, end).rename("c")], axis=1, join="inner").dropna()
    r, c = frame["r"], frame["c"]
    e = r - c
    years = len(r) / lab_books.TRADING_DAYS_PER_YEAR
    growth = float((1.0 + r).prod()) if len(r) else float("nan")
    cagr = growth ** (1.0 / years) - 1.0 if years > 0 and growth > 0 else None
    turnover = book.turnover
    if len(r):
        turnover = turnover.loc[r.index[0]:r.index[-1]]
    else:
        turnover = turnover.iloc[0:0]
    return {
        "days": int(len(r)),
        "start": str(r.index[0].date()) if len(r) else None,
        "end": str(r.index[-1].date()) if len(r) else None,
        "sharpe": annualized_sharpe(r),
        "cagr": cagr,
        "max_drawdown": max_drawdown(r),
        "mean_turnover_per_fill": float(turnover.mean()) if len(turnover) else None,
        "total_cost": float(book.costs.loc[r.index].sum()) if len(r) else None,
        "e_t_mean_annualized": float(e.mean() * lab_books.TRADING_DAYS_PER_YEAR) if len(e) else None,
        "e_t_sharpe": annualized_sharpe(e),
    }


def _finite(v: Any) -> bool:
    return v is not None and isinstance(v, (int, float, np.floating, np.integer)) and math.isfinite(float(v))


def lottery_distribution(
    books: Mapping[str, BookResult],
    control: BookResult,
    start: Optional[pd.Timestamp],
    end: Optional[pd.Timestamp] = None,
    *,
    gate: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """The null distribution over one window.

    For each statistic in ``DISTRIBUTION_STATS``: every strategy's value, the
    number that were measurable, their median and their 90th percentile
    (numpy's default linear interpolation, Hyndman and Fan type 7: with 20
    values it lies one tenth of the way from the 18th to the 19th smallest, so
    a value above it beats at least 18 of the 20). A strategy with no
    measurable value is left out of that statistic and counted, never filled.

    ``gate`` maps strategy ids to their harness verdicts for this window; the
    count that pass is reported only when it is given.
    """
    rows = {sid: window_stats(b, control, start, end) for sid, b in books.items()}
    stats: Dict[str, Any] = {}
    for name in DISTRIBUTION_STATS:
        values = {sid: row[name] for sid, row in rows.items()}
        good = [float(v) for v in values.values() if _finite(v)]
        stats[name] = {
            "values": values,
            "n": len(good),
            "unavailable": len(values) - len(good),
            "median": float(np.median(good)) if good else None,
            "p90": float(np.percentile(good, 90)) if good else None,
        }
    # The window's real last day, not the one asked for: when the bars stop
    # before ``end`` the window is shorter, and guard B's end check must see it
    # (batch review #9). None when no strategy had a day in the window.
    ends = [row.get("end") for row in rows.values() if row.get("end")]
    out: Dict[str, Any] = {
        "start": str(pd.Timestamp(start).date()) if start is not None else None,
        "end": max(ends) if ends else None,
        "requested_end": str(pd.Timestamp(end).date()) if end is not None else None,
        "strategies": rows,
        "statistics": stats,
        # The study's one reported statistic (guard B's bar), for this window.
        "p90_e_t_mean_annualized": stats["e_t_mean_annualized"]["p90"],
    }
    if gate is None:
        out["gate"] = None
    else:
        verdicts = {sid: gate.get(sid) for sid in books}
        out["gate"] = {
            "passed": int(sum(1 for g in verdicts.values() if isinstance(g, Mapping) and g.get("deployable") is True)),
            "failed": int(sum(1 for g in verdicts.values()
                              if isinstance(g, Mapping) and "error" not in g and g.get("deployable") is not True)),
            "did_not_run": int(sum(1 for g in verdicts.values() if not isinstance(g, Mapping) or "error" in g)),
            "basis": lab_stats.LAB_GATE_BASIS,
        }
    return out


# ---------------------------------------------------------------------------
# Wave 2's lottery guard (lab_README.md, 2026-12-08 amendment (c); registered 2026-12-17)
# ---------------------------------------------------------------------------
# L9's registered 20-strategy table above is unchanged and still serves L1 to L8.
# For L11 to L13 guard B compares the group's alpha against equal weight with the
# 90th percentile of at least 200 seeded random strategies' alpha against the same
# book over the same window. The table is L9's grammar and generator with a new
# fixed seed, drawn once and never redrawn or extended; it is registered here, with
# its code, before any wave-2 read exists.

#: The registered wave-2 seed: L9's pattern (date plus a two-digit counter),
#: fixed on 2026-12-17 before any wave-2 data existed.
WAVE2_SEED: int = 2026121601
#: The registered number of strategies in wave 2's table (never fewer).
WAVE2_N_STRATEGIES: int = 200


def draw_wave2_strategies() -> List[LotteryStrategy]:
    """Wave 2's registered table: :func:`draw_strategies` with ``WAVE2_SEED``
    and ``WAVE2_N_STRATEGIES`` (ids ``R01`` to ``R200``, repeats skipped). A
    test pins it by hash."""
    return draw_strategies(WAVE2_SEED, WAVE2_N_STRATEGIES)


def alpha_vs_equal_weight(book: BookResult, control: BookResult, start: Optional[pd.Timestamp],
                          end: Optional[pd.Timestamp] = None) -> Optional[float]:
    """One strategy's annualized alpha against the equal-weight book over
    ``start`` .. ``end`` (``lab_price_books.beta_alpha`` on their common finite
    days); ``None`` when it is not measurable (too few days, a constant control)."""
    from validation.lab_price_books import beta_alpha

    frame = pd.concat([_slice(book.returns, start, end).rename("r"),
                       _slice(control.returns, start, end).rename("c")], axis=1, join="inner").dropna()
    if len(frame) < lab_stats.MIN_OBS:
        return None
    a = beta_alpha(frame["r"], frame["c"])["alpha_annualized"]
    return float(a) if _finite(a) else None


def wave2_lottery_guard(group_alpha_annualized: Optional[float], books: Mapping[str, BookResult],
                        control: BookResult, start: Optional[pd.Timestamp],
                        end: Optional[pd.Timestamp] = None, *,
                        min_strategies: int = WAVE2_N_STRATEGIES) -> Dict[str, Any]:
    """Guard B for a wave-2 group over one window.

    Every strategy in ``books`` (wave 2's table, ``min_strategies`` or more of
    them) gets its alpha against ``control`` (the shared equal-weight book). The
    guard is **measured** only if the group's alpha is finite and at least
    ``min_strategies`` of those alphas are, so the sample is never shrunk to fit
    (a shorter list is unavailable, not a weaker test). It then passes only if
    the group's alpha is strictly above the draws' 90th percentile (numpy's
    linear interpolation, as L9); the group's mid-rank among the draws is
    reported beside it. An **unavailable** guard has ``passes`` False and
    ``measurable`` False, and is never printed as a failure.
    """
    alphas = {sid: alpha_vs_equal_weight(b, control, start, end) for sid, b in books.items()}
    good = [float(v) for v in alphas.values() if _finite(v)]
    out: Dict[str, Any] = {
        "metric": "alpha_vs_equal_weight", "status": "unavailable", "measurable": False, "passes": False,
        "e_t_mean_annualized": float(group_alpha_annualized) if _finite(group_alpha_annualized) else None,
        "lottery_p90": None, "percentile_rank": None,
        "n_strategies": int(len(books)), "n_measured": int(len(good)), "min_strategies": int(min_strategies),
        "seed": WAVE2_SEED, "start": str(pd.Timestamp(start).date()) if start is not None else None,
        "end": str(pd.Timestamp(end).date()) if end is not None else None, "reason": None,
    }
    why = []
    registered = {s.id for s in draw_wave2_strategies()}
    if set(books) != registered:
        missing, extra = registered - set(books), set(books) - registered
        why.append(f"the registered table's books (ids must be exactly R01 to R{WAVE2_N_STRATEGIES}: "
                   f"{len(missing)} missing, {len(extra)} unregistered)")
    if not _finite(group_alpha_annualized):
        why.append("the group's alpha against equal weight")
    if len(good) < int(min_strategies):
        why.append(f"{min_strategies} random strategies' alpha (only {len(good)} of {len(books)} measurable)")
    if why:
        out["reason"] = "unavailable: " + " and ".join(why)
        return out
    p90 = float(np.percentile(good, 90))
    out.update({"status": "measured", "measurable": True, "lottery_p90": p90,
                "passes": bool(float(group_alpha_annualized) > p90),
                "percentile_rank": lab_stats.percentile_rank(group_alpha_annualized, good),
                "alphas": {sid: v for sid, v in alphas.items()}})
    return out
