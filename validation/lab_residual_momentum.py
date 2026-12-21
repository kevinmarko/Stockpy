"""Paper lab L12: residual (market-adjusted) 12-1 momentum against L1's raw rule.

The registered rule is ``docs/experiments/l12_residual_momentum.md`` (and its
dated note of 2026-12-21, which fixes the choices the file leaves open). This
module holds the score, the two arms' schedules and their books. The books,
costs and timing are ``validation/lab_books.py``'s, reused unchanged, and the
control arm is L1's ``raw`` rule built from the same adapter path
(``momentum_12_1`` -> ``rank_members`` -> ``top_selection`` -> ``simulate_book``).

Pure pandas/numpy plus an injected cost model: no network, no database. The
score reads closes up to and including each signal day and nothing later
(a perturbation test mutates every later bar and checks the past is
bit-identical).

The score, at a signal close s (the last session of a month)
------------------------------------------------------------
1. Monthly returns of the name (r) and of SPY (m) from month-end adjusted
   closes, over the 36 months ending with the month that ends at s. A name
   needs at least 30 months where both are finite, or it is not ranked.
2. OLS ``r = alpha + beta * m`` over those months; residuals
   ``eps = r - alpha - beta * m``.
3. ``score = sum(eps over the 11 months before the latest month) / std(eps)``,
   the std over every month used with ``ddof=1``. At least 9 of the 11 window
   months must be present. A std below 1e-12 is not a score (NaN, never 0).

The latest month is in the regression (it is already known at the close) but
not in the sum, matching the 12-1 skip.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

from validation.lab_books import (
    _DEGENERATE_STD,
    BookResult,
    L1Params,
    _equal_weights,
    fill_days,
    momentum_12_1,
    rank_members,
    simulate_book,
    top_selection,
)
from validation.lab_price_books import (
    Schedule,
    _later_start,
    equal_weight_schedule,
    from_first_holding,
    random_schedule,
)

__all__ = [
    "L12Params",
    "month_end_days",
    "residual_momentum_scores",
    "l12_schedules",
    "book_overlap",
    "worst_months",
    "build_l12_books",
]


@dataclass(frozen=True)
class L12Params:
    """L12's registered rule (``l12_residual_momentum.md``); fixed, not tuned."""

    #: Months of returns in the regression, ending with the latest completed month.
    window_months: int = 36
    #: Fewest months where the name's and SPY's returns are both finite.
    min_months: int = 30
    #: Latest months left out of the sum (the 12-1 skip); they stay in the fit.
    skip_months: int = 1
    #: Months summed (the 12-1 window).
    sum_months: int = 11
    #: Fewest of the summed months that must be present.
    min_sum_months: int = 9
    #: The top fifth is held; a name leaves as soon as it is out of the top fifth.
    frac: float = 0.20
    #: The market return the residual removes.
    benchmark: str = "SPY"

    def __post_init__(self) -> None:
        if self.skip_months + self.sum_months > self.window_months:
            raise ValueError("skip_months + sum_months must fit in window_months")
        if not 0 < self.min_sum_months <= self.sum_months:
            raise ValueError("min_sum_months must be in 1..sum_months")
        if not 2 < self.min_months <= self.window_months:
            raise ValueError("min_months must be in 3..window_months")
        if not 0.0 < self.frac <= 1.0:
            raise ValueError("frac must be in (0, 1]")


def month_end_days(calendar: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """The last session of every calendar month in ``calendar``, sorted.
    Unlike ``lab_books.month_end_signal_days`` it keeps the final month: the
    score at a signal day reads only month ends on or before that day."""
    cal = pd.DatetimeIndex(sorted(pd.DatetimeIndex(calendar).unique()))
    if cal.empty:
        return cal
    last = pd.Series(cal, index=cal).groupby([cal.year, cal.month]).max()
    return pd.DatetimeIndex(sorted(pd.Timestamp(d) for d in last.to_numpy()))


def _monthly_returns(closes: pd.DataFrame, ends: pd.DatetimeIndex) -> pd.DataFrame:
    """Month-end to month-end returns, NaN where either close is missing or not
    positive (never a carried price, never a filler)."""
    m = closes.where(closes > 0).reindex(ends)
    with np.errstate(invalid="ignore", divide="ignore"):
        r = m / m.shift(1) - 1.0
    return r.replace([np.inf, -np.inf], np.nan)


def residual_momentum_scores(
    closes: pd.DataFrame,
    signal_days: Sequence[pd.Timestamp],
    params: L12Params = L12Params(),
) -> pd.DataFrame:
    """The residual score for every name at each signal day (rows ``signal_days``).

    ``closes`` are dividend-adjusted closes (dates by symbols) and must hold the
    benchmark column. Each ``signal_day`` must be the last session of its month.
    A name that cannot be scored is NaN: too few months, too few window months,
    or a degenerate residual or benchmark spread. Only closes on or before each
    signal day are read.
    """
    if params.benchmark not in closes.columns:
        raise ValueError(f"the benchmark {params.benchmark!r} is not in closes; the residual needs its returns")
    ends = month_end_days(pd.DatetimeIndex(closes.index))
    pos = {pd.Timestamp(d): i for i, d in enumerate(ends)}
    r_all = _monthly_returns(closes, ends)
    spy_col = list(map(str, r_all.columns)).index(str(params.benchmark))
    rv = r_all.to_numpy(dtype=float)
    mv = rv[:, spy_col]
    n_names = rv.shape[1]
    w = params.window_months
    out = np.full((len(signal_days), n_names), np.nan)
    sum_lo = w - params.skip_months - params.sum_months
    sum_hi = w - params.skip_months
    for row, s in enumerate(signal_days):
        k = pos.get(pd.Timestamp(s))
        if k is None:
            raise ValueError(f"signal day {pd.Timestamp(s).date()} is not the last session of a month")
        idx = np.arange(k - w + 1, k + 1)
        present = idx >= 0
        x = np.full((w, n_names), np.nan)
        m = np.full(w, np.nan)
        x[present] = rv[idx[present]]
        m[present] = mv[idx[present]]
        fin = np.isfinite(x) & np.isfinite(m)[:, None]
        n = fin.sum(axis=0).astype(float)
        with np.errstate(invalid="ignore", divide="ignore"):
            mc = np.where(fin, m[:, None], 0.0)
            xc = np.where(fin, x, 0.0)
            mean_m = mc.sum(axis=0) / n
            mean_r = xc.sum(axis=0) / n
            dm = np.where(fin, m[:, None] - mean_m, 0.0)
            dr = np.where(fin, x - mean_r, 0.0)
            sxx = (dm * dm).sum(axis=0)
            beta = (dm * dr).sum(axis=0) / sxx
            # r - alpha - beta*m, with alpha = mean_r - beta*mean_m.
            eps = np.where(fin, dr - beta * dm, 0.0)
            mean_eps = eps.sum(axis=0) / n
            ce = np.where(fin, eps - mean_eps, 0.0)
            std = np.sqrt((ce * ce).sum(axis=0) / (n - 1.0))
            bench_std = np.sqrt(sxx / (n - 1.0))
            window_n = fin[sum_lo:sum_hi].sum(axis=0)
            total = eps[sum_lo:sum_hi].sum(axis=0)
            score = total / std
        ok = (
            (n >= params.min_months)
            & (window_n >= params.min_sum_months)
            & np.isfinite(std) & (std >= _DEGENERATE_STD)
            & np.isfinite(bench_std) & (bench_std >= _DEGENERATE_STD)
            & np.isfinite(score)
        )
        out[row] = np.where(ok, score, np.nan)
    return pd.DataFrame(out, index=pd.DatetimeIndex([pd.Timestamp(s) for s in signal_days]),
                        columns=closes.columns)


def l12_schedules(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    params: L12Params = L12Params(),
    exec_lag: int = 1,
) -> Dict[str, Any]:
    """Both arms' schedules: each month the top ``frac`` of the universe's
    ranked names, equal weight, fully invested, the whole book replaced (a name
    is sold as soon as it leaves the top fifth).

    ``residual`` ranks on the residual score, ``raw`` on L1's 12-1 return with
    L1's own parameters (``L1Params``): the one difference is the score. Each arm
    ranks the names it can score, so a name without 30 months of history is
    ranked by raw but not by residual. Returns ``{"residual", "raw", "log"}``;
    the log has one row per signal day. No returns are computed here.
    """
    cal = pd.DatetimeIndex(closes.index)
    signals = sorted(pd.Timestamp(s) for s in universe)
    fills = fill_days(cal, signals, exec_lag)
    usable = [s for s in signals if s in fills]
    l1 = L1Params()
    res_scores = residual_momentum_scores(closes, usable, params)
    raw_scores = momentum_12_1(closes, l1.skip_days, l1.lookback_days)
    res_cols = set(map(str, res_scores.columns))
    raw_cols = set(map(str, raw_scores.columns))
    res_sched: Schedule = {}
    raw_sched: Schedule = {}
    log: List[Dict[str, Any]] = []
    for s in usable:
        res_ranked = rank_members(res_scores.loc[s], [m for m in universe[s] if m in res_cols])
        raw_ranked = rank_members(raw_scores.loc[s], [m for m in universe[s] if m in raw_cols])
        res_held = top_selection(res_ranked, params.frac) if res_ranked else []
        raw_held = top_selection(raw_ranked, l1.enter_frac) if raw_ranked else []
        res_sched[fills[s]] = _equal_weights(sorted(res_held))
        raw_sched[fills[s]] = _equal_weights(sorted(raw_held))
        log.append({"signal_day": s.strftime("%Y-%m-%d"), "universe": len(universe[s]),
                    "ranked_residual": len(res_ranked), "held_residual": len(res_held),
                    "ranked_raw": len(raw_ranked), "held_raw": len(raw_held)})
    return {"residual": res_sched, "raw": raw_sched, "log": log}


def book_overlap(a: Schedule, b: Schedule, start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """Share of ``a``'s names also held in ``b`` at each fill both hold names
    on (from ``start``), from the names alone: ``|A & B| / |A|``, plus the
    mean Jaccard overlap. ``None`` values when no fill qualifies."""
    shares: List[float] = []
    jaccards: List[float] = []
    for f in sorted(set(a) & set(b)):
        if start is not None and pd.Timestamp(f) < pd.Timestamp(start):
            continue
        sa, sb = set(a[f]), set(b[f])
        if not sa or not sb:
            continue
        shares.append(len(sa & sb) / len(sa))
        jaccards.append(len(sa & sb) / len(sa | sb))
    return {
        "fills": len(shares),
        "mean_share_of_first_in_second": float(np.mean(shares)) if shares else None,
        "mean_jaccard": float(np.mean(jaccards)) if jaccards else None,
    }


def worst_months(base: pd.Series, other: pd.Series, k: int = 5,
                 start: Optional[pd.Timestamp] = None) -> List[Dict[str, Any]]:
    """The ``k`` worst calendar months of ``base`` (compounded net return, from
    ``start``) with ``other``'s compounded return in the same months. L12's
    exploratory "worst five months of the raw arm" read."""
    frame = pd.concat([pd.Series(base, dtype=float).rename("base"),
                       pd.Series(other, dtype=float).rename("other")], axis=1, join="inner")
    frame = frame.replace([np.inf, -np.inf], np.nan).dropna()
    if start is not None:
        frame = frame.loc[pd.Timestamp(start):]
    if frame.empty:
        return []
    idx = pd.DatetimeIndex(frame.index)
    monthly = (1.0 + frame).groupby([idx.year, idx.month]).prod() - 1.0
    worst = monthly.sort_values("base", kind="mergesort").head(k)
    return [{"month": f"{int(y):04d}-{int(m):02d}", "base": float(b), "other": float(o)}
            for (y, m), b, o in zip(worst.index, worst["base"], worst["other"])]


def build_l12_books(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    cost_model: Any,
    *,
    sleeve_cash: float = 5_000.0,
    params: L12Params = L12Params(),
    exec_lag: int = 1,
    trade_prices: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """L12's arms: ``residual`` (treatment), ``raw`` (L1's rule, the control),
    ``equal_weight`` and the shared random ``control`` (both exploratory), all
    net of costs. The comparison starts the session after the later of the two
    arms' first fills, so d_t is never read while one arm is still in cash."""
    cal = pd.DatetimeIndex(closes.index)
    sch = l12_schedules(closes, universe, params, exec_lag)
    books: Dict[str, BookResult] = {
        "residual": simulate_book("residual", closes, from_first_holding(sch["residual"]), cost_model,
                                  sleeve_cash, trade_prices),
        "raw": simulate_book("raw", closes, from_first_holding(sch["raw"]), cost_model,
                             sleeve_cash, trade_prices),
        "equal_weight": simulate_book("equal_weight", closes, equal_weight_schedule(cal, universe, exec_lag),
                                      cost_model, sleeve_cash, trade_prices),
        "control": simulate_book("control", closes, random_schedule(cal, universe, exec_lag),
                                 cost_model, sleeve_cash, trade_prices),
    }
    return {
        "books": books,
        "schedules": {"residual": sch["residual"], "raw": sch["raw"]},
        "comparison_start": _later_start(books["residual"], books["raw"]),
        "log": sch["log"],
        "params": params,
    }
