"""Study L13 of the paper lab, announcement-return drift (an L7 replication):
the coverage-only pass (``docs/experiments/l13_announcement_return.md``).

L13 asks L7's question with a surprise measure that needs no analyst
estimate: an event's abnormal return around the report,

    EAR = (adjusted-close return of the stock from the close of D-2 to the
           close of D+1) - (SPY's return over the same window),

where D is the event's session. Signal at the close of D+1, trade at the close
of D+2, returns from D+3; 60-session hold. ``all_reporters_ear`` (control)
buys every event; ``top_ear`` (treatment) only events with EAR > 0 and EAR at
or above the 80th percentile of the EARs of every event whose signal session
D+1 is within the 63 sessions up to and including its own.

This module reuses L7's event plumbing (``validation/lab_events.py``): the
usable-event rules (without the two estimate rules), coverage by year, the
80% window rule, the split check and its cutoffs, the holding intervals.

Phase 1 (this file as first written): the coverage pass. It classifies the
events, measures coverage, sets the window and counts each arm's scheduled
cash days. It computes EARs only to know which events ``top_ear`` would hold
(its cash-day count needs that); no EAR, rank, threshold or return leaves
this module through :func:`l13_coverage` (counts only). How each rule is read
is fixed in the study file's dated note of 2026-12-21, written before any L13
data was read:

* **Usable rows**: L7's rules in L7's order, minus ``null_estimate`` and
  ``filled_estimate`` (L13 needs only an ``event_date`` and a non-null
  ``eps_actual``). The split check and its cutoffs apply as in L7.
* **Session D**: the last session on or before ``event_date`` (L7's
  ``session``); D-2 / D+1 / D+2 are calendar positions around it.
* **Prices**: the lab's dividend-adjusted closes (the returns series) for the
  stock and for SPY, as they stand on each session; a missing or non-positive
  close at D-2 or D+1 (no carry) means no EAR, and the event is out of both
  arms (``no_ear_price``).
* **Membership**: the latest monthly rebuild on or before ``event_date``.
* **Window**: the events with an EAR whose signal session is within the 63
  sessions ending with this event's signal session (itself and same-day
  signals included), numpy's linear quantile, as L7.
* **Cash days**: a session from the comparison start to the last bar on which
  an arm holds nothing after the previous close (its return that day is 0%),
  from the scheduled holding intervals.

Phase 2 (the books, after the coverage note of 2026-12-21, later): :func:`l13_schedules`
gives both arms' schedules for ``scripts/lab_backtest.py --study l13``;
:func:`l7_overlap` and :func:`subset_schedule` serve the exploratory overlap with
L7's top_surprise events and the books of the events where L7 and L13 disagree.

Pure pandas/numpy: no network, no database.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from validation import lab_events

__all__ = [
    "L13_DROP_REASONS",
    "EAR_STATUSES",
    "ARMS",
    "L13Params",
    "usable_announcements",
    "estimate_rows_kept",
    "event_ears",
    "top_ear_flags",
    "l13_intervals",
    "comparison_start",
    "cash_days",
    "l13_window",
    "l13_coverage",
    "l13_schedules",
    "event_keys",
    "l7_overlap",
    "subset_schedule",
]

#: L7's drop reasons without the two estimate rules L13 does not apply.
L13_DROP_REASONS: Tuple[str, ...] = tuple(r for r in lab_events.DROP_REASONS
                                          if r not in ("null_estimate", "filled_estimate"))
#: Event statuses in the build, tested in this order; ``ok`` events are in both
#: arms' candidate set. ``no_entry_session`` events have an EAR (they are in the
#: trailing window of later signals) but no session to enter on.
EAR_STATUSES: Tuple[str, ...] = ("not_member", "no_ear_price", "no_entry_session", "ok")
#: (treatment, control)
ARMS: Tuple[str, str] = ("top_ear", "all_reporters_ear")


@dataclass(frozen=True)
class L13Params:
    """L13's constants (``docs/experiments/l13_announcement_return.md``,
    "Arms" and "Timing"). Registered; not tuned."""

    #: EAR starts at the close of D - pre_sessions.
    pre_sessions: int = 2
    #: EAR ends, and the signal is taken, at the close of D + signal_sessions.
    signal_sessions: int = 1
    #: The trade is at the close of D + entry_sessions.
    entry_sessions: int = 2
    #: Sessions an entry is held.
    hold_sessions: int = 60
    #: top_ear: EAR > 0 and EAR at or above this quantile of the window.
    top_quantile: float = 0.8
    #: The trailing window, in sessions, ending on (and including) the signal session.
    window_sessions: int = 63
    #: L7's registered backtest start (l7_earnings_drift.md, dated note of
    #: 2026-11-27). L13 uses it unless its own coverage pass finds a later start.
    l7_study_start: str = "2005-01-01"
    #: The benchmark subtracted from the stock's return.
    benchmark: str = "SPY"


# ---------------------------------------------------------------------------
# Usable events
# ---------------------------------------------------------------------------

def usable_announcements(rows: Any, *, as_of: Optional[pd.Timestamp] = None,
                         params: lab_events.L7Params = lab_events.L7Params()) -> lab_events.EventSet:
    """L7's usable-event rules without the estimate rules (``event_date`` and
    a non-null ``eps_actual`` suffice). Split cutoffs are applied by the caller
    with :func:`lab_events.apply_split_cutoffs`, as for L7."""
    return lab_events.usable_events(rows, as_of=as_of, params=params, require_estimate=False)


def estimate_rows_kept(event_set: lab_events.EventSet) -> List[Dict[str, Any]]:
    """Per event year: usable L13 events that L7's estimate rules would have
    dropped (a null estimate; a filled-in estimate). Counts only."""
    u = event_set.usable
    if u.empty:
        return []
    null_est = u["eps_estimated"].isna()
    filled = lab_events.filled_estimate_mask(u) & ~null_est
    years = u["event_date"].dt.year
    out: List[Dict[str, Any]] = []
    for y in sorted({int(v) for v in years.dropna()}):
        m = years == y
        out.append({"year": y, "usable": int(m.sum()), "null_estimate": int((null_est & m).sum()),
                    "filled_estimate": int((filled & m).sum())})
    return out


# ---------------------------------------------------------------------------
# EAR, the trailing window and the arms
# ---------------------------------------------------------------------------

def event_ears(events: pd.DataFrame, adj_close: pd.DataFrame, calendar: pd.DatetimeIndex,
               universe: Mapping[pd.Timestamp, Sequence[str]],
               params: L13Params = L13Params()) -> pd.DataFrame:
    """Each usable event's sessions, EAR and status.

    ``events`` are usable events (after the split cutoffs). ``adj_close`` holds
    dividend-adjusted closes (the stock columns and ``params.benchmark``) on
    ``calendar``. Columns added: ``session`` (D, the last session on or before
    ``event_date``), ``pre`` (D-2), ``signal`` (D+1), ``entry`` (D+2), ``ear``
    and ``status`` (the first of :data:`EAR_STATUSES` that applies). Every
    value of a row uses closes up to its own signal session only.
    """
    cal = pd.DatetimeIndex(calendar)
    extra = ["session", "pre", "signal", "entry", "ear", "status"]
    if events is None or events.empty:
        cols = list(events.columns) if events is not None else list(lab_events.EVENT_COLUMNS)
        return pd.DataFrame(columns=cols + extra)
    ev = events.reset_index(drop=True).copy()
    n = len(cal)
    days = np.array(sorted(pd.Timestamp(d) for d in universe), dtype="datetime64[ns]")
    member_sets = [frozenset(str(m) for m in universe[pd.Timestamp(d)]) for d in days]
    ed = ev["event_date"].to_numpy(dtype="datetime64[ns]")
    ui = np.searchsorted(days, ed, side="right") - 1
    member = np.array([i >= 0 and s in member_sets[i] for s, i in zip(ev["symbol"].astype(str), ui)], dtype=bool)
    session = np.searchsorted(cal.to_numpy(dtype="datetime64[ns]"), ed, side="right") - 1
    pre = session - params.pre_sessions
    signal = session + params.signal_sessions
    entry = session + params.entry_sessions
    frame = adj_close.reindex(cal)
    col_pos = {str(c): j for j, c in enumerate(frame.columns)}
    pv = frame.to_numpy(dtype=float) if len(frame.columns) else np.empty((n, 0))
    pv = np.where(np.isfinite(pv) & (pv > 0), pv, np.nan)
    bj = col_pos.get(params.benchmark)
    j = np.array([col_pos.get(s, -1) for s in ev["symbol"].astype(str)], dtype=np.int64)
    ok_idx = (j >= 0) & (bj is not None) & (session >= 0) & (pre >= 0) & (signal < n)
    ear = np.full(len(ev), np.nan)
    if ok_idx.any() and bj is not None:
        a, b, jj = pre[ok_idx], signal[ok_idx], j[ok_idx]
        with np.errstate(invalid="ignore", divide="ignore"):
            stock = pv[b, jj] / pv[a, jj] - 1.0
            bench = pv[b, bj] / pv[a, bj] - 1.0
        ear[ok_idx] = stock - bench
    ear = np.where(np.isfinite(ear), ear, np.nan)
    status = np.where(~member, "not_member",
                      np.where(np.isnan(ear), "no_ear_price",
                               np.where(entry >= n, "no_entry_session", "ok")))
    ev["session"] = session
    ev["pre"] = pre
    ev["signal"] = signal
    ev["entry"] = entry
    ev["ear"] = ear
    ev["status"] = status
    return ev


def top_ear_flags(ev: pd.DataFrame, params: L13Params = L13Params()) -> pd.Series:
    """True where an event meets top_ear's rule: EAR > 0 and EAR at or above
    the ``top_quantile`` quantile of every EAR (member events with an EAR,
    entered or not) whose signal session is within the ``window_sessions``
    sessions up to and including the event's own. Only reactions complete by
    the event's own signal close are used. L7's thresholding code
    (:func:`lab_events.top_surprise_flags`) on the signal sessions."""
    if ev is None or ev.empty:
        return pd.Series(dtype=bool)
    pool = ev[ev["status"].isin(("no_entry_session", "ok"))]
    if pool.empty:
        return pd.Series(False, index=ev.index, dtype=bool)
    frame = pd.DataFrame({"session": pool["signal"].astype(np.int64), "surprise": pool["ear"].astype(float)},
                         index=pool.index)
    bp = lab_events.L7BookParams(hold_sessions=params.hold_sessions, top_quantile=params.top_quantile,
                                 window_sessions=params.window_sessions)
    flags = lab_events.top_surprise_flags(frame, bp)
    return flags.reindex(ev.index, fill_value=False).astype(bool)


def l13_intervals(ev: pd.DataFrame, flags: pd.Series,
                  params: L13Params = L13Params()) -> Dict[str, List[Tuple[str, int, int]]]:
    """Each arm's holding intervals ``(symbol, entry, exit)`` from the ``ok``
    events (L7's restart rule: a new entry while held restarts the clock; a
    name is never held twice)."""
    hold = int(params.hold_sessions)
    if ev is None or ev.empty:
        return {"all_reporters_ear": [], "top_ear": []}
    ok = ev[ev["status"] == "ok"]
    top = ok[flags.reindex(ok.index, fill_value=False).to_numpy(dtype=bool)]
    return {
        "all_reporters_ear": lab_events.holding_intervals(ok["symbol"].tolist(), ok["entry"].tolist(), hold),
        "top_ear": lab_events.holding_intervals(top["symbol"].tolist(), top["entry"].tolist(), hold),
    }


# ---------------------------------------------------------------------------
# Window and cash days
# ---------------------------------------------------------------------------

def l13_window(table: Sequence[Mapping[str, Any]], *, end: Optional[pd.Timestamp] = None,
               params: L13Params = L13Params(),
               l7_params: lab_events.L7Params = lab_events.L7Params()) -> Dict[str, Any]:
    """L7's 80% rule on L13's own coverage table, and the study start: the
    later of L7's registered start and L13's own (never earlier). With no
    start of its own the study has no window (``study_start`` None)."""
    own = lab_events.window_start(table, end=end, params=l7_params)
    own_start = own.get("start_date")
    if own_start is None:
        study_start = None
        source = "none: L13's own coverage finds no 80% start"
    elif pd.Timestamp(own_start) > pd.Timestamp(params.l7_study_start):
        study_start, source = own_start, "l13_coverage (later than L7's)"
    else:
        study_start, source = params.l7_study_start, "l7_registered"
    years = None
    if study_start is not None and end is not None:
        years = (pd.Timestamp(end) - pd.Timestamp(study_start)).days / 365.25
    return {"own": own, "l7_registered_start": params.l7_study_start, "study_start": study_start,
            "start_source": source, "years": years}


def comparison_start(calendar: pd.DatetimeIndex, intervals: Mapping[str, Sequence[Tuple[str, int, int]]],
                     floor: Optional[str]) -> Optional[pd.Timestamp]:
    """The first session on or after ``floor`` on which every arm has made its
    first entry (``scripts/lab_backtest.py::_comparison_start`` on the
    scheduled entries). None when an arm never enters or there is no floor."""
    cal = pd.DatetimeIndex(calendar)
    if floor is None or not len(cal):
        return None
    after = np.nonzero(cal >= pd.Timestamp(floor))[0]
    if not len(after):
        return None
    t = int(after[0])
    for ivs in intervals.values():
        starts = [a for _, a, _ in ivs if a < len(cal)]
        if not starts:
            return None
        t = max(t, min(starts))
    return pd.Timestamp(cal[t])


def _held_after_close(n: int, intervals: Sequence[Tuple[str, int, int]]) -> np.ndarray:
    """Open positions after the close of each session (held over ``[entry, exit)``)."""
    diff = np.zeros(n + 1, dtype=np.int64)
    for _, a, b in intervals:
        if a >= n:
            continue
        diff[a] += 1
        diff[min(b, n)] -= 1
    return np.cumsum(diff[:n])


def cash_days(calendar: pd.DatetimeIndex, intervals: Mapping[str, Sequence[Tuple[str, int, int]]],
              start: Optional[pd.Timestamp]) -> Dict[str, Any]:
    """Per arm: sessions from ``start`` to the last session on which the arm
    holds nothing after the previous close (its return that day is 0%), in
    total and by calendar year. Counts only."""
    cal = pd.DatetimeIndex(calendar)
    n = len(cal)
    if start is None or n == 0:
        return {"start": None, "sessions": 0, "arms": {arm: {"cash_days": None, "by_year": []}
                                                        for arm in intervals}}
    t0 = int(np.searchsorted(cal.to_numpy(dtype="datetime64[ns]"), np.datetime64(pd.Timestamp(start)), side="left"))
    years = cal.year[t0:]
    out: Dict[str, Any] = {"start": pd.Timestamp(cal[t0]).strftime("%Y-%m-%d") if t0 < n else None,
                           "sessions": int(n - t0), "arms": {}}
    for arm, ivs in intervals.items():
        held = _held_after_close(n, ivs)
        into = np.concatenate([[0], held[:-1]])  # held going into each session
        cash = into[t0:] == 0
        by_year = [{"year": int(y), "sessions": int((years == y).sum()), "cash_days": int((cash & (years == y)).sum())}
                   for y in sorted(set(int(v) for v in years))]
        out["arms"][arm] = {"cash_days": int(cash.sum()), "by_year": by_year,
                            "holding_intervals": int(len(ivs))}
    return out


# ---------------------------------------------------------------------------
# The coverage pass
# ---------------------------------------------------------------------------

def l13_coverage(event_set: lab_events.EventSet, adj_close: pd.DataFrame, calendar: pd.DatetimeIndex,
                 universe: Mapping[pd.Timestamp, Sequence[str]], *, end: Optional[pd.Timestamp] = None,
                 params: L13Params = L13Params(),
                 l7_params: lab_events.L7Params = lab_events.L7Params()) -> Dict[str, Any]:
    """The coverage pass on usable events (after the split cutoffs): coverage
    by year, the window, event status counts, each arm's event counts and
    scheduled cash days. Counts and dates only: no EAR, rank, threshold or
    return is in the result."""
    usable = event_set.usable
    table = lab_events.coverage_by_year(usable, universe, end=end)
    window = l13_window(table, end=end, params=params, l7_params=l7_params)
    ev = event_ears(usable, adj_close, calendar, universe, params)
    flags = top_ear_flags(ev, params)
    ivs = l13_intervals(ev, flags, params)
    t0 = comparison_start(calendar, ivs, window["study_start"])
    cash = cash_days(calendar, ivs, t0)
    by_year: List[Dict[str, Any]] = []
    if len(ev):
        yrs = ev["event_date"].dt.year
        for y in sorted({int(v) for v in yrs.dropna()}):
            m = (yrs == y).to_numpy()
            row: Dict[str, Any] = {"year": y, "events": int(m.sum())}
            for st in EAR_STATUSES:
                row[st] = int(((ev["status"] == st).to_numpy() & m).sum())
            row["top_ear"] = int((flags.to_numpy(dtype=bool) & (ev["status"] == "ok").to_numpy() & m).sum())
            by_year.append(row)
    return {
        "events_coverage": table,
        "window": window,
        "events_by_year": by_year,
        "by_status": {st: int((ev["status"] == st).sum()) if len(ev) else 0 for st in EAR_STATUSES},
        "arm_events": {"all_reporters_ear": int((ev["status"] == "ok").sum()) if len(ev) else 0,
                       "top_ear": int((flags & (ev["status"] == "ok")).sum()) if len(ev) else 0},
        "comparison_start": t0.strftime("%Y-%m-%d") if t0 is not None else None,
        "cash_days": cash,
        "estimate_rows_kept": estimate_rows_kept(event_set),
    }


# ---------------------------------------------------------------------------
# Phase 2: the books (after the coverage note; the study file's notes of 2026-12-21)
# ---------------------------------------------------------------------------

def l13_schedules(events: pd.DataFrame, adj_close: pd.DataFrame,
                  universe: Mapping[pd.Timestamp, Sequence[str]], *,
                  params: L13Params = L13Params()) -> Dict[str, Any]:
    """Both arms' schedules from usable events (after the split cutoffs).

    Point in time: an event's EAR uses closes up to its signal session D+1, its
    top_ear flag only EARs whose signal session is on or before its own, and it
    is entered at the close of D+2. ``adj_close`` is on the trading calendar.
    Returns ``schedules`` (``top_ear``, ``all_reporters_ear``: fill day -> equal
    weights, only on sessions where the set changes), the classified ``events``
    (with a ``top_ear`` column), ``events_by_year``, the ``intervals`` and
    their counts."""
    cal = pd.DatetimeIndex(adj_close.index)
    ev = event_ears(events, adj_close, cal, universe, params)
    flags = top_ear_flags(ev, params)
    if len(ev):
        ev["top_ear"] = (flags.reindex(ev.index, fill_value=False).to_numpy(dtype=bool)
                         & (ev["status"] == "ok").to_numpy())
    ivs = l13_intervals(ev, flags, params)
    by_year: List[Dict[str, Any]] = []
    if len(ev):
        years = ev["event_date"].dt.year
        for y in sorted({int(v) for v in years.dropna()}):
            g = ev[years == y]
            row: Dict[str, Any] = {"year": y, "events": int(len(g))}
            for st in EAR_STATUSES:
                row[st] = int((g["status"] == st).sum())
            row["top_ear"] = int(g["top_ear"].sum())
            by_year.append(row)
    return {
        "schedules": {arm: lab_events.event_schedule(cal, ivs[arm]) for arm in ("top_ear", "all_reporters_ear")},
        "events": ev,
        "events_by_year": by_year,
        "intervals": ivs,
        "interval_counts": {arm: len(v) for arm, v in ivs.items()},
        "params": params,
    }


def event_keys(ev: pd.DataFrame, mask: Optional[pd.Series] = None) -> set:
    """``{(symbol, event_date)}`` of the rows of ``ev`` (where ``mask``)."""
    if ev is None or ev.empty:
        return set()
    sub = ev if mask is None else ev[mask.reindex(ev.index, fill_value=False).to_numpy(dtype=bool)]
    return set(zip(sub["symbol"].astype(str), pd.DatetimeIndex(sub["event_date"])))


def l7_overlap(l13_events: pd.DataFrame, l7_events: pd.DataFrame) -> Dict[str, Any]:
    """How much of top_ear is L7's top_surprise (exploratory; counts only).

    Events are matched by symbol and ``event_date``. ``common`` are the events
    in both groups' candidate sets (status ``ok`` in each); the selections are
    compared on those. ``top_ear_not_top_surprise`` and
    ``top_surprise_not_top_ear`` are the two disagreement sets (keys)."""
    l13_ok = event_keys(l13_events, l13_events["status"] == "ok") if len(l13_events) else set()
    l7_ok = event_keys(l7_events, l7_events["status"] == "ok") if len(l7_events) else set()
    common = l13_ok & l7_ok
    top13 = event_keys(l13_events, l13_events["top_ear"]) & common if len(l13_events) else set()
    top7 = (event_keys(l7_events, (l7_events["status"] == "ok") & l7_events["top_surprise"]) & common
            if len(l7_events) else set())
    both = top13 & top7
    return {
        "l13_candidates": len(l13_ok), "l7_candidates": len(l7_ok), "common_candidates": len(common),
        "top_ear_in_common": len(top13), "top_surprise_in_common": len(top7), "both": len(both),
        "share_of_top_ear_also_top_surprise": (len(both) / len(top13)) if top13 else None,
        "share_of_top_surprise_also_top_ear": (len(both) / len(top7)) if top7 else None,
        "top_ear_not_top_surprise": top13 - top7,
        "top_surprise_not_top_ear": top7 - top13,
    }


def subset_schedule(l13_events: pd.DataFrame, keys: set, calendar: pd.DatetimeIndex,
                    params: L13Params = L13Params()) -> Dict[pd.Timestamp, Dict[str, float]]:
    """An exploratory book of the ``ok`` L13 events in ``keys``, on L13's timing
    (entry at D+2, 60-session hold, the restart rule, equal weight)."""
    if l13_events is None or l13_events.empty or not keys:
        return {}
    ok = l13_events[l13_events["status"] == "ok"]
    k = pd.Series([(s, pd.Timestamp(d)) in keys for s, d in zip(ok["symbol"].astype(str), ok["event_date"])],
                  index=ok.index, dtype=bool)
    sel = ok[k.to_numpy()]
    ivs = lab_events.holding_intervals(sel["symbol"].tolist(), sel["entry"].tolist(), int(params.hold_sessions))
    return lab_events.event_schedule(pd.DatetimeIndex(calendar), ivs)
