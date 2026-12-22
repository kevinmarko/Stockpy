"""Study L15 of the paper lab, the earnings cycle's late phase
(``docs/experiments/l15_earnings_cycle.md``). Backtest only.

At each weekly signal both arms draw on one eligible pool: members of the
latest monthly universe with at least 4 usable reports dated from 400 calendar
days before the signal day up to the day before it. ``always_in`` (control)
holds every eligible name; ``skip_late`` (treatment) leaves out the names in
the late phase, ``31 <= n <= 46``, where n is the signal session's calendar
index minus that of D, the last session on or before the last usable report's
date. With fewer than 100 eligible names outside the late phase, ``skip_late``
holds every eligible name that week. ``left_out`` is the exploratory book of
the names ``skip_late`` leaves out (none at a floor week).

Events are L13's rows without its split cutoff (:func:`usable_reports`): no
EPS value is read here. Only report dates strictly before a signal session
are used, and the schedules read no price (only the calendar), so nothing
dated on or after a signal can change its target.

A name whose last usable report is older than the first session of the
calendar has no D, so n cannot be measured: it stays eligible, is not treated
as late, and is counted in the log (``no_report_session``).

Pure pandas/numpy plus an injected cost model: no network, no database.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from validation import lab_announcement, lab_events
from validation.lab_books import BookResult, _equal_weights, fill_days, simulate_book
from validation.lab_price_books import (
    Schedule,
    _later_start,
    equal_weight_schedule,
    from_first_holding,
    random_schedule,
    universe_asof,
    week_end_signal_days,
)

__all__ = [
    "L15Params",
    "ARMS",
    "usable_reports",
    "l15_schedules",
    "build_l15_books",
    "l15_coverage",
]

#: (treatment, control)
ARMS: Tuple[str, str] = ("skip_late", "always_in")


@dataclass(frozen=True)
class L15Params:
    """L15's registered rule (``l15_earnings_cycle.md``); fixed, not tuned."""

    #: The late phase: late_first <= n <= late_last, D itself being 0.
    late_first: int = 31
    late_last: int = 46
    #: Fewest eligible names outside the late phase for ``skip_late`` to skip.
    floor_names: int = 100
    #: Fewest usable reports in the lookback for a name to be eligible.
    min_reports: int = 4
    #: Calendar days before the signal day the lookback starts (inclusive).
    lookback_days: int = 400
    #: A window year needs this mean share of universe members eligible.
    coverage_threshold: float = 0.8
    #: The backtest never starts before 1 January of this year.
    floor_year: int = 2005
    #: Fewer years than this: the read does not run (STOP).
    min_years: float = 10.0


def usable_reports(rows: Any, *, as_of: Optional[pd.Timestamp] = None) -> pd.DataFrame:
    """L13's usable rows (:func:`lab_announcement.usable_announcements`)
    without its split cutoff. ``as_of`` is the data end."""
    return lab_announcement.usable_announcements(rows, as_of=as_of).usable


# ---------------------------------------------------------------------------
# The weekly state (no prices)
# ---------------------------------------------------------------------------

def _days(values: Any) -> np.ndarray:
    """Dates as whole days since the epoch."""
    return np.asarray(pd.DatetimeIndex(values).to_numpy(dtype="datetime64[D]")).astype(np.int64)


def _reports_before(report_days: np.ndarray, signal_days: np.ndarray) -> np.ndarray:
    """How many of a name's sorted report days are strictly before each signal day."""
    return np.searchsorted(report_days, signal_days, side="left")


def _report_days_by_symbol(events: Optional[pd.DataFrame]) -> Dict[str, np.ndarray]:
    """Each symbol's distinct report days, sorted."""
    if events is None or len(events) == 0:
        return {}
    frame = pd.DataFrame({"symbol": events["symbol"].astype(str).to_numpy(),
                          "date": pd.to_datetime(events["event_date"], errors="coerce").to_numpy()})
    frame = frame.dropna(subset=["date"])
    if frame.empty:
        return {}
    days = _days(frame["date"])
    return {str(s): np.unique(days[idx]) for s, idx in frame.groupby("symbol", sort=False).indices.items()}


def _weekly_state(events: Optional[pd.DataFrame], calendar: pd.DatetimeIndex,
                  universe: Mapping[pd.Timestamp, Sequence[str]], params: L15Params,
                  start: Optional[pd.Timestamp], exec_lag: int) -> List[Dict[str, Any]]:
    """One row per weekly signal: its fill day, the member count and the
    eligible, late and held names. ``start`` keeps the signals whose fill day
    is on or after it."""
    cal = pd.DatetimeIndex(sorted(pd.DatetimeIndex(calendar).unique()))
    first_universe = min((pd.Timestamp(d) for d in universe), default=None)
    if first_universe is None or cal.empty:
        return []
    signals = week_end_signal_days(cal, start=first_universe)
    fills = fill_days(cal, signals, exec_lag)
    signals = [s for s in signals if s in fills and (start is None or fills[s] >= pd.Timestamp(start))]
    if not signals:
        return []
    members = [universe_asof(universe, s) or () for s in signals]
    names = sorted({str(m) for group in members for m in group})
    column = {s: j for j, s in enumerate(names)}

    sig_days = _days(signals)
    sig_pos = cal.get_indexer(pd.DatetimeIndex(signals))
    cal_days = _days(cal)
    eligible = np.zeros((len(signals), len(names)), dtype=bool)
    late = np.zeros_like(eligible)
    no_session = np.zeros_like(eligible)
    reports = _report_days_by_symbol(events)
    for symbol, j in column.items():
        days = reports.get(symbol)
        if days is None:
            continue
        hi = _reports_before(days, sig_days)
        lo = np.searchsorted(days, sig_days - params.lookback_days, side="left")
        ok = hi - lo >= params.min_reports
        if not ok.any():
            continue
        last = days[np.maximum(hi - 1, 0)]
        d_pos = np.searchsorted(cal_days, last, side="right") - 1
        n = sig_pos - d_pos
        eligible[:, j] = ok
        no_session[:, j] = ok & (d_pos < 0)
        late[:, j] = ok & (d_pos >= 0) & (n >= params.late_first) & (n <= params.late_last)

    out: List[Dict[str, Any]] = []
    for i, s in enumerate(signals):
        row = np.zeros(len(names), dtype=bool)
        row[[column[str(m)] for m in members[i]]] = True
        el = np.nonzero(eligible[i] & row)[0]
        is_late = late[i, el]
        floor = bool(len(el)) and int((~is_late).sum()) < params.floor_names
        skip = el if floor else el[~is_late]
        left = el[:0] if floor else el[is_late]
        out.append({
            "signal": s,
            "fill": fills[s],
            "universe": int(row.sum()),
            "eligible": [names[j] for j in el],
            "held": [names[j] for j in skip],
            "left": [names[j] for j in left],
            "late": int(is_late.sum()),
            "floor": floor,
            "no_report_session": int(no_session[i, el].sum()),
        })
    return out


def _log_row(r: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "signal_day": r["signal"].strftime("%Y-%m-%d"),
        "fill_day": r["fill"].strftime("%Y-%m-%d"),
        "universe": r["universe"],
        "eligible": len(r["eligible"]),
        "late": r["late"],
        "left_out": len(r["left"]),
        "held_skip_late": len(r["held"]),
        "floor": r["floor"],
        "no_report_session": r["no_report_session"],
    }


# ---------------------------------------------------------------------------
# Schedules and books
# ---------------------------------------------------------------------------

def l15_schedules(
    events: Optional[pd.DataFrame],
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    params: L15Params = L15Params(),
    start: Optional[pd.Timestamp] = None,
    exec_lag: int = 1,
) -> Dict[str, Any]:
    """The weekly schedules (fill day -> equal weights) of ``always_in``,
    ``skip_late`` and ``left_out``, with one ``log`` row per signal.

    ``events`` are usable reports (:func:`usable_reports`); only ``symbol``
    and ``event_date`` are read. Only ``closes``' index is read (the trading
    calendar). ``start`` keeps the fills on or after it. An empty target is a
    fill into cash. No return is computed."""
    state = _weekly_state(events, pd.DatetimeIndex(closes.index), universe, params, start, exec_lag)
    return {
        "always_in": {r["fill"]: _equal_weights(r["eligible"]) for r in state},
        "skip_late": {r["fill"]: _equal_weights(r["held"]) for r in state},
        "left_out": {r["fill"]: _equal_weights(r["left"]) for r in state},
        "log": [_log_row(r) for r in state],
    }


def build_l15_books(
    events: Optional[pd.DataFrame],
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    cost_model: Any,
    *,
    sleeve_cash: float = 5_000.0,
    params: L15Params = L15Params(),
    exec_lag: int = 1,
    trade_prices: Optional[pd.DataFrame] = None,
    start: Optional[pd.Timestamp] = None,
) -> Dict[str, Any]:
    """L15's books, all net of costs: ``skip_late`` (treatment), ``always_in``
    (control), ``left_out`` (exploratory), ``equal_weight`` and the shared
    random ``control``.

    ``start`` is the registered window start: the three L15 books take no fill
    before it (reports before it still count). The comparison starts the
    session after the later of the two arms' first non-empty fills."""
    cal = pd.DatetimeIndex(closes.index)
    sch = l15_schedules(events, closes, universe, params, start, exec_lag)
    shared: Dict[str, Schedule] = {
        "equal_weight": equal_weight_schedule(cal, universe, exec_lag) if len(cal) else {},
        "control": random_schedule(cal, universe, exec_lag) if len(cal) else {},
    }
    schedules = {arm: sch[arm] for arm in ("always_in", "skip_late", "left_out")}
    books: Dict[str, BookResult] = {
        name: simulate_book(name, closes, from_first_holding(s), cost_model, sleeve_cash, trade_prices)
        for name, s in schedules.items()
    }
    for name, s in shared.items():
        books[name] = simulate_book(name, closes, s, cost_model, sleeve_cash, trade_prices)
    return {
        "books": books,
        "schedules": schedules,
        "comparison_start": _later_start(books["skip_late"], books["always_in"]),
        "log": sch["log"],
        "params": params,
    }


# ---------------------------------------------------------------------------
# The coverage pass
# ---------------------------------------------------------------------------

def _spread(values: Sequence[int]) -> Dict[str, Any]:
    if not values:
        return {"min": None, "median": None, "max": None}
    return {"min": int(min(values)), "median": float(np.median(values)), "max": int(max(values))}


def l15_coverage(
    events: Optional[pd.DataFrame],
    closes: pd.DataFrame,
    universe: Mapping[pd.Timestamp, Sequence[str]],
    params: L15Params = L15Params(),
    *,
    end: Optional[pd.Timestamp] = None,
    exec_lag: int = 1,
) -> Dict[str, Any]:
    """The coverage pass: counts, shares and dates only, no return.

    ``weekly`` has one row per signal (with ``share`` = eligible / universe
    members). ``by_year`` is each calendar year's mean weekly share (of the
    signal days; the final, partial year counts like any other, as in L13).
    The window starts on 1 January of the first year, not before
    ``floor_year``, from which every year's mean reaches
    ``coverage_threshold``; ``years`` runs from there to ``end`` (default: the
    last session). ``stop`` is True with no start or fewer than ``min_years``.
    ``left_out`` and ``weeks_at_floor`` are over every signal, their
    ``..._in_window`` twins over the signals filled on or after the start."""
    cal = pd.DatetimeIndex(closes.index)
    state = _weekly_state(events, cal, universe, params, None, exec_lag)
    weekly: List[Dict[str, Any]] = []
    for r in state:
        row = _log_row(r)
        row["share"] = row["eligible"] / row["universe"] if row["universe"] else None
        weekly.append(row)

    shares: Dict[int, List[float]] = {}
    for r, row in zip(state, weekly):
        if row["share"] is not None:
            shares.setdefault(r["signal"].year, []).append(row["share"])
    by_year = [{"year": y, "weeks": len(v), "coverage": round(float(np.mean(v)), 12),
                "min_share": float(min(v))} for y, v in sorted(shares.items())]

    if end is None and len(cal):
        end = cal.max()
    window = lab_events.window_start(
        by_year, end=end,
        params=lab_events.L7Params(coverage_threshold=params.coverage_threshold,
                                   floor_year=params.floor_year,
                                   min_paper_years=params.min_years))
    start = window["start_date"]
    stop = not window["paper"]
    if start is None:
        reason: Optional[str] = (f"no year from {params.floor_year} on after which every year has a mean "
                                 f"eligible share of at least {params.coverage_threshold:.0%}")
    elif stop:
        reason = f"the window has {window['years']:.2f} years, fewer than {params.min_years:g}"
    else:
        reason = None
    inside = [row for row in weekly if start is not None and row["fill_day"] >= start]
    return {
        "weekly": weekly,
        "by_year": by_year,
        "window": {"start_date": start, "years": window["years"],
                   "end": pd.Timestamp(end).strftime("%Y-%m-%d") if end is not None else None},
        "stop": stop,
        "stop_reason": reason,
        "weekly_signals": len(weekly),
        "weekly_signals_in_window": len(inside),
        "left_out": _spread([w["left_out"] for w in weekly]),
        "left_out_in_window": _spread([w["left_out"] for w in inside]),
        "weeks_at_floor": sum(1 for w in weekly if w["floor"]),
        "weeks_at_floor_in_window": sum(1 for w in inside if w["floor"]),
    }
