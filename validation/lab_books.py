"""Paper lab books: the arm rules of each lab study, run over daily bars.

Phase 1 of the paper lab (``docs/experiments/lab_README.md``). This module
turns a study's pre-registered arm rules into daily net return series that
``scripts/lab_backtest.py`` scores. Phase 2's live lab sleeves are meant to
call the same selection functions (``banded_selection``, ``top_selection``,
``random_selection``, ``managed_exposure``) at the last completed bar, so
the backtest and the paper sleeve share one code path.

Pure pandas/numpy plus an injected cost model: no network, no database.

Timing convention (no lookahead)
--------------------------------
Every arm rebalances on "the first regular-hours cycle of each month"
(``l1_momentum.md``). With daily closes only, that is modelled as:

* **Signal day s**: the last session of the month. Scores, universe
  membership, volatility and the crash filter use closes up to and
  including s.
* **Fill day f**: the next session (``exec_lag=1``), the first session of
  the new month. Trades happen at f's close.
* The new holdings earn returns from the session after f.

So a return on day t is always earned by weights decided from data at least
two closes earlier. Live fills happen during day f, a little earlier than
f's close; using f's close is the honest close-only stand-in and never uses
a price the live sleeve could not have seen.

Accounting
----------
Weights are fractions of the sleeve's net asset value (NAV). Between fills
they drift with prices (buy and hold); uninvested cash earns 0%, which is
conservative for any arm that holds cash. On a fill day the trade from the
drifted weights to the targets costs ``sum_i |dw_i| * bps_i / 10,000`` of
NAV, with ``bps_i`` from ``execution.cost_model.TieredCostModel`` for that
side and trade size, so every reported return is net of trading costs
(lab_README.md rule 3). A day's net return is ``(1 + gross)(1 - cost) - 1``.

A held name whose price is missing on a day is carried at its last price
(0% that day). A target name with no price on its fill day cannot be
bought; it is dropped from that fill and counted in ``unfillable``.
"""
from __future__ import annotations

import hashlib
import math
import random
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

__all__ = [
    "BookResult",
    "L1Params",
    "CONTROL_SLEEVE_ID",
    "month_end_signal_days",
    "fill_days",
    "momentum_12_1",
    "rank_members",
    "top_selection",
    "banded_selection",
    "control_seed",
    "random_selection",
    "pit_universe",
    "realized_vol",
    "managed_exposure",
    "simulate_book",
    "build_l1_books",
]

TRADING_DAYS_PER_YEAR: float = 252.0
#: A computed standard deviation below this is treated as degenerate
#: (CLAUDE.md degenerate-std guard; the same value as lab_stats).
_DEGENERATE_STD: float = 1e-12
#: The shared random control's sleeve id (lab_README.md rule 5).
CONTROL_SLEEVE_ID: str = "lab/control/random"
#: Names held by the random control: 20% of the 500-name universe.
CONTROL_SIZE: int = 100


# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------

def month_end_signal_days(
    calendar: pd.DatetimeIndex,
    months: Optional[Iterable[int]] = None,
    start: Optional[pd.Timestamp] = None,
) -> List[pd.Timestamp]:
    """The last session of each month in ``calendar`` (signal days).

    ``months`` keeps only those calendar months (``{3, 6, 9, 12}`` for a
    quarterly study that rebalances in January, April, July and October).
    The final month is kept only if a later session exists, so its signal
    day is a completed month end, not "today".
    """
    cal = pd.DatetimeIndex(sorted(pd.DatetimeIndex(calendar).unique()))
    if cal.empty:
        return []
    keep = set(months) if months is not None else None
    frame = pd.Series(cal, index=cal)
    last = frame.groupby([cal.year, cal.month]).max()
    out: List[pd.Timestamp] = []
    final = cal[-1]
    for (_, month), day in last.items():
        day = pd.Timestamp(day)
        if keep is not None and month not in keep:
            continue
        if day == final:  # month not yet complete
            continue
        if start is not None and day < pd.Timestamp(start):
            continue
        out.append(day)
    return out


def fill_days(
    calendar: pd.DatetimeIndex,
    signal_days: Sequence[pd.Timestamp],
    exec_lag: int = 1,
) -> Dict[pd.Timestamp, pd.Timestamp]:
    """Map each signal day to the session ``exec_lag`` sessions later.

    A signal day with no session that far ahead is left out.
    """
    if exec_lag < 1:
        raise ValueError("exec_lag must be at least 1 (a fill on the signal close would use its own close)")
    cal = pd.DatetimeIndex(sorted(pd.DatetimeIndex(calendar).unique()))
    pos = {d: i for i, d in enumerate(cal)}
    out: Dict[pd.Timestamp, pd.Timestamp] = {}
    for s in signal_days:
        s = pd.Timestamp(s)
        if s not in pos:
            raise ValueError(f"signal day {s.date()} is not a session in the calendar")
        j = pos[s] + exec_lag
        if j < len(cal):
            out[s] = cal[j]
    return out


# ---------------------------------------------------------------------------
# Scores and selection
# ---------------------------------------------------------------------------

def momentum_12_1(closes: pd.DataFrame, skip_days: int = 22, lookback_days: int = 252) -> pd.DataFrame:
    """12-1 month momentum: close ``skip_days`` ago over close ``lookback_days``
    ago, minus 1. Skipping the latest month avoids the short-term reversal
    effect (Jegadeesh and Titman 1993). Same ``22`` / ``252`` convention as
    ``scripts/refresh_validations.py::_build_xsec_momentum_adapter``.

    The value on day t uses closes at t-22 and t-252 only.
    """
    if skip_days >= lookback_days:
        raise ValueError("skip_days must be smaller than lookback_days")
    return closes.shift(skip_days) / closes.shift(lookback_days) - 1.0


def rank_members(scores: pd.Series, members: Iterable[str]) -> List[str]:
    """Universe members with a finite score, best (highest) first.

    Ties break by symbol, so the order is deterministic. A member with no
    score is left out, never given a filler value.
    """
    member_set = {str(m) for m in members}
    s = pd.Series(scores, dtype=float)
    s = s[[c for c in s.index if str(c) in member_set]]
    s = s.replace([np.inf, -np.inf], np.nan).dropna()
    if s.empty:
        return []
    frame = pd.DataFrame({"symbol": [str(c) for c in s.index], "score": s.to_numpy()})
    frame = frame.sort_values(["score", "symbol"], ascending=[False, True])
    return frame["symbol"].tolist()


def _count(frac: float, n: int) -> int:
    """Names in the top ``frac`` of ``n`` ranked names: floor, at least 1."""
    if n <= 0:
        return 0
    return max(1, int(math.floor(frac * n + 1e-9)))


def top_selection(ranked: Sequence[str], frac: float) -> List[str]:
    """The top ``frac`` of ``ranked`` (best first)."""
    if not 0.0 < frac <= 1.0:
        raise ValueError("frac must be in (0, 1]")
    return list(ranked[: _count(frac, len(ranked))])


def banded_selection(
    ranked: Sequence[str],
    held: Iterable[str],
    enter_frac: float = 0.2,
    exit_frac: float = 0.4,
) -> List[str]:
    """Buy/hold band: keep a held name while it ranks in the top
    ``exit_frac``; add names that rank in the top ``enter_frac``.

    Returns the new holding list in rank order. A held name that left the
    ranked list (left the universe or lost its score) is sold.
    """
    if not 0.0 < enter_frac <= exit_frac <= 1.0:
        raise ValueError("need 0 < enter_frac <= exit_frac <= 1")
    n = len(ranked)
    enter = set(ranked[: _count(enter_frac, n)])
    keep_zone = set(ranked[: _count(exit_frac, n)])
    held_set = {str(h) for h in held}
    chosen = enter | (held_set & keep_zone)
    return [s for s in ranked if s in chosen]


def control_seed(sleeve_id: str, day: pd.Timestamp) -> int:
    """RNG seed from only the sleeve id and the rebalance date, the same
    method as ``execution/module_sleeves.py::control_seed``."""
    stamp = pd.Timestamp(day).date().isoformat()
    digest = hashlib.sha256(f"{sleeve_id}|{stamp}".encode("utf-8")).hexdigest()
    return int(digest[:16], 16)


def random_selection(
    members: Iterable[str],
    day: pd.Timestamp,
    k: int = CONTROL_SIZE,
    sleeve_id: str = CONTROL_SLEEVE_ID,
) -> List[str]:
    """``k`` names drawn from ``members`` (sorted first, so set order cannot
    change the draw) by an RNG seeded by ``control_seed``. Drawn fresh at
    every rebalance (lab_README.md rule 5)."""
    pool = sorted({str(m) for m in members})
    if not pool or k <= 0:
        return []
    return sorted(random.Random(control_seed(sleeve_id, day)).sample(pool, min(k, len(pool))))


# ---------------------------------------------------------------------------
# Point-in-time universe
# ---------------------------------------------------------------------------

def pit_universe(
    raw_close: pd.DataFrame,
    raw_volume: pd.DataFrame,
    calendar: pd.DatetimeIndex,
    signal_days: Sequence[pd.Timestamp],
    *,
    rule: Any = None,
    exclusions: Iterable[str] = (),
    exclusions_sha256: Optional[str] = None,
    select_fn: Optional[Callable[..., Any]] = None,
    results_out: Optional[Dict[pd.Timestamp, Any]] = None,
) -> Tuple[Dict[pd.Timestamp, Tuple[str, ...]], List[Dict[str, Any]]]:
    """Rebuild the lab universe at every signal day with the phase 0 rule.

    ``raw_close`` and ``raw_volume`` are wide frames (dates by symbols) of
    **unadjusted-for-splits** closes and volumes, so the $5 price floor sees
    the price that actually traded on that day (see ``scripts/lab_backtest.py``
    for why). The window for signal day s is the last ``rule.window``
    sessions of ``calendar`` on or before s, so no later bar is read.

    ``select_fn`` defaults to ``scripts.build_lab_universe.select_universe``
    (the one function the live snapshot uses too). Returns the membership
    per signal day and one diagnostics row per day (size, candidates, drops,
    short_by). ``results_out``, when given, also receives each day's full
    ``select_fn`` result (the live lab sleeves save it as a dated snapshot);
    the return value is unchanged.
    """
    if select_fn is None or rule is None:
        from scripts.build_lab_universe import UniverseRule, select_universe

        select_fn = select_fn or select_universe
        rule = rule or UniverseRule()
    cal = pd.DatetimeIndex(sorted(pd.DatetimeIndex(calendar).unique()))
    pos = {d: i for i, d in enumerate(cal)}
    close = raw_close.reindex(cal)
    volume = raw_volume.reindex(index=cal, columns=close.columns)
    symbols = np.array([str(c).upper() for c in close.columns], dtype=object)
    cv = close.to_numpy(dtype=float)
    vv = volume.to_numpy(dtype=float)
    excluded = list(exclusions)
    membership: Dict[pd.Timestamp, Tuple[str, ...]] = {}
    diagnostics: List[Dict[str, Any]] = []
    for s in signal_days:
        s = pd.Timestamp(s)
        if s not in pos:
            raise ValueError(f"signal day {s.date()} is not a session in the calendar")
        hi = pos[s] + 1
        lo = max(0, hi - int(rule.window))
        days = [d.strftime("%Y-%m-%d") for d in cal[lo:hi]]
        block_c = cv[lo:hi]
        block_v = vv[lo:hi]
        ok = np.isfinite(block_c)
        rows_t, rows_s = np.nonzero(ok)
        bars = pd.DataFrame({
            "symbol": symbols[rows_s],
            "day": np.array(days, dtype=object)[rows_t],
            "close": block_c[rows_t, rows_s],
            "volume": np.nan_to_num(block_v[rows_t, rows_s], nan=0.0),
        })
        result = select_fn(bars, days, s.strftime("%Y-%m-%d"), rule, excluded, exclusions_sha256)
        membership[s] = tuple(result.symbols)
        if results_out is not None:
            results_out[s] = result
        diagnostics.append({
            "signal_day": s.strftime("%Y-%m-%d"),
            "size": len(result.symbols),
            "candidates": int(result.candidates),
            "dropped_coverage": int(result.dropped_coverage),
            "dropped_price": int(result.dropped_price),
            "dropped_excluded": int(result.dropped_excluded),
            "short_by": int(result.short_by),
        })
    return membership, diagnostics


# ---------------------------------------------------------------------------
# Risk management (L1 managed arm)
# ---------------------------------------------------------------------------

def realized_vol(returns: pd.Series, day: pd.Timestamp, window: int) -> Optional[float]:
    """Annualized standard deviation of ``returns`` over the ``window``
    finite days ending on ``day`` (inclusive). ``None`` with fewer days."""
    x = pd.Series(returns, dtype=float).loc[:pd.Timestamp(day)].replace([np.inf, -np.inf], np.nan).dropna()
    if len(x) < window:
        return None
    sd = float(x.iloc[-window:].std(ddof=1))
    if not math.isfinite(sd) or sd < _DEGENERATE_STD:
        return None
    return sd * math.sqrt(TRADING_DAYS_PER_YEAR)


@dataclass(frozen=True)
class L1Params:
    """L1's pre-registered constants (``docs/experiments/l1_momentum.md``).
    Fixed now and not tuned again."""

    enter_frac: float = 0.2
    exit_frac: float = 0.4
    skip_days: int = 22
    lookback_days: int = 252
    vol_target: float = 0.12
    #: Six months of sessions for the book's trailing realized volatility.
    vol_window: int = 126
    max_exposure: float = 1.0
    #: "SPY closes below its level 12 months earlier".
    crash_lookback: int = 252
    vix_threshold: float = 25.0
    crash_scale: float = 0.5
    #: A VIX print older than this many sessions counts as unknown.
    vix_max_staleness: int = 5


def _asof(series: Optional[pd.Series], day: pd.Timestamp, calendar: pd.DatetimeIndex, max_staleness: int) -> Optional[float]:
    """Last finite value of ``series`` on or before ``day``, if it is no more
    than ``max_staleness`` sessions old; otherwise ``None``."""
    if series is None or len(series) == 0:
        return None
    s = pd.Series(series, dtype=float).replace([np.inf, -np.inf], np.nan).dropna()
    s.index = pd.DatetimeIndex(s.index).normalize()
    s = s.loc[:day]
    if s.empty:
        return None
    last_day = pd.Timestamp(s.index[-1])
    gap = int(((calendar > last_day) & (calendar <= day)).sum())
    if gap > max_staleness:
        return None
    return float(s.iloc[-1])


def spy_below_year_ago(spy_close: pd.Series, day: pd.Timestamp, calendar: pd.DatetimeIndex,
                       params: L1Params = L1Params()) -> bool:
    """The crash filter's market leg: SPY's close on ``day`` below its close
    ``crash_lookback`` sessions earlier (both known). False when either is
    unknown. Only when this is True can VIX change the managed arm's
    exposure; the live builder uses it to decide whether it must wait for
    the signal day's own VIX print (``scripts/lab_sleeve_build.py``, lr019)."""
    day = pd.Timestamp(day)
    spy = pd.Series(spy_close, dtype=float).reindex(calendar).ffill()
    if day not in spy.index:
        return False
    i = spy.index.get_loc(day)
    now = spy.iloc[i]
    then = spy.iloc[i - params.crash_lookback] if i >= params.crash_lookback else np.nan
    return bool(np.isfinite(now) and np.isfinite(then) and now < then)


def managed_exposure(
    book_returns: pd.Series,
    day: pd.Timestamp,
    spy_close: pd.Series,
    vix: Optional[pd.Series],
    calendar: pd.DatetimeIndex,
    params: L1Params = L1Params(),
) -> Dict[str, Any]:
    """The managed arm's invested fraction at signal day ``day``.

    exposure = min(max_exposure, vol_target / trailing realized vol of the
    unscaled momentum book), halved when SPY closed below its close
    ``crash_lookback`` sessions earlier **and** VIX is above the threshold.
    ``spy_close`` must be SPY's as-traded close (its price level, as the
    study registers it), not the dividend-adjusted series: in that series
    the close a year back is scaled down by a year of dividends, which
    would miss months when the price is slightly below its level a year
    earlier.
    Everything is read at ``day`` or before (Barroso and Santa-Clara 2015
    scale by the strategy's own trailing volatility; Daniel and Moskowitz
    2016 show momentum crashes cluster after market falls in high-volatility
    states, which is what the filter targets).

    Returns ``{"exposure": float | None, "vol": ..., "crash": bool,
    "vix_known": bool}``; ``exposure`` is ``None`` during the volatility
    warm-up, and the arm does not trade until it is known.
    """
    day = pd.Timestamp(day)
    vol = realized_vol(book_returns, day, params.vol_window)
    out: Dict[str, Any] = {"exposure": None, "vol": vol, "crash": False, "vix_known": False, "vix": None}
    if vol is None or vol < _DEGENERATE_STD:
        return out
    exposure = min(params.max_exposure, params.vol_target / vol)
    market_down = spy_below_year_ago(spy_close, day, calendar, params)
    vix_now = _asof(vix, day, calendar, params.vix_max_staleness)
    out["vix_known"] = vix_now is not None
    out["vix"] = vix_now
    if market_down and vix_now is not None and vix_now > params.vix_threshold:
        exposure *= params.crash_scale
        out["crash"] = True
    out["exposure"] = float(exposure)
    return out


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------

@dataclass
class BookResult:
    """One arm's simulated history."""

    name: str
    #: Net daily return (after costs); NaN before the first fill.
    returns: pd.Series
    gross_returns: pd.Series
    #: Cost charged on each day, as a fraction of NAV.
    costs: pd.Series
    #: Invested fraction of NAV at each close.
    exposure: pd.Series
    #: Sum of |weight change| on each fill day.
    turnover: pd.Series
    holdings: Dict[pd.Timestamp, Tuple[str, ...]] = field(default_factory=dict)
    unfillable: int = 0
    #: Trades priced at the adjusted close because no as-traded close was
    #: available within ``COST_PRICE_FFILL_SESSIONS`` sessions.
    cost_price_fallbacks: int = 0

    @property
    def start(self) -> Optional[pd.Timestamp]:
        valid = self.returns.dropna()
        return pd.Timestamp(valid.index[0]) if not valid.empty else None

    def summary(self, start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
        """Plain numbers for the backtest report, over the days from
        ``start`` (the study's comparison window) when it is given, so every
        arm is summarized over the same period as the read."""
        from validation.lab_stats import annualized_sharpe, max_drawdown

        r = self.returns.dropna()
        turnover = self.turnover
        holdings = self.holdings
        if start is not None:
            start = pd.Timestamp(start)
            r = r.loc[start:]
            turnover = turnover.loc[start:]
            # The book held on the window's first day is the last fill on or
            # before it, so that fill counts toward the names held.
            before = [d for d in holdings if pd.Timestamp(d) <= start]
            first = max(before) if before else None
            holdings = {d: v for d, v in holdings.items()
                        if pd.Timestamp(d) >= start or (first is not None and d == first)}
        years = len(r) / TRADING_DAYS_PER_YEAR if len(r) else 0.0
        growth = float((1.0 + r).prod()) if len(r) else float("nan")
        cagr = growth ** (1.0 / years) - 1.0 if years > 0 and growth > 0 else None
        vol = float(r.std(ddof=1) * math.sqrt(TRADING_DAYS_PER_YEAR)) if len(r) > 1 else None
        names = [len(v) for v in holdings.values()]
        worst = worst_calendar_month(r)
        return {
            "name": self.name,
            "start": str(r.index[0].date()) if len(r) else None,
            "end": str(r.index[-1].date()) if len(r) else None,
            "days": int(len(r)),
            "cagr": cagr,
            "ann_vol": vol,
            "sharpe": annualized_sharpe(r),
            "max_drawdown": max_drawdown(r),
            "total_cost": float(self.costs.loc[r.index].sum()) if len(r) else 0.0,
            "mean_turnover_per_fill": float(turnover.mean()) if len(turnover) else None,
            "fills": int(len(turnover)),
            "mean_names_held": float(np.mean(names)) if names else None,
            "mean_exposure": float(self.exposure.loc[r.index].mean()) if len(r) else None,
            "unfillable": int(self.unfillable),
            "cost_price_fallbacks": int(self.cost_price_fallbacks),
            # Exploratory (L1's registered "worst month", lr045): the worst calendar
            # month's compounded net return in the window (a partial first or last
            # month counts as the days it has); None when there are no days.
            "worst_month": worst[1] if worst else None,
            "worst_month_period": worst[0] if worst else None,
        }


def worst_calendar_month(returns: pd.Series) -> Optional[Tuple[str, float]]:
    """``("YYYY-MM", compounded net return)`` of the worst calendar month of
    daily ``returns`` (NaN days dropped), or None when there is none."""
    r = pd.Series(returns, dtype=float).replace([np.inf, -np.inf], np.nan).dropna()
    if r.empty:
        return None
    idx = pd.DatetimeIndex(r.index)
    monthly = (1.0 + r).groupby([idx.year, idx.month]).prod() - 1.0
    (y, m), v = min(monthly.items(), key=lambda kv: kv[1])
    return f"{int(y):04d}-{int(m):02d}", float(v)


#: Sessions an as-traded close may be carried forward to price a trade
#: before the adjusted close is used instead (a missing bar or two, not a
#: stale price from months back).
COST_PRICE_FFILL_SESSIONS: int = 5


def _trade_bps(cost_model: Any, side: str, notional: float, price: float) -> float:
    """Cost of one trade in basis points of its value, from the cost model.

    ``price`` must be the as-traded price: the model's per-share fees (the
    FINRA TAF on sells, any per-share commission) depend on the share count,
    and a split- and dividend-adjusted price from years back is far below
    what traded, which would inflate the count many times over.

    Market cap is not passed, so ``TieredCostModel`` uses its large-cap
    spread tier; the lab universe is the 500 most liquid US names, almost
    all large caps.
    """
    if notional <= 0 or not np.isfinite(price) or price <= 0:
        return 0.0
    shares = notional / price
    return float(cost_model.calculate_cost(side, shares, price)["total_bps"])


def simulate_book(
    name: str,
    closes: pd.DataFrame,
    schedule: Mapping[pd.Timestamp, Mapping[str, float]],
    cost_model: Any,
    sleeve_cash: float = 5_000.0,
    trade_prices: Optional[pd.DataFrame] = None,
) -> BookResult:
    """Run one arm: hold ``schedule[f]`` from the close of each fill day f.

    ``closes`` are dividend-adjusted closes (so returns include dividends),
    dates by symbols. ``schedule`` maps fill days to target weights (fractions
    of NAV; their sum is the invested fraction, at most 1). See the module
    docstring for the accounting.

    ``trade_prices`` are as-traded closes (same layout) used only to price
    each trade for the cost model. A missing one is carried forward up to
    ``COST_PRICE_FFILL_SESSIONS`` sessions; past that the adjusted close is
    used and the trade is counted in ``cost_price_fallbacks``. Without
    ``trade_prices``, every trade is priced at the adjusted close (and not
    counted, since nothing was asked for).
    """
    if not schedule:
        empty = pd.Series(dtype=float)
        return BookResult(name, empty, empty, empty, empty, empty)
    cal = pd.DatetimeIndex(closes.index)
    cols = [str(c) for c in closes.columns]
    col_pos = {c: i for i, c in enumerate(cols)}
    prices = closes.to_numpy(dtype=float)
    if trade_prices is not None:
        tp_frame = trade_prices.reindex(index=cal, columns=cols)
        tp_frame = tp_frame.where(tp_frame > 0).ffill(limit=COST_PRICE_FFILL_SESSIONS)
        tp = tp_frame.to_numpy(dtype=float)
        traded_ok = np.isfinite(tp) & (tp > 0)
        cost_prices = np.where(traded_ok, tp, prices)
    else:
        traded_ok = None
        cost_prices = prices
    held_prices = pd.DataFrame(prices, index=cal).ffill().to_numpy(dtype=float)
    with np.errstate(invalid="ignore", divide="ignore"):
        rets = held_prices[1:] / held_prices[:-1] - 1.0
    rets = np.vstack([np.zeros((1, len(cols))), rets])
    rets = np.where(np.isfinite(rets), rets, 0.0)

    fills = {pd.Timestamp(k): v for k, v in schedule.items()}
    sessions = set(cal)
    unknown = [f for f in fills if f not in sessions]
    if unknown:
        raise ValueError(f"fill day {unknown[0].date()} is not a session in the closes index")

    n = len(cal)
    net = np.full(n, np.nan)
    gross = np.full(n, np.nan)
    cost_arr = np.zeros(n)
    expo = np.full(n, np.nan)
    turnover: Dict[pd.Timestamp, float] = {}
    holdings: Dict[pd.Timestamp, Tuple[str, ...]] = {}
    w = np.zeros(len(cols))
    started = False
    unfillable = 0
    fallbacks = 0
    for t in range(n):
        day = cal[t]
        g = 0.0
        if started:
            r = rets[t]
            # numpy's matmul can raise false floating-point flags on macOS (Accelerate) for finite
            # inputs. ``@`` stays, so a frozen read reproduces bit for bit; a non-finite result raises below.
            with np.errstate(over="ignore", divide="ignore", invalid="ignore", under="ignore"):
                g = float(w @ r)
            if not np.isfinite(g):
                raise ValueError(f"{name}: the book's return on {day.date()} is not finite")
            port = 1.0 + g
            if port <= 0:  # sleeve wiped out; stays at zero
                w[:] = 0.0
            else:
                w = w * (1.0 + r) / port
        c = 0.0
        if day in fills:
            target = np.zeros(len(cols))
            kept: List[str] = []
            for sym, weight in fills[day].items():
                j = col_pos.get(str(sym))
                if j is None or not np.isfinite(prices[t, j]) or prices[t, j] <= 0:
                    unfillable += 1
                    continue
                target[j] = float(weight)
                kept.append(str(sym))
            want = float(sum(float(v) for v in fills[day].values()))
            got = float(target.sum())
            if got > 0 and want > 0 and got < want:
                target *= want / got  # spread the dropped weight over the rest
            if target.sum() > 1.0 + 1e-9:
                raise ValueError(f"{name}: targets on {day.date()} sum to {target.sum():.4f} > 1")
            dw = target - w
            for j in np.nonzero(np.abs(dw) > 1e-12)[0]:
                side = "buy" if dw[j] > 0 else "sell"
                if traded_ok is not None and not traded_ok[t, j]:
                    fallbacks += 1
                c += abs(dw[j]) * _trade_bps(cost_model, side, abs(dw[j]) * sleeve_cash, cost_prices[t, j]) / 10_000.0
            turnover[day] = float(np.abs(dw).sum())
            holdings[day] = tuple(sorted(kept))
            w = target
            started = True
        if started:
            gross[t] = g
            net[t] = (1.0 + g) * (1.0 - c) - 1.0
            cost_arr[t] = c
            expo[t] = float(w.sum())
    idx = cal
    return BookResult(
        name=name,
        returns=pd.Series(net, index=idx, name=name),
        gross_returns=pd.Series(gross, index=idx, name=name),
        costs=pd.Series(cost_arr, index=idx, name=name),
        exposure=pd.Series(expo, index=idx, name=name),
        turnover=pd.Series(turnover, dtype=float, name=name).sort_index(),
        holdings=holdings,
        unfillable=unfillable,
        cost_price_fallbacks=fallbacks,
    )


def _equal_weights(names: Sequence[str], exposure: float = 1.0) -> Dict[str, float]:
    if not names:
        return {}
    w = float(exposure) / len(names)
    return {s: w for s in names}


# ---------------------------------------------------------------------------
# L1: risk-managed vs raw momentum
# ---------------------------------------------------------------------------

def build_l1_books(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    spy_close: pd.Series,
    vix: Optional[pd.Series],
    cost_model: Any,
    *,
    sleeve_cash: float = 5_000.0,
    params: L1Params = L1Params(),
    exec_lag: int = 1,
    trade_prices: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """Build L1's two arms, the shared random control, and the exploratory
    band-only book (``docs/experiments/l1_momentum.md``).

    * raw: the top 20% by 12-1 momentum, equal weight, fully invested; a
      name is sold as soon as it leaves the top 20%.
    * managed: the buy/hold band (enter top 20%, exit below top 40%), scaled
      to ``vol_target`` by the band book's own trailing 6-month volatility,
      capped at 1.0, halved by the crash filter; the rest is cash.
    * control: 100 names drawn at random from the universe each month.
    * band_only (exploratory): the band without the scaling, so the report
      can show which part did the work. It cannot change the decision.

    ``universe`` maps each signal day to its member symbols (from
    ``pit_universe``). ``spy_close`` is SPY's as-traded close, for the crash
    filter; ``trade_prices`` are as-traded closes for the cost model. The comparison window starts on the managed arm's
    first fill (after its 6-month volatility warm-up); the report trims every
    arm to that window.
    """
    cal = pd.DatetimeIndex(closes.index)
    signals = sorted(pd.Timestamp(s) for s in universe)
    fills = fill_days(cal, signals, exec_lag)
    scores = momentum_12_1(closes, params.skip_days, params.lookback_days)
    score_cols = set(map(str, scores.columns))

    raw_sched: Dict[pd.Timestamp, Dict[str, float]] = {}
    band_sched: Dict[pd.Timestamp, Dict[str, float]] = {}
    band_names: Dict[pd.Timestamp, List[str]] = {}
    ctrl_sched: Dict[pd.Timestamp, Dict[str, float]] = {}
    held: List[str] = []
    for s in signals:
        if s not in fills:
            continue
        members = [m for m in universe[s] if m in score_cols]
        ranked = rank_members(scores.loc[s], members)
        f = fills[s]
        raw_sched[f] = _equal_weights(top_selection(ranked, params.enter_frac)) if ranked else {}
        held = banded_selection(ranked, held, params.enter_frac, params.exit_frac) if ranked else []
        band_names[s] = list(held)
        band_sched[f] = _equal_weights(held)
        ctrl_sched[f] = _equal_weights(random_selection(universe[s], s))

    band_book = simulate_book("band_only", closes, band_sched, cost_model, sleeve_cash, trade_prices)

    managed_sched: Dict[pd.Timestamp, Dict[str, float]] = {}
    exposure_log: List[Dict[str, Any]] = []
    for s in signals:
        if s not in fills:
            continue
        info = managed_exposure(band_book.gross_returns, s, spy_close, vix, cal, params)
        exposure_log.append({
            "signal_day": s.strftime("%Y-%m-%d"),
            "exposure": info["exposure"],
            "book_vol": info["vol"],
            "crash_filter": info["crash"],
            "vix_known": info["vix_known"],
        })
        if info["exposure"] is None:
            continue  # volatility warm-up: the arm has not started
        managed_sched[fills[s]] = _equal_weights(band_names[s], info["exposure"])

    books = {
        "raw": simulate_book("raw", closes, raw_sched, cost_model, sleeve_cash, trade_prices),
        "managed": simulate_book("managed", closes, managed_sched, cost_model, sleeve_cash, trade_prices),
        "control": simulate_book("control", closes, ctrl_sched, cost_model, sleeve_cash, trade_prices),
        "band_only": band_book,
    }
    known = [e for e in exposure_log if e["exposure"] is not None]
    return {
        "books": books,
        # Each arm's fill-day target weights, the input simulate_book ran on.
        # The live lab sleeves (scripts/lab_sleeve_build.py) trade these.
        "schedules": {"raw": raw_sched, "managed": managed_sched, "control": ctrl_sched},
        "comparison_start": books["managed"].start,
        "exposure_log": exposure_log,
        "crash_filter_months": int(sum(1 for e in known if e["crash_filter"])),
        "vix_unknown_months": int(sum(1 for e in known if not e["vix_known"])),
        "params": params,
    }
