"""shared/study_sample_eta.py -- sample size and ETA toward a study's planned n.
=================================================================================

One pure function, :func:`project_eta`, used by the Rule Tests screen's payloads
(``pilots/rule_studies.py`` for S2/S3, ``execution/entry_decision_read.py`` for
S1). Given the dates of the units that count toward a pre-registered planned n
(entries, observed sessions or thinned log rows), it reports:

* ``n`` and ``planned_n`` (the caller reads ``planned_n`` from the registration;
  it is never re-typed here) and ``progress = n / planned_n``;
* the observed rate over a trailing window (``window_days`` calendar days,
  shortened to the time since the study started);
* ``eta_date``: today plus the days the remaining units take at that rate.

**Honesty (CONSTRAINT #4).** No date is ever guessed. ``eta_date`` is null with
``eta_unavailable_reason`` set when n or the planned n is unknown, when the
window holds fewer than ``min_entries`` units (a rate from 1-4 events is
noise), when the rate is 0 (``stalled`` when units arrived earlier but none in
the window), or when no time has elapsed yet.

**Progress only (docs/experiments/README.md "Rules").** This counts units and
their arrival rate. It never sees an outcome, so it can never carry an effect
estimate, p-value or arm comparison.

Stdlib only; never raises on bad dates (they are skipped and counted in
``unparsed_dates``).
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, Optional

__all__ = ["project_eta", "DEFAULT_WINDOW_DAYS", "MIN_ENTRIES_FOR_RATE", "ETA_FIELDS"]

#: Trailing window for the entry rate. Four weeks smooths day-of-week and
#: holiday gaps while still reacting to a study that slows down or stalls.
DEFAULT_WINDOW_DAYS = 28
#: Fewer units than this in the window: no projection (a rate from a handful
#: of events swings by multiples from one entry to the next).
MIN_ENTRIES_FOR_RATE = 5

#: Every key :func:`project_eta` returns (the API shape tests pin it).
ETA_FIELDS = (
    "unit", "n", "planned_n", "progress", "reached", "window_days", "window_start",
    "window_end", "window_entries", "rate_per_week", "eta_date", "eta_unavailable_reason",
    "after_hard_stop", "hard_stop_date", "unparsed_dates",
)


def _as_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _count(value: Any) -> Optional[int]:
    """A real count (non-negative int); None for anything else, never 0."""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f < 0 or f != int(f):
        return None
    return int(f)


def project_eta(
    event_dates: Optional[Iterable[Any]],
    *,
    n: Any,
    planned_n: Any,
    today: date,
    unit: str = "entries",
    start: Optional[date] = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    min_entries: int = MIN_ENTRIES_FOR_RATE,
    lag_days: int = 0,
    hard_stop: Optional[date] = None,
) -> Dict[str, Any]:
    """Progress toward ``planned_n`` and a projected date at the trailing rate.

    ``event_dates``: one date per unit that counts toward ``n`` (None = the
    dates are unreadable). ``start``: the study's first counting day (the
    window never reaches before it). ``lag_days``: units only become countable
    this many days after their date (S1's forward returns resolve after the
    horizon), so the window ends ``lag_days`` before today instead of at today
    and the not-yet-resolvable days do not read as a slowdown. ``hard_stop``:
    the registered hard-stop date, to flag an ETA that falls after it.
    """
    n_i = _count(n)
    planned_i = _count(planned_n)
    out: Dict[str, Any] = {k: None for k in ETA_FIELDS}
    out.update(unit=unit, n=n_i, planned_n=planned_i, reached=None,
               hard_stop_date=hard_stop.isoformat() if hard_stop is not None else None,
               unparsed_dates=0)

    def _unavailable(reason: str) -> Dict[str, Any]:
        out["eta_unavailable_reason"] = reason
        return out

    if planned_i is None or planned_i <= 0:
        return _unavailable("no planned n registered")
    if n_i is None:
        return _unavailable(f"current {unit} count unavailable")
    out["progress"] = n_i / planned_i
    out["reached"] = n_i >= planned_i
    if out["reached"]:
        return out  # nothing left to project; no reason, no date

    window_end = today - timedelta(days=max(0, int(lag_days)))
    window_start = window_end - timedelta(days=int(window_days))  # exclusive
    if start is not None and start - timedelta(days=1) > window_start:
        window_start = start - timedelta(days=1)  # the start day itself is in the window
    span = (window_end - window_start).days
    out.update(window_start=(window_start + timedelta(days=1)).isoformat(),
               window_end=window_end.isoformat(), window_days=max(0, span))
    if span <= 0:
        return _unavailable("the study has not run long enough to measure a rate")
    if event_dates is None:
        return _unavailable(f"{unit} dates unavailable, so no rate")

    k = 0
    bad = 0
    for raw in event_dates:
        d = _as_date(raw)
        if d is None:
            bad += 1
            continue
        if window_start < d <= window_end:
            k += 1
    out["unparsed_dates"] = bad
    out["window_entries"] = k
    out["rate_per_week"] = round(k / span * 7.0, 3)

    days = f"{span} day" if span == 1 else f"{span} days"
    if k == 0:
        if n_i >= min_entries:
            return _unavailable(f"stalled: no {unit} in the last {days}")
        return _unavailable(f"no {unit} in the last {days}, so the rate is 0")
    if k < min_entries:
        return _unavailable(f"too few {unit} to project a date: {k} in the last {days}, "
                            f"fewer than {min_entries}")

    days_needed = math.ceil((planned_i - n_i) / (k / span))
    eta = today + timedelta(days=days_needed)
    out["eta_date"] = eta.isoformat()
    out["after_hard_stop"] = (eta > hard_stop) if hard_stop is not None else None
    return out
