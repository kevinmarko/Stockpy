"""Paper lab L14: sector-adjusted short-term reversal against the raw loser rule.

The registered rule is ``docs/experiments/l14_residual_reversal.md``. Backtest
only. This module holds the two arms' schedules, their books and the
coverage-only pass. The calendar, the 5-session return, the loser count, the
books, costs and timing are ``validation/lab_price_books.py``'s and
``validation/lab_books.py``'s, reused unchanged, and the peer groups are
``signals/sector_quality_rank.py::sector_peer_groups``.

Pure pandas/numpy plus an injected cost model: no network, no database. A
signal day reads closes up to and including that day, and universes built on or
before it (a perturbation test mutates everything later).

One weekly signal
-----------------
1. **Pool**: members of the latest monthly universe that have a sector label
   and all 6 closes of the 5-session window.
2. **Peer groups** of the pool, computed afresh: sectors with at least 5 names,
   thin sectors pooled together. Names in a thin pool that still holds fewer
   than 5 names are ranked by **neither** arm.
3. Both arms rank that one set of names, biggest loser first, ties by symbol:
   ``raw_losers`` on the 5-session return, ``sector_losers`` on the return minus
   the equal-weight mean return of its peer group (itself included).
4. Each arm holds ``losers_count`` names, equal weight, whole book replaced.

The sector map is today's, applied to all of history (the study file's stated
approximation).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

from validation.lab_books import BookResult, _equal_weights, fill_days, rank_members, simulate_book
from validation.lab_price_books import (
    Schedule,
    _later_start,
    equal_weight_schedule,
    from_first_holding,
    losers_count,
    name_turnover,
    random_schedule,
    short_term_return,
    universe_asof,
    week_end_signal_days,
)

__all__ = [
    "ARMS",
    "L14Params",
    "l14_schedules",
    "l14_coverage",
    "build_l14_books",
]

#: Treatment first, control second.
ARMS = ("sector_losers", "raw_losers")


@dataclass(frozen=True)
class L14Params:
    """L14's registered rule (``l14_residual_reversal.md``); fixed, not tuned."""

    #: Sessions in the reversal window.
    window: int = 5
    #: The bottom tenth of the ranked names is held.
    frac: float = 0.10
    #: At least this many names are held.
    min_names: int = 50
    #: STOP: a full calendar year qualifies when its median weekly pool is at
    #: least this many names.
    stop_min_names: int = 250
    #: STOP: with fewer qualifying years than this, the read does not run.
    stop_min_years: int = 10


def _largest_sector_share(held: Sequence[str], sector_by_ticker: Mapping[str, Any]) -> Optional[float]:
    """Share of a book's names in its most common sector (the name's own sector
    label, not the pooled thin group); ``None`` for an empty book."""
    if not held:
        return None
    counts = Counter(str(sector_by_ticker[m]) for m in held)
    return max(counts.values()) / len(held)


def l14_schedules(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    sector_by_ticker: Mapping[str, Any],
    params: L14Params = L14Params(),
    exec_lag: int = 1,
    start: Optional[pd.Timestamp] = None,
) -> Dict[str, Any]:
    """Both arms' weekly schedules. ``start`` keeps the signals whose fill day is
    on or after it (closes and universes before it are still read).

    Returns ``{"sector_losers", "raw_losers", "log"}``. The log has one row per
    weekly signal day that has a fill: universe size, pool size, names ranked
    (the pool less a too-small thin group), names held and each book's
    largest-sector share. No returns are reported.
    """
    # Lazy, as the other lab modules do: importing ``signals`` loads the registry.
    from signals.sector_quality_rank import _has_sector_label, sector_peer_groups

    out: Dict[str, Any] = {"sector_losers": {}, "raw_losers": {}, "log": []}
    first_universe = min((pd.Timestamp(d) for d in universe), default=None)
    if first_universe is None or closes.empty:
        return out
    cal = pd.DatetimeIndex(closes.index)
    signals = week_end_signal_days(cal, start=first_universe)
    fills = fill_days(cal, signals, exec_lag)
    scores = short_term_return(closes, params.window)
    scores.columns = [str(c) for c in scores.columns]
    labelled = {str(t) for t, label in sector_by_ticker.items() if _has_sector_label(label)}
    for s in signals:
        if s not in fills or (start is not None and fills[s] < pd.Timestamp(start)):
            continue
        members = list(dict.fromkeys(str(m) for m in (universe_asof(universe, s) or ())))
        row = scores.loc[s]
        candidates = [m for m in members if m in labelled and m in row.index]
        returns = row.reindex(candidates).astype(float)
        returns = returns[np.isfinite(returns)]
        pool = list(returns.index)
        groups = sector_peer_groups({m: sector_by_ticker[m] for m in pool})
        group_of = pd.Series({m: g for g, names in groups.items() for m in names}, dtype=object)
        ranked_returns = returns[returns.index.isin(group_of.index)]
        ranked_names = list(ranked_returns.index)
        adjusted = ranked_returns - ranked_returns.groupby(group_of.reindex(ranked_names)).transform("mean")
        k = losers_count(len(ranked_names), params.frac, params.min_names)
        entry: Dict[str, Any] = {"signal_day": s.strftime("%Y-%m-%d"), "universe": len(members),
                                 "pool": len(pool), "ranked": len(ranked_names)}
        for arm, score in (("sector_losers", adjusted), ("raw_losers", ranked_returns)):
            # Biggest losers first: rank on the negated score.
            held = sorted(rank_members(-score, ranked_names)[:k])
            out[arm][fills[s]] = _equal_weights(held)
            entry[f"held_{arm}"] = len(held)
            entry[f"largest_sector_share_{arm}"] = _largest_sector_share(held, sector_by_ticker)
        out["log"].append(entry)
    return out


def _years(log: Sequence[Mapping[str, Any]], params: L14Params) -> List[Dict[str, Any]]:
    """Per calendar year: weekly signals, weeks in the year, median pool.

    A week (Monday to Sunday) belongs to the year of its Friday. A year is
    **full** when the log holds a signal for every one of its weeks, one per
    Friday of the year (52 or 53). So a first or last year the data only partly
    covers, and a year with a hole in the bars, is not full.
    """
    if not log:
        return []
    days = pd.DatetimeIndex([r["signal_day"] for r in log])
    fridays = days + pd.to_timedelta(4 - days.dayofweek, unit="D")
    frame = pd.DataFrame({"year": fridays.year, "friday": fridays,
                          "pool": [r["pool"] for r in log], "ranked": [r["ranked"] for r in log]})
    out: List[Dict[str, Any]] = []
    for year, g in frame.groupby("year"):
        expected = len(pd.date_range(f"{year}-01-01", f"{year}-12-31", freq="W-FRI"))
        weeks = int(g["friday"].nunique())
        full = weeks == expected
        median_pool = float(g["pool"].median())
        out.append({"year": int(year), "weeks": weeks, "weeks_in_year": expected, "full": full,
                    "median_pool": median_pool, "median_ranked": float(g["ranked"].median()),
                    "qualifies": bool(full and median_pool >= params.stop_min_names)})
    return out


def l14_coverage(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    sector_by_ticker: Mapping[str, Any],
    params: L14Params = L14Params(),
    exec_lag: int = 1,
    start: Optional[pd.Timestamp] = None,
) -> Dict[str, Any]:
    """The coverage-only pass: counts and shares of names, and the STOP
    decision, over the signals filled on or after ``start``. Holds no return
    and no price.

    STOP reads the **pool** (labelled, all 6 closes), before a too-small thin
    group is left unranked.
    """
    sch = l14_schedules(closes, universe, sector_by_ticker, params, exec_lag, start)
    log = sch["log"]
    years = _years(log, params)
    full_years = sum(1 for y in years if y["full"])
    qualifying = sum(1 for y in years if y["qualifies"])
    shares: Dict[str, Optional[float]] = {}
    for arm in ARMS:
        values = [r[f"largest_sector_share_{arm}"] for r in log if r[f"largest_sector_share_{arm}"] is not None]
        shares[arm] = float(np.mean(values)) if values else None
    return {
        "signals": log,
        "years": years,
        "name_turnover": {arm: name_turnover(from_first_holding(sch[arm])) for arm in ARMS},
        "mean_largest_sector_share": shares,
        "stop": {"stop": qualifying < params.stop_min_years, "full_years": full_years,
                 "qualifying_years": qualifying, "min_years": params.stop_min_years,
                 "min_names": params.stop_min_names},
        "params": asdict(params),
    }


def build_l14_books(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    sector_by_ticker: Mapping[str, Any],
    cost_model: Any,
    *,
    sleeve_cash: float = 5_000.0,
    params: L14Params = L14Params(),
    exec_lag: int = 1,
    trade_prices: Optional[pd.DataFrame] = None,
    start: Optional[pd.Timestamp] = None,
) -> Dict[str, Any]:
    """L14's arms: ``sector_losers`` (treatment), ``raw_losers`` (control),
    ``equal_weight`` and the shared random ``control`` (both exploratory), all
    net of costs. ``start`` is the registered start: the two loser arms take no
    fill before it (the shared books use the whole history). The comparison starts the session after the later of the two
    loser arms' first non-empty fills."""
    sch = l14_schedules(closes, universe, sector_by_ticker, params, exec_lag, start)
    cal = pd.DatetimeIndex([] if closes.empty else closes.index)
    shared = {} if closes.empty else universe
    schedules = {arm: sch[arm] for arm in ARMS}
    books: Dict[str, BookResult] = {
        arm: simulate_book(arm, closes, from_first_holding(schedules[arm]), cost_model, sleeve_cash, trade_prices)
        for arm in ARMS
    }
    books["equal_weight"] = simulate_book("equal_weight", closes, equal_weight_schedule(cal, shared, exec_lag),
                                          cost_model, sleeve_cash, trade_prices)
    books["control"] = simulate_book("control", closes, random_schedule(cal, shared, exec_lag),
                                     cost_model, sleeve_cash, trade_prices)
    return {
        "books": books,
        "schedules": schedules,
        "comparison_start": _later_start(books["sector_losers"], books["raw_losers"]),
        "log": sch["log"],
        "params": params,
    }
