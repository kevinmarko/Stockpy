"""Paper lab L17: last week's losers, each kept until it has recovered, against L5's rule.

The registered rule is ``docs/experiments/l17_low_turnover_reversal.md``. This module holds the
treatment's schedule, both arms' books and two exploratory measures. The control is
``validation/lab_price_books.py::l5_schedules``, L5's own function, and the ranking, universe,
timing, book size, costs and books are L5's too: only the sell rule is new.

Pure pandas/numpy plus an injected cost model: no network, no database. A signal day reads closes
up to and including that day, and universes built on or before it (a perturbation test mutates
everything later).

One weekly signal of ``patient_losers``
---------------------------------------
1. Rank the universe's names from the biggest 5-session loser up, as L5 does.
2. A held name stays while its rank is at most ``keep_frac`` (half) of the names ranked. One that
   ranks better, left the universe or cannot be ranked is sold.
3. The book has ``losers_count`` names: vacancies go to the biggest losers not held, and if more
   names stay than the book holds, the biggest losers among them stay.

**The book depends on its own past**, so it is always built from the first signal of the bars. The
backtest and the live sleeve builder call the same :func:`l17_schedules` on bars with the same start
(2005-01-01); a run started later would give another book.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

import pandas as pd

from validation.lab_books import BookResult, _equal_weights, simulate_book
from validation.lab_price_books import (
    L5Params,
    Schedule,
    _later_start,
    equal_weight_schedule,
    from_first_holding,
    l5_schedules,
    losers_count,
    random_schedule,
    weekly_loser_ranks,
)

__all__ = ["ARMS", "L17Params", "patient_selection", "l17_schedules", "holding_time", "build_l17_books"]

#: Treatment first, control second.
ARMS = ("patient_losers", "losers")


@dataclass(frozen=True)
class L17Params(L5Params):
    """L17's registered rule: L5's constants plus the sell line; fixed, not tuned."""

    #: Keep a held name while it ranks in this worst share of the ranked names (de Groot, Huij
    #: and Zhou 2012, section 4.2).
    keep_frac: float = 0.50


def patient_selection(ranked: Sequence[str], held: Iterable[str], params: L17Params = L17Params()) -> List[str]:
    """The names to hold, in rank order. ``ranked`` is biggest loser first; a held name absent
    from it (left the universe, or no full window) is sold."""
    n = len(ranked)
    size = losers_count(n, params.frac, params.min_names)
    line = int(params.keep_frac * n + 1e-9)  # rank <= half: with an odd n the middle name is sold
    held_set = set(held)
    kept = [s for s in ranked[:line] if s in held_set][:size]
    kept_set = set(kept)
    vacancies = size - len(kept)
    new = [s for s in ranked if s not in kept_set][:vacancies]
    chosen = kept_set | set(new)
    return [s for s in ranked if s in chosen]


def l17_schedules(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    params: L17Params = L17Params(),
    exec_lag: int = 1,
) -> Dict[str, Any]:
    """Both arms' weekly schedules and one log row per signal day (universe size, names ranked,
    names held by the treatment, how many of them it kept)."""
    sched: Schedule = {}
    log: List[Dict[str, Any]] = []
    held: List[str] = []
    for signal, fill, members, ranked in weekly_loser_ranks(closes, universe, params.window, exec_lag):
        before = set(held)
        held = patient_selection(ranked, held, params)
        sched[fill] = _equal_weights(sorted(held))
        log.append({"signal_day": signal.strftime("%Y-%m-%d"), "universe": len(members),
                    "ranked": len(ranked), "held": len(held), "kept": len(before & set(held))})
    return {"patient_losers": sched, "losers": l5_schedules(closes, universe, params, exec_lag)["losers"], "log": log}


def holding_time(schedule: Schedule, start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """EXPLORATORY: how many weekly fills in a row a name is held, on average: name-weeks held
    over purchases, both counted from the first fill on or after ``start``. The book already held
    at that fill counts as bought there, and a name still held at the end counts as sold there, so
    long holdings are slightly understated."""
    fills = sorted(f for f in schedule if start is None or pd.Timestamp(f) >= pd.Timestamp(start))
    name_weeks = purchases = 0
    prev: set = set()
    for f in fills:
        names = set(schedule[f])
        name_weeks += len(names)
        purchases += len(names - prev)
        prev = names
    return {"fills": len(fills), "purchases": purchases,
            "mean_weeks_held": name_weeks / purchases if purchases else None}


def build_l17_books(
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    cost_model: Any,
    *,
    sleeve_cash: float = 5_000.0,
    params: L17Params = L17Params(),
    exec_lag: int = 1,
    trade_prices: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """L17's arms, ``equal_weight`` (guard B and exploratory) and the shared random ``control``
    (exploratory), all net of costs. The comparison starts the session after the later of the two
    loser arms' first fills."""
    cal = pd.DatetimeIndex(closes.index)
    sch = l17_schedules(closes, universe, params, exec_lag)
    plans = {arm: from_first_holding(sch[arm]) for arm in ARMS}
    plans["equal_weight"] = equal_weight_schedule(cal, universe, exec_lag)
    plans["control"] = random_schedule(cal, universe, exec_lag)
    books: Dict[str, BookResult] = {
        name: simulate_book(name, closes, plan, cost_model, sleeve_cash, trade_prices)
        for name, plan in plans.items()
    }
    return {"books": books, "schedules": {arm: sch[arm] for arm in ARMS},
            "comparison_start": _later_start(*(books[a] for a in ARMS)), "log": sch["log"], "params": params}
