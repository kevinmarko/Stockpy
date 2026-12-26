"""One declarative recipe for a paper-lab group that ranks stocks once a quarter.

A group built on it needs a registered study file, a score (one function call per signal day)
and one :class:`Recipe`. Wave 5 (L18 to L20, registered 2026-12-26) is the first to use it. L1 to
L17 keep their own modules: their reads are frozen, and moving them here could only change them.

The recipe, the same for every group on it:

* signal at the last session of each quarter, among that day's universe members, traded at the
  next session's close;
* the score ranks names, highest first (a score whose best end is the low one is negated by its
  own module), ties by symbol, within each sector peer group or across the whole pool;
* the treatment enters a group's top 20% and keeps a held name while it is in the top 40%
  (``lab_value.group_banded_selection``), equal weight, fully invested;
* the control, ``ranked_pool``, holds every name ranked that day at equal weight on the same
  fills, so the comparison is about the ranking and not about which names could be measured;
* coverage first: a year is usable when at every signal in it at least half of the eligible
  members were ranked. The window starts at the first year from which every year is usable, and
  the group STOPs before any return when that leaves too few years or too few ranked names.

Point in time: a score sees only what its module allows on the signal day, and the holdings
band depends on earlier signals only. No function here computes a return except
:func:`build_recipe_books`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from validation import lab_value
from validation.lab_books import BookResult, _equal_weights, fill_days, rank_members, simulate_book
from validation.lab_price_books import (
    Schedule,
    _later_start,
    equal_weight_schedule,
    from_first_holding,
    random_schedule,
)

__all__ = ["POOL", "Recipe", "Scorer", "recipe_schedules", "recipe_coverage", "build_recipe_books"]

#: The control arm of every recipe group.
POOL = "ranked_pool"
#: The one peer group of a recipe that does not rank within sectors.
_ALL = "all"

#: ``scorer(members, signal_day, groups)`` -> one row per member, indexed by symbol: ``score``
#: (higher is better, NaN unless ``status`` is ``"ok"``), ``status``, and any flag or side column
#: its recipe names.
Scorer = Callable[[Sequence[str], pd.Timestamp, Mapping[str, Sequence[str]]], pd.DataFrame]


@dataclass(frozen=True)
class Recipe:
    """One group's registered constants. Fixed in its study file; never tuned."""

    #: The treatment arm's name.
    treatment: str
    #: The scorer's statuses, in check order; counted at every signal.
    statuses: Tuple[str, ...]
    #: The window never starts before January 1 of this year ...
    floor_year: int
    #: ... and the group stops when fewer calendar years than this are left.
    min_years: int
    #: Rank within ``sector_peer_groups`` (a name with no group is not ranked), or across the pool.
    by_sector: bool = True
    #: Sector labels never ranked and left out of the coverage denominator.
    exclude_sectors: Tuple[str, ...] = ()
    #: Boolean columns of the scorer, counted among the ranked names.
    flags: Tuple[str, ...] = ()
    #: Extra score columns, each built as its own exploratory book on the same pool and band.
    sides: Tuple[str, ...] = ()
    months: Tuple[int, ...] = lab_value.REBALANCE_MONTHS
    enter_frac: float = 0.2
    exit_frac: float = 0.4
    usable_share: float = 0.5
    min_ranked_median: int = 25


def _peer_groups(members: Sequence[str], sector_of: Mapping[str, Any]) -> Dict[str, List[str]]:
    from signals.sector_quality_rank import sector_peer_groups

    return sector_peer_groups({m: sector_of.get(m) for m in members})


def recipe_schedules(recipe: Recipe, calendar: pd.DatetimeIndex, universe: Mapping[pd.Timestamp, Sequence[str]],
                     scorer: Scorer, sector_of: Optional[Mapping[str, Any]] = None, *,
                     exec_lag: int = 1) -> Dict[str, Any]:
    """Every arm's fill-day targets and one log row per signal. ``universe`` is the shared monthly
    one; only its ``recipe.months`` signals are used. The holdings band runs from the first
    signal, before any window is applied. Computes no return."""
    sector_of = sector_of or {}
    excluded = set(recipe.exclude_sectors)
    signals = sorted(pd.Timestamp(d) for d in universe if pd.Timestamp(d).month in recipe.months)
    fills = fill_days(calendar, signals, exec_lag)
    columns = {recipe.treatment: "score", **{s: s for s in recipe.sides}}
    schedules: Dict[str, Schedule] = {arm: {} for arm in (*columns, POOL)}
    held: Dict[str, List[str]] = {arm: [] for arm in columns}
    log: List[Dict[str, Any]] = []
    for s in signals:
        if s not in fills:
            continue
        members = [str(m) for m in universe[s]]
        eligible = [m for m in members if str(sector_of.get(m)) not in excluded] if excluded else members
        groups = _peer_groups(eligible, sector_of) if recipe.by_sector else {_ALL: eligible}
        scored = scorer(eligible, s, groups)
        ok = scored.index[scored["status"] == "ok"]
        ranked = {arm: {g: rank_members(scored.loc[ok, col], ms) for g, ms in groups.items()}
                  for arm, col in columns.items()}
        pool = sorted({m for v in ranked[recipe.treatment].values() for m in v})
        fill = fills[s]
        for arm in columns:
            held[arm] = lab_value.group_banded_selection(ranked[arm], held[arm], recipe.enter_frac, recipe.exit_frac)
            schedules[arm][fill] = _equal_weights(held[arm])
        schedules[POOL][fill] = _equal_weights(pool)
        counts = scored["status"].value_counts()
        log.append({
            "signal_day": s.strftime("%Y-%m-%d"),
            "members": len(members),
            "eligible": len(eligible),
            **{f"status_{st}": int(counts.get(st, 0)) for st in recipe.statuses},
            "ranked": len(pool),
            "groups": int(sum(1 for v in ranked[recipe.treatment].values() if v)),
            f"held_{recipe.treatment}": len(held[recipe.treatment]),
            **{f"ranked_{f}": int(scored.loc[pool, f].astype(bool).sum()) for f in recipe.flags},
        })
    return {"schedules": schedules, "log": log}


def recipe_coverage(recipe: Recipe, log: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The coverage table by year and the STOP verdict (the ``stop`` block of
    ``scripts/lab_backtest.py::wave3_stop_problems``), from the schedule log's counts alone."""
    by_year: List[Dict[str, Any]] = []
    frame = pd.DataFrame(list(log))
    if len(frame):
        frame["year"] = pd.to_datetime(frame["signal_day"]).dt.year
        frame["share"] = frame["ranked"] / frame["eligible"].replace(0, np.nan)
        for year, g in frame.groupby("year"):
            low = float(g["share"].min(skipna=False))
            by_year.append({
                "year": int(year), "signals": int(len(g)), "eligible_mean": float(g["eligible"].mean()),
                "ranked_mean": float(g["ranked"].mean()),
                "min_ranked_share": low if np.isfinite(low) else None,
                "usable": bool(np.isfinite(low) and low >= recipe.usable_share),
            })
    window: List[int] = []
    for row in reversed(by_year):  # the longest run of usable, consecutive years that ends with the last one
        if not row["usable"] or row["year"] < recipe.floor_year or (window and row["year"] != window[0] - 1):
            break
        window.insert(0, row["year"])
    ranked = [int(r["ranked"]) for r in log if int(str(r["signal_day"])[:4]) in set(window)]
    median = float(np.median(ranked)) if ranked else None
    reasons: List[str] = []
    if len(window) < recipe.min_years:
        reasons.append(f"{len(window)} usable years up to the last one, fewer than {recipe.min_years}")
    if median is None:
        reasons.append("no usable quarter, so no median ranked count")
    elif median < recipe.min_ranked_median:
        reasons.append(f"{median:g} names ranked in the median quarter of the window, "
                       f"fewer than {recipe.min_ranked_median}")
    return {
        "by_year": by_year,
        "by_signal": [dict(r) for r in log],
        "stop": {
            "triggered": bool(reasons), "reasons": reasons,
            "window_start": f"{window[0]}-01-01" if window else None,
            "window_years": len(window), "median_ranked": median,
            "thresholds": {"usable_share": recipe.usable_share, "min_years": recipe.min_years,
                           "min_ranked_median": recipe.min_ranked_median, "floor_year": recipe.floor_year},
        },
    }


def build_recipe_books(recipe: Recipe, closes: pd.DataFrame, universe: Mapping[pd.Timestamp, Sequence[str]],
                       schedules: Mapping[str, Schedule], cost_model: Any, window_start: Any, *,
                       sleeve_cash: float = 5_000.0, trade_prices: Optional[pd.DataFrame] = None,
                       exec_lag: int = 1) -> Dict[str, Any]:
    """The arms, any side books, ``equal_weight`` (guard B and exploratory) and the shared random
    ``control``, net of costs. The recipe's own books take no fill before ``window_start``; the two
    shared monthly books use the whole history. The comparison starts the session after the
    later of the two arms' first fills that hold a name."""
    start = pd.Timestamp(window_start)
    cal = pd.DatetimeIndex(closes.index)
    own = {arm: from_first_holding({f: w for f, w in sch.items() if pd.Timestamp(f) >= start})
           for arm, sch in schedules.items()}
    plans = {**own, "equal_weight": equal_weight_schedule(cal, universe, exec_lag),
             "control": random_schedule(cal, universe, exec_lag)}
    books: Dict[str, BookResult] = {
        name: simulate_book(name, closes, plan, cost_model, sleeve_cash, trade_prices)
        for name, plan in plans.items()
    }
    return {"books": books, "schedules": own,
            "comparison_start": _later_start(books[recipe.treatment], books[POOL])}
