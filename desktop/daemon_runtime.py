"""desktop/daemon_runtime.py
============================
Signal-agnostic run engine for the persistent orchestrator daemon.

Background
----------
``main_orchestrator.py`` traditionally ran as a fresh subprocess per cycle,
re-importing and re-constructing every heavy engine (ARIMA, HMM, GJR-GARCH,
etc.) every single time. Two prerequisite refactors on this branch made the
engines reusable across cycles:

* ``main_orchestrator.PipelineFatalError`` — raised (never ``sys.exit(1)``)
  on a fatal per-cycle failure, so a long-lived caller can catch it with a
  plain ``except Exception`` and keep running.
* ``main_orchestrator.EngineContext`` — a bag of pre-built engine instances,
  and ``main_orchestrator._main_body(..., engines=..., data_engine=...)``
  which runs ONE FULL CYCLE reusing whatever engines/data_engine are handed
  to it.

This module is the class that actually keeps those warm instances alive and
runs cycles against them: ``OrchestratorDaemon``. It owns:

* a thread-safe run state machine (single-flight — only one cycle in flight
  at a time),
* a background worker thread per triggered run,
* an optional interval timer thread that triggers a run on a cadence,
* a bounded, introspectable run history.

What it deliberately does NOT own: any `signal`/SIGTERM/process-lifecycle
handling, `os.fork`, or subprocess supervision. That is the separate concern
of the standalone entrypoint that wraps this class — this module must stay a
plain, importable, testable class with no OS-signal awareness at all.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import math
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timezone, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import main_orchestrator
import runtime_flags
from settings import parse_scheduled_login_time, settings, validate_interval_seconds
import data_engine
from data_engine import DataEngine, MockDataEngine
from reporting.atomic_write import atomic_write_json
from reporting.progress import read_last_cycle_started_at, read_progress
from shared.market_hours import is_automatic_run_gated

logger = logging.getLogger("OrchestratorDaemon")

#: Sentinel for "maybe_refresh_settings() has never checked the store yet" --
#: see OrchestratorDaemon.__init__'s _last_seen_store_stat for why this must
#: be distinct from `None`.
_STORE_UNCHECKED = object()

#: How long ``_timer_loop`` parks between wake-ups when the daemon is
#: running in strictly on-demand mode (``settings.ORCHESTRATOR_INTERVAL_SECONDS
#: <= 0``). Previously an UNBOUNDED ``threading.Event.wait()`` -- woken only
#: by ``set_interval()``/``shutdown()`` -- which meant every self-gated
#: periodic check at the top of the loop (``maybe_refresh_google_trends``,
#: ``maybe_dispatch_weekly_digest``, ...)
#: got at most one chance to run (the loop's first iteration, before the
#: first park) and then never again for the rest of the process's life
#: unless something else happened to call ``set_interval()``. A bounded park
#: gives those checks a periodic chance regardless -- cheap and safe because
#: every one of them already self-gates on its own settings flag internally,
#: so waking hourly to no-op through several disabled checks costs nothing.
#: See ``maybe_dispatch_weekly_digest``'s own docstring for the concrete
#: case this constant was introduced to fix.
_PARKED_TIMER_POLL_SECONDS = 3600.0

#: How often the timer re-checks a still-running INTERVAL cycle that overran
#: its interval, so the next cycle starts within this many seconds of it
#: finishing instead of a whole interval later.
_INTERVAL_OVERRUN_POLL_SECONDS = 5.0

#: Name prefix of each cycle's own executor threads (plus the run id's first 8
#: characters), so the threads a timed-out cycle leaves behind can be counted.
_CYCLE_THREAD_PREFIX = "OrchestratorCycle-"

#: Lower bound on the FIRST interval wait after the timer thread starts, when
#: that wait is anchored to the last cycle's persisted start time (see
#: ``OrchestratorDaemon._anchored_first_interval_wait``). A daemon restarted
#: long after its last cycle runs one ~this many seconds after start instead
#: of a full interval later, while a burst of restarts can still start at most
#: one cycle per floor (a restart that kills an in-flight cycle leaves its
#: ``started_at`` behind, so the next start waits out the rest of the interval
#: from THAT cycle, not the floor). Never larger than the interval itself.
_FIRST_INTERVAL_WAIT_FLOOR_SECONDS = 60.0


def _monotonic() -> float:
    """``time.monotonic()``, indirected so the timer-anchor tests can drive a
    fake clock without patching the global ``time`` module."""
    return time.monotonic()

def _import_time_store_keys() -> tuple[Optional[str], set[str]]:
    """``(store path, keys)`` that ``settings.py``'s import-time
    ``apply_overrides`` applied (``settings.RUNTIME_FLAGS_REPORT``), or
    ``(None, set())``. Never raises."""
    try:
        import settings as settings_module

        report = getattr(settings_module, "RUNTIME_FLAGS_REPORT", None)
        if report is None:
            return None, set()
        return str(report.path), set(report.applied or {})
    except Exception:  # noqa: BLE001 - CONSTRAINT #6
        return None, set()


def _google_trends_hourly_cap(universe_size: int, interval_hours: float) -> Optional[int]:
    """Most Google Trends terms that may start per pass, counted over the last
    55 minutes (br15-005; so up to twice this can start in one clock hour when
    two passes straddle it): ``ceil(universe_size * 1 h / interval_hours) + 1``
    (the +1 absorbs rounding so the universe still fits inside one interval). ``None`` (uncapped) when
    ``interval_hours`` is not a positive finite number. Computed from the
    universe and the interval, never a fixed number."""
    try:
        interval = float(interval_hours)
    except (TypeError, ValueError):
        return None
    if not (interval > 0.0) or math.isinf(interval):
        return None
    return int(math.ceil(max(0, int(universe_size)) / interval)) + 1


def _google_trends_due_terms(
    universe: list[str],
    last_attempts: dict[str, dict[str, Optional[datetime]]],
    now: datetime,
    *,
    interval_hours: float,
    max_terms: int,
    hourly_cap: Optional[int] = None,
    started_last_hour: int = 0,
) -> list[str]:
    """The terms to download this pass, at most ``max_terms``.

    ``last_attempts`` is ``TrendsStore.last_attempts()``. A term is due when
    it has never been attempted, its last attempt, of any status, is at
    least ``interval_hours`` old, or its last attempt was cut short by
    Google's rate limit (``"rate_limited"``).

    Keying on attempts rather than complete downloads keeps a term Google has
    no data for (or one that keeps failing) from being retried on every wake
    and crowding out the rest. A rate-limited attempt is the exception: it
    says nothing about the term, only that it was next in line when Google
    started blocking. Making it wait the full interval phase-locked the
    schedule. Every term's next try landed one interval after its last, so
    the same terms hit the block every day and never updated (ARR, CGBD, GS
    and NTDOY failed 7 days out of 7 in the live DB, 2026-11). A
    rate-limited term is therefore due at once and goes first.

    **Spread.** Due terms trickle out instead of bursting: with ``hourly_cap``
    (``_google_trends_hourly_cap``: ``ceil(universe / interval_hours) + 1``, so
    a 233-term universe on a 168 h interval starts about 3 an hour and covers
    the whole universe in a week) at most ``hourly_cap - started_last_hour``
    terms are returned. ``started_last_hour`` is how many batches already
    started in the last 55 minutes (``TrendsStore.count_batches_since``; see
    ``_google_trends_hourly_cap`` for why 55, and why two passes can then start
    up to twice the cap inside one clock hour). The cap also
    bounds rate-limited terms, which stay due at once but no longer all retry
    in one burst. ``hourly_cap=None`` (the default, and what an
    ``interval_hours`` of 0 gives) is uncapped.

    **Retry soon.** A term whose latest attempt's ``reason`` starts with
    ``INCREMENTAL_SPLICE_FAILED`` or ``STORED_SERIES_READ_FAILED``
    (``_google_trends_retry_soon``) is also due at once, right after the
    rate-limited terms. A failed splice asks for a full download; waiting a
    whole interval (168 h) for it let the stored series run past the 14-day
    staleness limit. It cannot loop: that next download is full, and a full
    batch never writes either reason. A stored-series read error costs Google
    nothing (the read happens before the fetch). Both still count against
    ``hourly_cap``.

    Order: rate-limited terms first, then retry-soon terms, then
    never-attempted, then oldest attempt; ties by name. A universe larger
    than the cap is covered round-robin. ``max_terms < 1`` is treated as 1.
    """
    interval = timedelta(hours=max(0.0, interval_hours))
    limit = max(1, int(max_terms))
    if hourly_cap is not None:
        limit = min(limit, int(hourly_cap) - max(0, int(started_last_hour)))
        if limit <= 0:
            return []
    due: list[tuple[int, datetime, str]] = []
    for term in universe:
        info = last_attempts.get(term) or {}
        attempt = info.get("attempt")
        rate_limited = bool(info.get("rate_limited")) and attempt is not None
        if rate_limited:
            due.append((0, attempt, term))
            continue
        if attempt is not None and _google_trends_retry_soon(info.get("reason")):
            due.append((1, attempt, term))
            continue
        if attempt is not None and now - attempt < interval:
            continue
        due.append((2, attempt or datetime.min, term))
    due.sort()
    # br15-004: while Google keeps rate-limiting, the same rate-limited terms
    # were due at once and sorted first, so they took every slot each pass and
    # the never-attempted/stale terms behind them never got a turn. When a pass
    # has room for two or more and both kinds are due, keep at least one slot
    # for a term that is not a rate-limit retry.
    limited = [term for kind, _, term in due if kind == 0]
    rest = [term for kind, _, term in due if kind != 0]
    if limit >= 2 and limited and rest:
        take_limited = limited[: limit - 1]
        return take_limited + rest[: limit - len(take_limited)]
    return [term for _, _, term in due[:limit]]


#: Start of a failed incremental batch's ``reason`` when the splice itself
#: failed (too little overlap, no volume in it). ``_google_trends_refresh_kind``
#: reads it back: that term's next download is full. A rate-limited or empty
#: incremental download does not use it, so it simply retries incrementally.
INCREMENTAL_SPLICE_FAILED = "incremental splice failed"

#: Start of a failed batch's ``reason`` when the term's stored stitched series
#: could not be read for an incremental splice (a DB error, read with
#: ``TrendsStore.get_stitched_series_strict``). An ordinary error, not a
#: splice failure: it says nothing about the term's data, so the next
#: download stays incremental. Read before the fetch, so it costs Google
#: nothing, and retried on the next pass (``_google_trends_retry_soon``).
STORED_SERIES_READ_FAILED = "error: stored series read failed"

#: Days before a full stitch's last date inside which a degenerate seam (an
#: overlap with no search volume on one side) fails the batch instead of being
#: joined at a made-up scale factor. The dashboard ASVI step calls
#: ``ASVICalculator.compute_asvi(svi_series)`` with its default
#: ``lookback_weeks=12``, so the latest ASVI's baseline spans the last 12 * 7
#: days; the +1 covers the seam's own day.
_ASVI_BASELINE_GUARD_DAYS = 12 * 7 + 1


def _google_trends_retry_soon(reason: Optional[str]) -> bool:
    """True when a term's latest attempt failed in a way that should be
    retried on the next pass rather than a whole interval later (see
    ``_google_trends_due_terms``)."""
    return bool(reason) and (
        reason.startswith(INCREMENTAL_SPLICE_FAILED)
        or reason.startswith(STORED_SERIES_READ_FAILED)
    )




def _google_trends_full_refresh_period(term: str, full_refresh_days: int) -> timedelta:
    """How long a term's full download stays current: between half of
    ``full_refresh_days`` and all of it, fixed per term.

    The same period for every term would bring every term's full download due
    within the same few days, because they were first downloaded within the
    same few days. That burst costs 6 requests a term again and puts gaps back
    near 3 days (the 109-term simulation in
    ``tests/test_google_trends_incremental_refresh.py`` showed 72 h). A
    per-term period spreads them out after the first cycle. The spread comes
    from a SHA-1 of the term, not ``hash()``, which changes on every process
    start.
    """
    days = max(1, int(full_refresh_days))
    digest = hashlib.sha1(term.encode("utf-8"), usedforsecurity=False).digest()
    fraction = int.from_bytes(digest[:4], "big") / 0xFFFFFFFF
    return timedelta(days=days * (0.5 + 0.5 * fraction))


def _google_trends_refresh_kind(
    *,
    term: str,
    enabled: bool,
    last_full_complete: Optional[datetime],
    stored_last_date: Optional[date],
    latest_reason: Optional[str],
    now: datetime,
    full_refresh_days: int,
    window_days: int,
    min_overlap_days: int,
) -> str:
    """``"incremental"`` or ``"full"`` for one due term.

    Incremental only when all of these hold; anything else is full, today's
    download:

    - ``GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED`` is on;
    - the term has a complete full download younger than its own period,
      between half of ``full_refresh_days`` and all of it
      (``_google_trends_full_refresh_period``; the full download re-anchors
      older history);
    - its stored series reaches far enough forward that the newest window
      (``now - window_days`` .. ``now``) shares at least ``min_overlap_days``
      with it;
    - its latest attempt was not an incremental splice that failed
      (``INCREMENTAL_SPLICE_FAILED``), which asks for a full download.
    """
    if not enabled or last_full_complete is None or stored_last_date is None:
        return "full"
    if now - last_full_complete >= _google_trends_full_refresh_period(term, full_refresh_days):
        return "full"
    window_start = now.date() - timedelta(days=int(window_days))
    if (stored_last_date - window_start).days + 1 < int(min_overlap_days):
        return "full"
    if latest_reason and latest_reason.startswith(INCREMENTAL_SPLICE_FAILED):
        return "full"
    return "incremental"

#: US/Eastern -- the scheduled Robinhood login's wall-clock zone (same zone
#: shared.market_hours' gates use; no holiday calendar).
_ET = ZoneInfo("America/New_York")

#: Filename (under settings.OUTPUT_DIR) for the scheduled Robinhood login's
#: durable "last attempted ET date" -- see maybe_run_scheduled_robinhood_login.
_SCHEDULED_LOGIN_STATE_FILENAME = "robinhood_scheduled_login_state.json"

#: Floor on any timer wait shortened for the scheduled login, so a hook that
#: somehow fails to record its attempt can never turn the loop into a spin.
_SCHEDULED_LOGIN_MIN_WAIT_SECONDS = 5.0

#: Slack added when waking for the scheduled time, so the hook reliably sees
#: "now >= target" on the wake (never a hair early).
_SCHEDULED_LOGIN_WAKE_SLACK_SECONDS = 1.0

#: How often the scheduled login's outcome watcher polls the login job.
_SCHEDULED_LOGIN_WATCH_POLL_SECONDS = 2.0


def _scheduled_login_state_path() -> Path:
    return Path(settings.OUTPUT_DIR) / _SCHEDULED_LOGIN_STATE_FILENAME


def _read_scheduled_login_state() -> dict:
    """The durable scheduled-login state, or ``{}`` if missing/unreadable.
    Never raises."""
    try:
        path = _scheduled_login_state_path()
        if not path.exists():
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        logger.warning("scheduled Robinhood login: state file unreadable (%s).", exc)
        return {}


def _write_scheduled_login_state(**fields: Any) -> None:
    """Merge ``fields`` into the durable state file (atomic). Never raises --
    the in-process claim still prevents a same-process re-prompt when this
    write fails; only restart-dedup is lost, and that is logged."""
    try:
        state = _read_scheduled_login_state()
        state.update(fields)
        state["updated_at"] = datetime.now(timezone.utc).isoformat()
        path = _scheduled_login_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, state)
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        logger.warning(
            "scheduled Robinhood login: could not persist state (%s); a daemon "
            "restart today could prompt again.", exc,
        )


def _latest_account_snapshot_fetched_at() -> Optional[datetime]:
    """Newest ``fetched_at`` across the two cached Robinhood snapshot tiers
    (DB, then JSON cache -- the same tiers fetch_account_snapshot reads), as
    an aware UTC datetime, or ``None`` if neither has one. Read-only; never
    logs in; never raises."""
    candidates: list[datetime] = []
    try:
        from data.historical_store import HistoricalStore

        snap = HistoricalStore(readonly=True).latest_account_snapshot()
        if snap is not None and snap.fetched_at is not None:
            candidates.append(snap.fetched_at)
    except Exception as exc:  # noqa: BLE001 - dead-letter: fall through to the JSON tier
        logger.debug("scheduled Robinhood login: DB snapshot read failed: %s", exc)
    try:
        from data.robinhood_portfolio import _read_cache

        cached = _read_cache()
        if cached is not None and cached.fetched_at is not None:
            candidates.append(cached.fetched_at)
    except Exception as exc:  # noqa: BLE001
        logger.debug("scheduled Robinhood login: JSON cache read failed: %s", exc)
    normalized = [
        (c if c.tzinfo is not None else c.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        for c in candidates
        if isinstance(c, datetime)
    ]
    return max(normalized) if normalized else None


#: Filename (under settings.OUTPUT_DIR) for the weekly digest's durable
#: last-dispatch state. See ``_weekly_digest_state_path`` /
#: ``maybe_dispatch_weekly_digest`` below.
_WEEKLY_DIGEST_STATE_FILENAME = "weekly_digest_state.json"


def _weekly_digest_state_path() -> Path:
    """Path to the weekly digest's durable dispatch-state file.

    Lives under ``settings.OUTPUT_DIR`` (``LOCAL_DATA_ROOT``-relative, shared
    across every git worktree/checkout on this machine) so a daemon restart
    can see whether this week's digest was already dispatched, instead of
    relying solely on an in-process attribute that resets to unset on every
    fresh ``OrchestratorDaemon()`` construction.
    """
    return Path(settings.OUTPUT_DIR) / _WEEKLY_DIGEST_STATE_FILENAME


def _weekly_digest_snapshot_path() -> str:
    """Resolve ``state_snapshot.json`` the SAME way
    ``api/pilots_api.py::_snapshot_path()`` does: ``settings.OUTPUT_DIR``
    (``LOCAL_DATA_ROOT``-relative, e.g. ``~/.stockpy_local/output`` by
    default -- deliberately OUTSIDE every git worktree/checkout).

    CONFIRMED BUG this closes: ``maybe_dispatch_weekly_digest`` previously
    called ``compose_digest()`` with NO argument, which falls back to
    ``pilots.scoring.load_snapshot``'s own hardcoded, CWD-relative default
    (``"output/state_snapshot.json"``) -- a path the daemon's working
    directory (the repo root) essentially never matches in a real
    deployment. The automatic, daemon-driven digest dispatch was therefore
    silently and permanently degrading to "no state snapshot yet" (honest
    per CONSTRAINT #6, but functionally dead) while the on-demand
    ``GET /pilots/weekly-digest`` endpoint -- which already correctly used
    ``_snapshot_path()`` -- worked fine, so nothing surfaced the gap.
    """
    return str(settings.OUTPUT_DIR / "state_snapshot.json")


def _read_weekly_digest_last_dispatch() -> Optional[datetime]:
    """Read the durable "last dispatched at" timestamp for the weekly digest.

    Returns ``None`` -- never raises (CONSTRAINT #6) -- when the state file
    is missing, empty, malformed, or holds no parseable timestamp. A caller
    must treat ``None`` as "not durably known to have been dispatched" (i.e.
    not throttled): the conservative choice on a read failure is to make the
    digest ELIGIBLE to fire again, not to leave it silently withheld forever
    because of a corrupt state file.
    """
    path = _weekly_digest_state_path()
    try:
        if not path.exists():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        ts_str = raw.get("last_dispatched_at")
        if not isinstance(ts_str, str) or not ts_str:
            return None
        dt = datetime.fromisoformat(ts_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6, a state-file read must never raise
        logger.warning(
            "weekly_digest: failed to read durable state file '%s' (%s); "
            "treating as never dispatched.", path, exc,
        )
        return None


def _write_weekly_digest_state(
    *,
    last_dispatched_at: Optional[datetime],
    last_status: str,
    last_error: Optional[str] = None,
) -> None:
    """Persist the weekly digest's dispatch outcome atomically.

    Mirrors this codebase's established write-to-temp-then-rename convention
    (``execution/kill_switch.py::activate``, ``watch_engine.py::save_watch_state``,
    ``shared/env_io.py::write_many_atomic``) so a crash mid-write can never
    leave a truncated/corrupt state file behind.

    ``last_status`` is one of ``"sent"`` (``compose_digest()`` returned items
    and ``send_alert()`` was called), ``"no_items"`` (``compose_digest()``
    returned an honestly empty payload -- see the fallback ladder in
    ``.claude/weekly-digest_implementation_plan.md`` §4), or ``"failed"`` (an
    unexpected exception was raised before/during dispatch). ``last_error``
    is ``str(exc)`` when ``last_status == "failed"``, else ``None``.

    On a ``"failed"`` call the CALLER is responsible for passing the PRIOR
    ``last_dispatched_at`` (or ``None``) rather than advancing it -- this
    function always writes exactly what it is given; it never advances the
    throttle clock on its own. That matches this feature's pre-existing
    behavior of never updating the in-process throttle timestamp when an
    exception was raised before a dispatch attempt completed.

    Never raises (CONSTRAINT #6) -- a write failure is logged and otherwise
    ignored. This file is a durability aid layered on top of the in-process
    cache, not the sole mechanism by which throttling functions within one
    process's own lifetime; see ``maybe_dispatch_weekly_digest``'s own
    docstring for how a failed write here is recovered from on a
    subsequent check within the SAME process (a persistent failure across
    a restart is not recoverable, since the in-process record is lost too
    -- disclosed there, not silently papered over).

    Uses ``reporting.atomic_write.atomic_write_json`` (temp-file name
    scoped by pid+thread-id) rather than a hand-rolled
    ``path.with_suffix(".tmp")`` write -- ``settings.OUTPUT_DIR`` is
    shared across every git worktree/checkout on this machine, so two
    ``OrchestratorDaemon`` processes can legitimately race on this exact
    path; a plain ``.tmp`` suffix would let them collide on the same temp
    file, which is the exact collision ``atomic_write_json`` exists to
    avoid (see its own docstring).
    """
    path = _weekly_digest_state_path()
    try:
        payload = {
            "last_dispatched_at": (
                last_dispatched_at.astimezone(timezone.utc).isoformat()
                if last_dispatched_at is not None else None
            ),
            "last_status": last_status,
            "last_error": last_error,
            "last_checked_at": datetime.now(timezone.utc).isoformat(),
        }
        atomic_write_json(path, payload)
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6, a state-file write must never raise
        logger.warning(
            "weekly_digest: failed to persist durable state file '%s': %s", path, exc,
        )


class RunState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    state: RunState
    started_at: datetime            # UTC-aware
    finished_at: Optional[datetime]  # None while RUNNING
    duration_seconds: Optional[float]
    error: Optional[str]            # str(exception) on FAILED, else None
    reason: str                     # "manual" | "interval"
    # Which pipeline sub-run this cycle executed: "full" (whole cycle, the
    # default and every pre-existing caller), "data" (data-fetch stages only),
    # or "metrics" (data-fetch + indicator/forecast/signal precompute, no broker
    # execution / state-snapshot). Additive with a default so existing
    # RunRecord(...) constructions (e.g. tests/test_control_api.py) stay valid.
    mode: str = "full"
    # Progress instrumentation (reporting/progress.py) -- a plain-dict snapshot
    # of the pipeline's live 0-100% progress telemetry (output/progress.json)
    # taken at the moment this record is written (i.e. cycle completion; see
    # _run_one_cycle below). None when unavailable (no progress.json yet, or
    # the read itself failed) -- CONSTRAINT #4, never a fabricated snapshot.
    # This dict's "run_id" key is overwritten with THIS RunRecord's own run_id
    # by _run_one_cycle before the record is built -- main_orchestrator's
    # internally-constructed ProgressReporter has no notion of the daemon's
    # run_id, so progress.json on disk always carries "run_id": null; without
    # the override, RunRecord.progress["run_id"] would silently disagree with
    # RunRecord.run_id even though both describe the same cycle. Safe to
    # overwrite: the daemon is single-flight (one cycle at a time, lock-
    # enforced by trigger_run()), so the progress.json read here is always
    # this cycle's own terminal snapshot, never a stale one from a prior run.
    progress: Optional[dict] = None


class TriggerOutcome(str, Enum):
    ACCEPTED = "accepted"
    ALREADY_RUNNING = "already_running"


@dataclass(frozen=True)
class TriggerResult:
    outcome: TriggerOutcome
    run_id: str   # the NEW run's id if ACCEPTED; the EXISTING in-flight run's id if ALREADY_RUNNING


class OrchestratorDaemon:
    """Signal-agnostic core run engine.

    Thread-safety: a single ``threading.Lock`` (``self._lock``) guards
    ``self._current_run_id``, ``self._run_history`` (and its insertion-order
    list), the derived "is a run in flight" state, and (as of the live
    interval setter) ``self._interval_seconds``/``self._timer_thread`` too.
    Every read or mutation of those fields takes the lock; the single-flight
    check-and-claim in ``trigger_run`` happens atomically inside one lock
    acquisition so two near-simultaneous callers can never both observe
    ``_current_run_id is None`` and both proceed to ACCEPTED.

    The timer loop additionally uses TWO ``threading.Event``s (not a
    ``Condition`` -- zero precedent for that primitive in this codebase):
    ``self._stop_event`` (set once, at shutdown, never cleared again) and
    ``self._wake_event`` (cleared and set repeatedly across the timer
    thread's lifetime -- set by ``set_interval()`` to wake a sleeping/parked
    loop immediately so a cadence change takes effect without waiting out
    the old interval, and by ``shutdown()`` so a PARKED loop, which is
    blocked on ``self._wake_event.wait()`` with no timeout when
    ``interval_seconds <= 0``, actually wakes -- ``_stop_event`` alone would
    never reach it). See ``_timer_loop`` for the exact clear-before-read
    ordering this depends on.
    """

    def __init__(self, *, interval_seconds: int = 0, strict: bool = False,
                 dry_run: bool = False, run_history_size: int = 10) -> None:
        self._interval_seconds = interval_seconds
        self._strict = strict
        self._dry_run = dry_run
        self._run_history_size = run_history_size

        self._lock = threading.Lock()
        self._current_run_id: Optional[str] = None
        self._run_history: dict[str, RunRecord] = {}
        self._run_order: list[str] = []  # oldest-first insertion order, for eviction

        self._engines: Optional[main_orchestrator.EngineContext] = None
        self._data_engine: Optional[Any] = None
        self._started = False
        self._started_at: Optional[datetime] = None

        self._stop_event = threading.Event()
        # Durable run-history writes started after a run freed its slot and
        # not yet finished; shutdown() waits for them within its budget so
        # the process exit (os._exit) cannot drop a finished run's row.
        self._pending_history_writes = 0
        self._wake_event = threading.Event()
        self._timer_thread: Optional[threading.Thread] = None
        # Monotonic time of the timer's last interval tick (a wait that ran
        # out, whether or not the market-hours gate then skipped the cycle).
        # None until the timer loop seeds it from the persisted last-cycle
        # start (_anchored_first_interval_wait). Every interval wait is
        # measured from it, so an early wake (set_interval) never restarts
        # the countdown. Owned by the timer thread; set_interval only reads.
        self._last_tick: Optional[float] = None
        # One RunHistoryStore per daemon, built lazily (first trigger or first
        # finished run) and reused, so each cycle doesn't build (and leak) a
        # new engine. Its own lock: the build does DB I/O (create_all), which
        # must not run under self._lock.
        self._run_history_store: Optional[Any] = None
        self._run_history_store_lock = threading.Lock()
        # Single-flight background thread for the Google Trends refresh, so
        # its network I/O never blocks the timer loop.
        self._trends_thread: Optional[threading.Thread] = None
        # Single-flight background thread for the stall check run from
        # trigger_run(), so a slow alert never blocks POST /run.
        self._stall_check_thread: Optional[threading.Thread] = None
        # Single-flight background thread for the weekly digest (snapshot
        # parse + alert sends), so it never blocks the timer loop.
        self._digest_thread: Optional[threading.Thread] = None
        # One TrendsStore per daemon, built lazily on the first Google Trends
        # pass and reused (same pattern as _run_history_store).
        self._trends_store: Optional[Any] = None
        # Universe size the last Google Trends pass saw, so the next pass can
        # check its hourly cap before building the universe (finding 10:
        # most wakes find the hour used up).
        self._trends_universe_size: Optional[int] = None
        # Keys maybe_refresh_settings() last saw applied from the store, so a
        # key another process deletes from it can be reverted to its
        # .env/default baseline instead of keeping its stale override. The
        # import-time apply in settings.py seeds it on the first refresh, but
        # only when that refresh reads the same store path.
        self._store_applied_keys: set[str] = set()
        self._import_time_store_seed: tuple[Optional[str], set[str]] = _import_time_store_keys()

        # Sentinel distinct from both `None` (file confirmed absent on the
        # last check) and any real `(mtime_ns, size)` tuple, so the very
        # first maybe_refresh_settings() call always treats the store as
        # "possibly changed" -- whether it turns out to exist or not -- and
        # never has to special-case "no prior check happened yet" against
        # "the file wasn't there last time either" (see that method).
        self._last_seen_store_stat: Any = _STORE_UNCHECKED

        # Scheduled Robinhood login: the ET date (ISO) this process last
        # claimed, so the hook fires at most once per day even if the durable
        # state write fails; and the last invalid time value warned about, so
        # a bad ROBINHOOD_SCHEDULED_LOGIN_TIME_ET/_CUTOFF_ET warns once, not
        # every wake.
        self._scheduled_login_claimed_date: Optional[str] = None
        self._scheduled_login_warned_value: Optional[str] = None
        # The ET date the after-cut-off INFO line was last logged for, so a
        # daemon woken repeatedly in the evening logs it once, not per wake.
        self._scheduled_login_cutoff_logged_date: Optional[str] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Build the warm DataEngine + EngineContext once, then start the
        interval timer thread (if configured, or if a self-gated periodic
        check that needs the loop regardless of the pipeline interval is
        enabled). Idempotent."""
        if self._started:
            logger.warning("OrchestratorDaemon.start() called twice; ignoring second call.")
            return

        self._data_engine = self._build_data_engine()
        self._engines = main_orchestrator.EngineContext.build(data_engine=self._data_engine)
        self._started = True
        self._started_at = datetime.now(timezone.utc)
        logger.info(
            "OrchestratorDaemon started: engines warm, data_engine=%s, interval_seconds=%s",
            type(self._data_engine).__name__, self._interval_seconds,
        )
        self._mark_interrupted_runs()
        self._ensure_live_trade_proposals_table()
        self._ensure_paper_lab_ledger()
        self._ensure_paper_sleeves_ledger()
        self._ensure_paper_agent_ledger()
        self._start_finbert_preload()
        # Synthetic-data gate (pipeline/synthetic_gate.py): every cycle on this
        # engine computes but writes nothing (no queue, snapshot, dashboards,
        # pushes or paper orders). Say so loudly once at start when the queue
        # mode means the operator expects the daemon to write the queue.
        if data_engine.is_synthetic_provider(self._data_engine):
            queue_mode = str(getattr(settings, "DAEMON_AGENTIC_QUEUE_MODE", "off") or "off")
            if queue_mode.strip().lower() != "off":
                logger.error(
                    "DAEMON_AGENTIC_QUEUE_MODE=%s but the daemon is on synthetic "
                    "MockDataEngine data: every cycle will skip the queue, snapshot, "
                    "dashboards, pushes and paper orders. Set FRED_API_KEY and "
                    "restart the daemon.", queue_mode,
                )

        # Previously gated on `self._interval_seconds > 0` alone -- under the
        # realistic default deployment (ORCHESTRATOR_INTERVAL_SECONDS=0, "on-
        # demand only"), no timer thread was ever created, so the self-gated
        # periodic checks at the top of _timer_loop
        # (maybe_refresh_google_trends, maybe_dispatch_weekly_digest) never
        # ran automatically. Each check that genuinely needs the timer loop
        # names ITS OWN flag here, rather than depending on whichever one
        # happens to be on.
        #
        # Combined with _PARKED_TIMER_POLL_SECONDS bounding the loop's park
        # below, this is what lets these checks actually fire on a
        # recurring cadence rather than once (or never) per process
        # lifetime. This is a startup-time snapshot of each flag -- flipping
        # one live via runtime_flags after a thread-less daemon has already
        # started takes effect only on the next daemon restart, the same
        # "applies: next_daemon_restart" contract most settings in this
        # codebase already carry.
        needs_timer_thread = (
            self._interval_seconds > 0
            or settings.WEEKLY_DIGEST_ENABLED
            or settings.GOOGLE_TRENDS_ENABLED
            or settings.ROBINHOOD_SCHEDULED_LOGIN_ENABLED
        )
        if needs_timer_thread:
            # The Control API is served before start() (desktop/
            # orchestrator_daemon.py), so a PUT interval can already have
            # created the timer thread via set_interval(); never start a second.
            thread: Optional[threading.Thread] = None
            with self._lock:
                if self._timer_thread is None:
                    self._stop_event.clear()
                    self._wake_event.clear()
                    thread = self._new_timer_thread()
                    self._timer_thread = thread
            if thread is not None:
                thread.start()

    def shutdown(self, *, timeout: float = 10.0) -> None:
        """Stop the timer thread and wait (without forcibly killing) for any
        in-flight run to finish, up to ``timeout`` seconds TOTAL. Idempotent.

        The timer-thread join is budgeted WITHIN ``timeout`` (capped at 5.0s
        of it) rather than added as a separate hardcoded 5.0s on top --
        earlier this method joined for a flat 5.0s and then started a FRESH
        ``timeout``-long deadline for the in-flight-run poll, so a caller
        passing ``timeout=10.0`` could actually wait up to 15.0s: the exact
        "emergent, unreconciled sum" defect that ``settings.
        DAEMON_SHUTDOWN_TIMEOUT_SECONDS``'s single-published-budget design
        exists to eliminate. With this fix, ``shutdown(timeout=T)`` returns
        within ``T`` of being called, full stop -- callers (see
        ``desktop/orchestrator_daemon.py``'s ``_teardown()``) can size their
        OWN remaining budget for this call without double-counting a join
        this method already accounts for internally.
        """
        _entry = time.monotonic()
        self._stop_event.set()  # wakes a WAITING (interval > 0) timer loop immediately
        self._wake_event.set()  # ALSO required: a PARKED (interval <= 0) loop is
        # blocked on _wake_event.wait() with no timeout -- _stop_event alone
        # would never reach it.

        # Read + clear the thread reference under the lock, but join() OUTSIDE
        # it: _timer_loop may call self.trigger_run(), which itself acquires
        # self._lock -- holding the lock across join() here would deadlock
        # against a timer thread that's mid-trigger_run() when shutdown() is
        # called.
        with self._lock:
            thread = self._timer_thread
            self._timer_thread = None
        if thread is not None:
            join_timeout = max(0.0, min(5.0, timeout - (time.monotonic() - _entry)))
            thread.join(timeout=join_timeout)

        deadline = _entry + timeout
        while self.is_running and time.monotonic() < deadline:
            # Clamp each sleep slice to whatever's actually left on the
            # deadline -- a fixed 0.1s sleep can itself overshoot `timeout`
            # (e.g. timeout=0.01: the while-check passes once, then a flat
            # 0.1s sleep blows the 10ms budget by 10x), which would make
            # shutdown(timeout=T) not actually honor T for small T.
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))

        # A run that just finished frees its slot BEFORE its pipeline_runs row
        # is written (so a slow SQLite write never holds POST /run at 409).
        # Wait for that write too, inside the same budget.
        while self._pending_history_writes > 0 and time.monotonic() < deadline:
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        if self._pending_history_writes > 0:
            logger.warning(
                "OrchestratorDaemon.shutdown(): timeout=%.1fs elapsed while a "
                "run-history write was still in flight; that run's "
                "pipeline_runs row may be missing after restart.",
                timeout,
            )

        if self.is_running:
            logger.warning(
                "OrchestratorDaemon.shutdown(): timeout=%.1fs elapsed while a run "
                "was still in flight; returning without forcibly killing it.",
                timeout,
            )
        else:
            logger.info("OrchestratorDaemon shutdown complete.")

    # ------------------------------------------------------------------
    # Warm DataEngine construction — mirrors _main_body's own choice
    # ------------------------------------------------------------------

    def _build_data_engine(self) -> Any:
        """Construct a DataEngine/MockDataEngine exactly the way
        ``main_orchestrator._main_body`` would have, so ``start()`` produces
        the identical choice, just once instead of every cycle."""
        if data_engine.live_data_configured():
            try:
                settings.ensure_fred_configured()
                return DataEngine(settings.FRED_API_KEY)
            except Exception as exc:
                logger.warning(
                    "FRED configuration check failed (%s); falling back to "
                    "deterministic MockDataEngine.", exc,
                )
                return MockDataEngine()
        else:
            logger.warning("FRED_API_KEY not configured. Operating with deterministic MockDataEngine.")
            return MockDataEngine()

    # ------------------------------------------------------------------
    # Triggering runs
    # ------------------------------------------------------------------

    def trigger_run(self, *, reason: str = "manual", mode: str = "full") -> TriggerResult:
        """Non-blocking, single-flight run trigger.

        ``mode`` selects which pipeline sub-run to execute: "full" (default,
        unchanged whole cycle), "data" (data-fetch stages only), or "metrics"
        (data-fetch + indicator/forecast/signal precompute). It is threaded
        through to ``main_orchestrator._main_body(..., mode=mode)`` and recorded
        on the ``RunRecord``.
        """
        # Self-gated, read-only (see its own docstring) -- called here too so
        # an on-demand-only deployment (settings.ORCHESTRATOR_INTERVAL_SECONDS
        # <= 0, where _timer_loop parks on an untimed wait and never gets a
        # periodic chance to check) still detects a stall the moment anyone
        # triggers or polls a run.
        self._start_background_stall_check()
        self._start_background_memory_check()
        with self._lock:
            if self._current_run_id is not None:
                return TriggerResult(
                    outcome=TriggerOutcome.ALREADY_RUNNING,
                    run_id=self._current_run_id,
                )
            run_id = str(uuid.uuid4())
            self._current_run_id = run_id
            # Insert a RUNNING placeholder immediately (same lock acquisition
            # that claims the single-flight slot) so get_run(run_id) can find
            # this run the instant it's accepted -- a caller polling right
            # after trigger_run() returns must never see a false "unknown
            # run_id" for a run that is legitimately in flight. _run_one_cycle
            # overwrites this record in place (same run_id, no second append)
            # once the cycle finishes.
            self._run_history[run_id] = RunRecord(
                run_id=run_id, state=RunState.RUNNING, mode=mode,
                started_at=datetime.now(timezone.utc), finished_at=None,
                duration_seconds=None, error=None, reason=reason,
            )
            self._run_order.append(run_id)
            while len(self._run_order) > self._run_history_size:
                oldest = self._run_order.pop(0)
                self._run_history.pop(oldest, None)

        try:
            thread = threading.Thread(
                target=self._run_one_cycle, args=(run_id, reason, mode),
                name=f"OrchestratorDaemon-run-{run_id[:8]}", daemon=True,
            )
            thread.start()
        except Exception as exc:
            # Release the single-flight slot, or every later trigger would get
            # ALREADY_RUNNING for a run that never started.
            now = datetime.now(timezone.utc)
            with self._lock:
                placeholder = self._run_history.get(run_id)
                self._run_history[run_id] = RunRecord(
                    run_id=run_id, state=RunState.FAILED, mode=mode,
                    started_at=placeholder.started_at if placeholder else now,
                    finished_at=now, duration_seconds=0.0,
                    error=f"could not start run thread: {exc}", reason=reason,
                )
                if self._current_run_id == run_id:
                    self._current_run_id = None
            logger.critical("Run %s could not start its thread: %s", run_id, exc)
            raise
        return TriggerResult(outcome=TriggerOutcome.ACCEPTED, run_id=run_id)

    def _start_single_flight(
        self, attr_name: str, target: Any, thread_name: str, enabled: bool
    ) -> None:
        """Run ``target`` on a daemon thread stored in ``self.<attr_name>``,
        unless ``enabled`` is False or the previous thread is still alive
        (single-flight), so slow network/file I/O never blocks the caller.
        Never raises."""
        try:
            if not enabled:
                return
            with self._lock:
                current = getattr(self, attr_name, None)
                if current is not None and current.is_alive():
                    return
                thread = threading.Thread(target=target, name=thread_name, daemon=True)
                setattr(self, attr_name, thread)
            thread.start()
        except Exception:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning("Could not start background thread %s", thread_name, exc_info=True)

    def _start_background_stall_check(self) -> None:
        """Run ``maybe_alert_on_pipeline_stall`` on a single-flight daemon
        thread so its alert (network I/O) never blocks the caller. Never raises."""
        try:
            enabled = bool(settings.PIPELINE_STALL_ALERT_ENABLED)
        except Exception:  # noqa: BLE001 - CONSTRAINT #6
            return
        self._start_single_flight(
            "_stall_check_thread", self.maybe_alert_on_pipeline_stall,
            "OrchestratorDaemon-stall-check", enabled,
        )

    def _start_background_memory_check(self) -> None:
        """Run ``maybe_warn_on_memory`` on a single-flight daemon thread (its
        alert is network I/O, and psutil's process walk is not free). Never raises."""
        try:
            enabled = bool(settings.DAEMON_MEMORY_GUARD_ENABLED)
        except Exception:  # noqa: BLE001 - CONSTRAINT #6
            return
        self._start_single_flight(
            "_memory_check_thread", self.maybe_warn_on_memory,
            "OrchestratorDaemon-memory-check", enabled,
        )

    def _start_background_google_trends_refresh(self) -> None:
        """Run ``maybe_refresh_google_trends`` on a single-flight daemon
        thread so its downloads never block the timer loop. Never raises."""
        try:
            enabled = bool(getattr(settings, "GOOGLE_TRENDS_ENABLED", False))
        except Exception:  # noqa: BLE001 - CONSTRAINT #6
            return
        self._start_single_flight(
            "_trends_thread", self.maybe_refresh_google_trends,
            "OrchestratorDaemon-google-trends", enabled,
        )

    def _start_background_weekly_digest(self) -> None:
        """Run ``maybe_dispatch_weekly_digest`` on a single-flight daemon
        thread (it parses state_snapshot.json and sends alerts with per-channel
        timeouts), so it never blocks the timer loop. Never raises."""
        try:
            enabled = bool(getattr(settings, "WEEKLY_DIGEST_ENABLED", False))
        except Exception:  # noqa: BLE001 - CONSTRAINT #6
            return
        self._start_single_flight(
            "_digest_thread", self.maybe_dispatch_weekly_digest,
            "OrchestratorDaemon-weekly-digest", enabled,
        )

    @staticmethod
    def _cycle_thread_prefix(run_id: str) -> str:
        return f"{_CYCLE_THREAD_PREFIX}{run_id[:8]}"

    def _run_cycle_coroutine(self, run_id: str, coro: Any,
                             join_report: Optional[dict] = None) -> Any:
        """``asyncio.run(coro)`` with a BOUNDED wait for the cycle's threads.

        ``asyncio.run`` ends by joining the default executor for up to 300 s
        (``asyncio.constants.THREAD_JOIN_TIMEOUT``), including threads whose
        ``wait_for`` already timed out, so one wedged step or fetch kept the
        run slot busy (POST /run -> 409) for up to 5 more minutes. Here the
        loop gets its own named executor; after the coroutine returns or
        raises, its threads are joined for at most
        ``settings.DAEMON_CYCLE_THREAD_JOIN_SECONDS`` in total and any still
        running are left behind. That is safe because the cycle is already
        closed (``pipeline/cycle_abandon.py``): a leftover thread writes nothing
        durable. Exceptions from ``coro`` propagate unchanged.

        ``join_report`` (optional out-param): when given, its
        ``"threads_left_alive"`` key is set to what ``_join_cycle_threads``
        measured -- an int, or None when it could not measure -- even when
        ``coro`` raised, so the caller can tell whether a leftover thread may
        still be touching the shared warm engines.
        """
        prefix = self._cycle_thread_prefix(run_id)
        executor = concurrent.futures.ThreadPoolExecutor(thread_name_prefix=prefix)
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            loop.set_default_executor(executor)
            return loop.run_until_complete(coro)
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:  # noqa: BLE001 - cleanup must not mask the cycle's own outcome
                logger.warning("Run %s: event-loop cleanup failed", run_id, exc_info=True)
            finally:
                executor.shutdown(wait=False, cancel_futures=True)
                alive_count = self._join_cycle_threads(run_id, prefix)
                if join_report is not None:
                    join_report["threads_left_alive"] = alive_count
                asyncio.set_event_loop(None)
                loop.close()

    def _join_cycle_threads(self, run_id: str, prefix: str) -> Optional[int]:
        """Join this cycle's executor threads within the configured budget;
        log the ones left running. Returns how many are still alive, or None
        when that could not be measured (an unknown, not 0). Never raises."""
        try:
            budget = max(0.0, float(settings.DAEMON_CYCLE_THREAD_JOIN_SECONDS))
            deadline = time.monotonic() + budget
            for thread in [t for t in threading.enumerate() if t.name.startswith(prefix)]:
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
            alive = sorted(t.name for t in threading.enumerate() if t.name.startswith(prefix) and t.is_alive())
            if alive:
                logger.warning(
                    "Run %s: %d worker thread(s) still running after %.0fs; freeing "
                    "the run slot anyway. The cycle is closed, so they write nothing "
                    "more (pipeline/cycle_abandon.py): %s",
                    run_id, len(alive), budget, ", ".join(alive),
                )
            return len(alive)
        except Exception:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning("Run %s: could not join its worker threads", run_id, exc_info=True)
            return None

    def abandoned_threads_alive(self) -> Optional[int]:
        """Worker threads of FINISHED cycles that are still running (left behind
        by a timeout). Measured from ``threading.enumerate()``; None (not 0)
        when it could not be measured. Never raises."""
        try:
            with self._lock:
                current = self._current_run_id
            current_prefix = self._cycle_thread_prefix(current) if current else None
            return sum(
                1 for t in threading.enumerate()
                if t.name.startswith(_CYCLE_THREAD_PREFIX) and t.is_alive()
                and not (current_prefix and t.name.startswith(current_prefix))
            )
        except Exception:  # noqa: BLE001
            return None

    def _run_one_cycle(self, run_id: str, reason: str, mode: str = "full") -> None:
        # Durable RUNNING row first, so a run killed by a restart (the
        # shutdown budget is far shorter than a cycle) still leaves a
        # pipeline_runs row; the next start() marks it interrupted. Written
        # here on the run thread -- outside self._lock, never delaying POST
        # /run -- and in the same thread as (so always before) this run's
        # final record_run upsert. Best-effort: never blocks the run.
        with self._lock:
            placeholder = self._run_history.get(run_id)
        if placeholder is not None:
            self._persist_run_started(placeholder)
        started_at = datetime.now(timezone.utc)
        state: RunState
        error: Optional[str]
        # Only the automatic interval timer honors the cross-cycle
        # data-freshness gate (DATA_FRESHNESS_TTL_SECONDS). Every other trigger
        # -- a manual "Run Pipeline", an on-demand API call, a dry-run -- forces
        # a real refresh so the operator's explicit action is never silently
        # skipped as "data still fresh".
        force = reason != "interval"
        join_report: dict = {}
        try:
            self._run_cycle_coroutine(
                run_id,
                main_orchestrator._main_body(
                    self.effective_dry_run,
                    strict=self._strict,
                    engines=self._engines,
                    data_engine=self._data_engine,
                    mode=mode,
                    force=force,
                ),
                join_report=join_report,
            )
            state = RunState.SUCCEEDED
            error = None
        except main_orchestrator.PipelineFatalError as exc:
            state = RunState.FAILED
            error = str(exc)
            logger.error("Run %s FAILED (PipelineFatalError): %s", run_id, exc)
        except Exception as exc:  # belt-and-suspenders: an unexpected bug must
            # never kill the daemon or leave it stuck "running" forever --
            # this is the core daemon-survives-a-crash property this whole
            # redesign exists for.
            state = RunState.FAILED
            error = f"unexpected: {exc}"
            logger.critical(
                "Run %s FAILED (unexpected exception): %s", run_id, exc, exc_info=True,
            )

        finished_at = datetime.now(timezone.utc)
        duration_seconds = (finished_at - started_at).total_seconds()

        # Snapshot the pipeline's final progress state (reporting/progress.py)
        # at cycle-completion time. read_progress() never raises (dead-letter
        # by its own contract), but the dataclass-to-dict conversion + ISO
        # serialization below is wrapped defensively anyway so a snapshotting
        # bug can NEVER affect whether this run is recorded as
        # SUCCEEDED/FAILED (CONSTRAINT #6) -- a periodic mid-run stamp was
        # explicitly called out as a "bonus, not required" by the progress
        # instrumentation task; this end-of-cycle snapshot satisfies the
        # baseline requirement.
        progress_snapshot: Optional[dict] = None
        try:
            _state = read_progress()
            if _state is not None:
                progress_snapshot = {
                    # Overwritten with the daemon's own run_id -- see the
                    # RunRecord.progress field comment above for why.
                    "run_id": run_id,
                    "state": _state.state,
                    "stage": _state.stage,
                    "stage_index": _state.stage_index,
                    "stage_total": _state.stage_total,
                    "symbols_done": _state.symbols_done,
                    "symbols_total": _state.symbols_total,
                    "percent": _state.percent,
                    "message": _state.message,
                    "started_at": _state.started_at.isoformat(),
                    "updated_at": _state.updated_at.isoformat(),
                }
        except Exception as _progress_exc:  # pragma: no cover - defensive only
            logger.debug(
                "Run %s: could not snapshot progress.json (%s); "
                "RunRecord.progress will be None.", run_id, _progress_exc,
            )
            progress_snapshot = None

        record = RunRecord(
            run_id=run_id,
            state=state,
            mode=mode,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration_seconds,
            error=error,
            reason=reason,
            progress=progress_snapshot,
        )

        # A step that timed out can leave its executor thread running past the
        # join budget. pipeline/cycle_abandon.py stops its durable writes, but
        # it still mutates the shared in-memory warm engines (e.g. the
        # MacroEngine's persistent HMM detector sets its feature stats before
        # its model during fit()) that the NEXT cycle would reuse. Replace them
        # BEFORE freeing the run slot so no later cycle can see a half-mutated
        # engine; the leftover thread keeps its own references to the old ones.
        # None (could not measure) is treated as unknown: no rebuild.
        threads_left_alive = join_report.get("threads_left_alive")
        if isinstance(threads_left_alive, int) and threads_left_alive > 0:
            self._rebuild_warm_engines(run_id, threads_left_alive)

        with self._lock:
            # Overwrite the RUNNING placeholder inserted by trigger_run() in
            # place -- run_id is already in _run_order from that call, so no
            # second append/eviction pass is needed here.
            self._run_history[run_id] = record
            self._current_run_id = None
            # Counted under the same lock that frees the slot, so shutdown()
            # never sees "no run in flight" without also seeing this write.
            self._pending_history_writes += 1

        # Best-effort persist to the durable pipeline_runs table (desktop/
        # run_history_store.py) so the Pipeline Dashboard's run-history table
        # survives a daemon restart instead of being capped at the in-memory
        # ring above. Done AFTER the run slot is freed, so a locked or slow
        # SQLite write can never hold POST /run at 409. Lazy import (avoids a
        # DB import at module load time). A DB hiccup here must never crash
        # the daemon or affect this run's already-decided SUCCEEDED/FAILED
        # state -- only the durable table lags.
        try:
            self._get_run_history_store().record_run(record)
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning(
                "Run %s: failed to persist run history to DB (%s); "
                "the run's %s state is unaffected -- only the durable "
                "history table lags.", run_id, exc, state.value,
            )
        finally:
            with self._lock:
                self._pending_history_writes -= 1

        # One memory line per cycle (and an alert if it is high). After the run
        # slot is freed, so it never delays the next POST /run. Never raises.
        self.maybe_warn_on_memory(context=f"after run {run_id}")

    def _get_run_history_store(self) -> Any:
        """The daemon's one write-mode ``RunHistoryStore``, built on first
        use under its own lock (a trigger and a finishing run can both reach
        here). Lazy import keeps the DB off module import. Raises on failure;
        every caller is best-effort."""
        with self._run_history_store_lock:
            if self._run_history_store is None:
                from desktop.run_history_store import RunHistoryStore

                self._run_history_store = RunHistoryStore()
            return self._run_history_store

    def _persist_run_started(self, record: RunRecord) -> None:
        """Best-effort RUNNING row for an accepted run. Never raises."""
        try:
            self._get_run_history_store().record_started(record)
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning(
                "Run %s: could not write its RUNNING row to the run-history DB "
                "(%s); the run proceeds, but a restart before it finishes "
                "would leave no pipeline_runs row.", record.run_id, exc,
            )

    def _mark_interrupted_runs(self) -> None:
        """At start(): mark ``running`` pipeline_runs rows left by a previous
        process (killed mid-cycle) as ``interrupted``. Runs this process
        already accepted -- the Control API is served before start() -- are
        excluded. Best-effort; never raises."""
        try:
            with self._lock:
                own = list(self._run_history)
            # started_before: a POST /run landing between the snapshot above
            # and the UPDATE starts after self._started_at, so it is skipped.
            changed = self._get_run_history_store().mark_interrupted(
                exclude_run_ids=own, started_before=self._started_at,
            )
            if changed:
                logger.warning(
                    "OrchestratorDaemon: marked %d run(s) left RUNNING by a previous "
                    "daemon process as interrupted in pipeline_runs.", changed,
                )
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning(
                "OrchestratorDaemon: could not mark leftover RUNNING runs as "
                "interrupted (%s); they keep showing 'running' in run history.", exc,
            )

    @staticmethod
    def _ensure_paper_lab_ledger() -> None:
        """Create and seed the separate paper-lab ledger if it does not exist
        yet (execution/paper_lab_ledger.py), so the Paper Broker screen shows
        it before the lab's first trade. Seeds PAPER_LAB_STARTING_CASH once,
        never re-seeds, places no orders. Paper only. Best-effort; never raises."""
        try:
            from execution.paper_lab_ledger import ensure_lab_ledger

            if not ensure_lab_ledger():
                logger.info("OrchestratorDaemon: paper-lab ledger not opened (disabled or unavailable).")
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning("OrchestratorDaemon: could not ensure the paper-lab ledger: %s", exc)

    @staticmethod
    def _ensure_paper_agent_ledger() -> None:
        """Create and seed the agent-test ledger if it does not exist yet
        (execution/paper_agent_ledger.py). Seeds 2 x PAPER_AGENT_ARM_CASH once,
        never re-seeds, places no orders. Paper only. Best-effort; never raises."""
        try:
            from execution.paper_agent_ledger import ensure_agent_ledger

            if not ensure_agent_ledger():
                logger.info("OrchestratorDaemon: agent-test ledger not opened (disabled or unavailable).")
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning("OrchestratorDaemon: could not ensure the agent-test ledger: %s", exc)

    @staticmethod
    def _ensure_paper_sleeves_ledger() -> None:
        """Create and seed the separate paper-sleeves ledger if it does not
        exist yet (execution/paper_sleeves_ledger.py). Seeds
        PAPER_SLEEVES_STARTING_CASH once, never re-seeds, places no orders and
        does not route anything (the sleeves keep the main account until the
        switch). Logs the switch state once. Paper only. Best-effort; never raises."""
        try:
            from execution import paper_sleeves_ledger as _psl

            if not _psl.ensure_sleeves_ledger():
                logger.info("OrchestratorDaemon: paper-sleeves ledger not opened (disabled or unavailable).")
            sd = _psl.switch_date()
            logger.info(
                "OrchestratorDaemon: paper-sleeves ledger switch date %s.",
                sd.isoformat() if sd else "not set (sleeves trade the main account)",
            )
            # The date has passed with no switch marker: say so loudly (the
            # sleeve runners record it on their first cycle on or after it).
            overdue = _psl.switch_overdue_warning()
            if overdue:
                logger.warning("OrchestratorDaemon: %s", overdue)
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning("OrchestratorDaemon: could not ensure the paper-sleeves ledger: %s", exc)

    @staticmethod
    def _ensure_live_trade_proposals_table() -> None:
        """Create the ``live_trade_proposals`` table if missing, so the
        read-only API processes that poll it (``pilots/live_trade_proposals.py``)
        find it instead of logging "no such table". A write-mode store's
        constructor runs ``create_all`` (idempotent). Best-effort; never raises."""
        try:
            from execution.live_trade_proposals_store import LiveTradeProposalStore

            store = LiveTradeProposalStore()
            store.engine.dispose()
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning("OrchestratorDaemon: could not ensure the live_trade_proposals table: %s", exc)

    def _start_finbert_preload(self) -> None:
        """Load the FinBERT model on a background thread at start-up, so the
        first cycle does not pay the load (plus Hugging Face network checks)
        in the middle of its strategy step (review 2026-11-23). A cycle that
        needs the model first waits on the same lock instead of loading it
        twice. Skipped on synthetic data and when FINBERT_ENABLED is off.
        Never raises."""
        try:
            if not getattr(settings, "FINBERT_ENABLED", False):
                return
            if data_engine.is_synthetic_provider(self._data_engine):
                return

            def _preload() -> None:
                try:
                    from signals.news_catalyst import _get_finbert_pipeline
                    _get_finbert_pipeline()
                except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
                    logger.info("FinBERT preload failed (%s); the first cycle loads it.", exc)

            threading.Thread(target=_preload, name="finbert-preload", daemon=True).start()
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
            logger.info("FinBERT preload not started (%s).", exc)

    def _rebuild_warm_engines(self, run_id: str, threads_left_alive: int) -> None:
        """Replace ``self._data_engine`` and ``self._engines`` with fresh
        instances because ``threads_left_alive`` threads of run ``run_id`` may
        still be mutating the old ones. On failure ``self._engines`` is set to
        None, so ``main_orchestrator._main_body`` builds fresh engines per
        cycle instead of reusing possibly-corrupted ones. Never raises."""
        try:
            new_data_engine = self._build_data_engine()
            new_engines = main_orchestrator.EngineContext.build(data_engine=new_data_engine)
            self._data_engine = new_data_engine
            self._engines = new_engines
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
            self._engines = None
            logger.error(
                "Run %s: %d worker thread(s) were left running, so the warm "
                "engines were dropped, but rebuilding them failed (%s); later "
                "cycles build their own engines until the daemon restarts.",
                run_id, threads_left_alive, exc, exc_info=True,
            )
            return
        logger.warning(
            "Run %s: rebuilt the warm engines because %d worker thread(s) were "
            "left running and may still be mutating the old ones.",
            run_id, threads_left_alive,
        )

    # ------------------------------------------------------------------
    # Interval timer
    # ------------------------------------------------------------------

    def _new_timer_thread(self) -> threading.Thread:
        return threading.Thread(
            target=self._timer_loop, name="OrchestratorDaemon-timer", daemon=True,
        )

    def set_interval(self, interval_seconds: int) -> None:
        """Change the daemon's internal timer cadence LIVE, without a
        restart. Raises ``ValueError`` (via ``settings.validate_interval_seconds``)
        on an invalid value -- callers translate that into their own error
        response (e.g. HTTP 422); no daemon state is mutated on a rejected
        value.

        ``start()`` only creates the timer thread when ``interval_seconds >
        0`` at startup, so a daemon started at 0 (on-demand only) has no
        thread to wake -- this method creates one on demand if none exists
        yet, for either a zero or nonzero target value, so a later
        ``set_interval`` call always has a thread to signal.

        Thread creation happens under ``self._lock`` (so two concurrent
        ``set_interval`` calls can never both create a thread), but
        ``thread.start()`` itself happens OUTSIDE the lock, mirroring
        ``trigger_run``'s own worker-thread pattern.
        """
        interval_seconds = validate_interval_seconds(interval_seconds)
        thread_to_start: Optional[threading.Thread] = None
        with self._lock:
            if interval_seconds == self._interval_seconds and self._timer_thread is not None:
                # Saving the same value (PUT /automation/schedule/interval
                # always calls this) must not wake the timer: the loop would
                # re-enter its wait, which is harmless now that waits are
                # measured from _last_tick, but there is nothing to do.
                logger.debug(
                    "OrchestratorDaemon interval unchanged (%s seconds); timer not woken.",
                    interval_seconds,
                )
                return
            self._interval_seconds = interval_seconds
            if self._timer_thread is None:
                self._stop_event.clear()
                thread_to_start = self._new_timer_thread()
                self._timer_thread = thread_to_start
        if thread_to_start is not None:
            thread_to_start.start()
        # Wake a loop that's already parked/waiting on the OLD interval so
        # the new cadence takes effect immediately rather than after the old
        # interval elapses. The loop then waits the NEW interval measured
        # from its last tick (_next_interval_wait), not a full interval from
        # now. A no-op if the thread was just created above (its first action
        # is to clear this event and re-read the interval anyway).
        self._wake_event.set()
        logger.info("OrchestratorDaemon interval changed to %s seconds.", interval_seconds)

    # ------------------------------------------------------------------
    # Cross-process settings hot-reload
    # ------------------------------------------------------------------

    def maybe_refresh_settings(
        self, *, path: Optional[Any] = None
    ) -> Optional[runtime_flags.ApplyReport]:
        """Re-apply ``output/runtime_flags.json`` onto this process's live
        ``settings`` singleton if the store has changed since the last check.

        The honest scope of what this buys: a settings-store write served by
        THIS SAME process (e.g. ``PILOTS_API_ENABLED=True`` hosting
        ``api/pilots_api.py`` inside the daemon) already applies immediately
        via ``runtime_flags_writer.write_override()``'s own in-process
        re-apply — this method exists for the write served by a DIFFERENT
        process (the far more common topology, where ``pilots_api.py`` runs
        standalone). Called periodically, on a poll interval, by the
        standalone entrypoint (``desktop/orchestrator_daemon.py``), AND from
        ``_timer_loop`` below on every wake -- both call sites gate the call
        on ``settings.RUNTIME_FLAGS_REFRESH_ENABLED`` themselves rather than
        this method checking it internally, so a caller that forgets the
        gate would silently poll/apply the store regardless of the flag;
        this method itself stays free of any opinion about polling cadence
        or whether cross-process refresh is wanted at all.

        Deferred (returns ``None``, no-op) while a pipeline cycle is in
        flight — a value changing mid-cycle must not partially apply and
        leave the cycle reading a mix of old and new settings; the next poll
        tick picks it up once idle. This is a best-effort deferral, not a
        hard guarantee (a cycle could start in the narrow window between the
        ``is_running`` check and the apply below) — acceptable, since the
        thing being guarded against is a long JSON-file read racing a run's
        *start*, not a run reading a genuinely torn value.

        One ``os.stat()`` per call; the ``(mtime_ns, size)`` pair is compared
        against the last-seen value under ``self._lock`` so two overlapping
        calls (there is only ever one caller today, but this method makes no
        assumption about that) can never both decide the file "changed" and
        both pay the cost of re-validating and re-applying the same content.
        A change triggers exactly one ``runtime_flags.apply_overrides()``
        call, done OUTSIDE the lock (file I/O and pydantic validation have no
        business holding a lock this class's run-triggering methods also
        need).

        ``ON_CHANGE_HOOKS``: a bare ``setattr`` is not enough for
        ``ORCHESTRATOR_INTERVAL_SECONDS`` specifically — ``_timer_loop``
        reads ``self._interval_seconds``, captured at thread-start time, and
        never re-reads ``settings`` on its own — so when that key is among
        the ones ``apply_overrides()`` actually applied, this method also
        calls ``self.set_interval()`` with the new value so the running
        timer thread picks up the change instead of the write silently
        becoming a permanent no-op until the daemon restarts -- only when
        the value differs from the live cadence, because ``apply_overrides``
        reports every valid store key, changed or not, and a redundant
        ``set_interval`` wakes the timer and restarts its interval wait.

        Deletes: a key applied from the store on an earlier pass that is no
        longer in it (another process's ``delete_override``, or the file
        removed) is reverted to its ``.env``/env/default baseline with
        ``runtime_flags_writer.restore_baselines`` -- the same revert
        ``delete_override`` does in its own process. A reverted
        ``ORCHESTRATOR_INTERVAL_SECONDS`` goes through the same hook.

        Never raises (CONSTRAINT #6) — a stat failure, a corrupt store, or a
        hook error all degrade to "try again next tick," logged, never
        propagated into the caller's polling loop.
        """
        try:
            if self.is_running:
                return None

            resolved = runtime_flags.store_path(path)
            try:
                stat_result = resolved.stat()
                current = (stat_result.st_mtime_ns, stat_result.st_size)
            except FileNotFoundError:
                current = None

            with self._lock:
                seed_path, seed_keys = self._import_time_store_seed
                if seed_path is not None:
                    self._import_time_store_seed = (None, set())
                    if seed_path == str(resolved):
                        self._store_applied_keys |= seed_keys
                if current == self._last_seen_store_stat:
                    return None
                self._last_seen_store_stat = current

            if current is None:
                # The store doesn't exist (never did, or was removed) --
                # nothing to apply, but every key it used to override is now
                # gone and reverts to its baseline. Still worth recording the
                # transition above so a file that later appears is correctly
                # detected as "changed" on some future tick.
                self._revert_removed_store_keys(set())
                return None

            try:
                report = runtime_flags.apply_overrides(settings, path=path)
            except Exception:
                # Forget the stat so the next tick retries this same content
                # instead of treating it as already applied.
                with self._lock:
                    self._last_seen_store_stat = _STORE_UNCHECKED
                raise

            if report.error is None:
                # Keys still present in the store, applied or not. A key that
                # is present but now invalid/env-pinned keeps whatever value
                # the read path leaves live; only a key that is GONE reverts.
                present = (
                    set(report.applied)
                    | set(report.skipped_bootstrap)
                    | set(report.skipped_env_pinned)
                    | set(report.skipped_unknown)
                    | set(report.skipped_invalid)
                )
                self._revert_removed_store_keys(present, applied=set(report.applied))

            if "ORCHESTRATOR_INTERVAL_SECONDS" in report.applied:
                self._apply_interval_from_store(report.applied["ORCHESTRATOR_INTERVAL_SECONDS"])

            return report
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6, never break the poller
            logger.warning(
                "maybe_refresh_settings: unexpected failure (%s); will retry "
                "next tick.", type(exc).__name__, exc_info=True,
            )
            return None

    def _revert_removed_store_keys(
        self, present: set[str], *, applied: Optional[set[str]] = None
    ) -> None:
        """Revert every key applied from the store on an earlier pass that is
        no longer in it (another process ran ``delete_override``, or the file
        was removed) to its ``.env``/env/default baseline, via the writer's
        ``restore_baselines`` (the same revert ``delete_override`` does).
        Then remember ``applied`` (plus still-present keys tracked before) as
        the keys to watch next time. Never raises; never logs a value."""
        try:
            with self._lock:
                previous = set(self._store_applied_keys)
                self._store_applied_keys = (previous & present) | set(applied or ())
            removed = previous - present
            if not removed:
                return
            import runtime_flags_writer

            outcomes = runtime_flags_writer.restore_baselines(sorted(removed), target=settings)
            reverted = sorted(
                k for k, v in outcomes.items() if v == runtime_flags_writer.BASELINE_REVERTED
            )
            if reverted:
                logger.info(
                    "maybe_refresh_settings: reverted %d key(s) removed from the "
                    "runtime settings store to their .env/default value: %s",
                    len(reverted), ", ".join(reverted),
                )
            if "ORCHESTRATOR_INTERVAL_SECONDS" in reverted:
                self._apply_interval_from_store(settings.ORCHESTRATOR_INTERVAL_SECONDS)
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning(
                "maybe_refresh_settings: could not revert keys removed from the "
                "store (%s); they keep their old value until restart.",
                type(exc).__name__,
            )

    def _apply_interval_from_store(self, new_interval: Any) -> None:
        """ON_CHANGE hook for ``ORCHESTRATOR_INTERVAL_SECONDS``: push a
        store-sourced value to the live timer, but only when it differs from
        the current cadence -- ``apply_overrides`` reports EVERY valid store
        key as applied, not only changed ones, and an unconditional
        ``set_interval`` sets ``_wake_event``, which restarts the timer's
        full interval wait on every unrelated store write. Never raises."""
        try:
            with self._lock:
                unchanged = new_interval == self._interval_seconds
            if unchanged:
                return
            try:
                self.set_interval(new_interval)
            except ValueError as exc:
                # Genuinely reachable, not a defensive-only guard: the field
                # itself carries no @field_validator (it's a plain `int` --
                # see settings.py), so apply_overrides() accepts any integer,
                # while set_interval() enforces the stricter "0 or [60,
                # 86400]" business rule via validate_interval_seconds(). The
                # same gap exists on the established write path for this
                # field (api/pilots_api.py's set_automation_interval writes to
                # .env unconditionally and only degrades its OWN `applies` to
                # "next_daemon_restart" when the live-apply rejects the value)
                # -- this hook matches that existing, honest behavior: the
                # setting is durably applied, the running timer keeps its old
                # cadence, and both facts are logged rather than one silently
                # winning.
                logger.warning(
                    "maybe_refresh_settings: ORCHESTRATOR_INTERVAL_SECONDS "
                    "changed to %r but the live timer rejected it (%s); "
                    "the setting is applied, the running timer is not.",
                    new_interval, exc,
                )
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning(
                "maybe_refresh_settings: interval hook failed (%s).", type(exc).__name__,
            )

    def maybe_alert_on_pipeline_stall(self) -> None:
        """Read-only stall watchdog for a wedged pipeline cycle.

        2026-08 fix: a real incident showed a cycle can wedge in a single
        stage (an unbounded synchronous call blocking a background thread
        forever -- see docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md)
        with NOTHING surfacing that fact. ``_run_one_cycle`` runs on its own
        thread, separate from this one, so the daemon's Control/Pilots APIs
        stay fully responsive throughout a wedge -- which is exactly why it
        went unnoticed for 2.5 days: nothing else looked broken.

        Deliberately alert-only, gated on ``settings.PIPELINE_STALL_ALERT_ENABLED``
        (default True): this never cancels the wedged cycle or restarts this
        process. Forcibly killing a mid-flight cycle risks corrupting partial
        state, and this process also hosts the Control/Pilots APIs the webapp
        depends on -- turning every future stall into a guaranteed outage
        would trade one problem for a worse one. ``observability.alerts.send_alert``'s
        own ``dedup_key``/``settings.ALERT_DEDUP_WINDOW_SECONDS`` mechanism
        means a persisting stall re-fires as a periodic reminder rather than
        going silent forever after the first alert.

        Run on the single-flight ``_start_background_stall_check`` thread from
        each ``_timer_loop`` wake, from ``_wait_for_interval_overrun``'s poll
        while an interval cycle is still in flight, AND from ``trigger_run``
        (self-gates internally, like ``maybe_refresh_google_trends``) -- ``settings.ORCHESTRATOR_INTERVAL_SECONDS``
        defaults to 0 (on-demand only), where ``_timer_loop`` parks on an
        untimed wait and would otherwise never get a periodic chance to check.
        """
        if not settings.PIPELINE_STALL_ALERT_ENABLED:
            return
        try:
            state = read_progress()
            if state is None or state.state != "running":
                return
            age = state.age_seconds()
            if age < settings.PIPELINE_STALL_ALERT_SECONDS:
                return
            from observability.alerts import send_alert
            send_alert(
                "WARNING",
                f"Pipeline cycle {state.run_id!r} has been stuck in stage "
                f"'{state.stage}' ({state.symbols_done}/{state.symbols_total} "
                f"symbols) for {age:.0f}s with no progress update -- it may be "
                "wedged on an unbounded blocking call. See "
                "docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md.",
                dedup_key="pipeline_stall",
            )
        except Exception:  # noqa: BLE001 - CONSTRAINT #6, this check must never break the caller
            logger.warning("maybe_alert_on_pipeline_stall: unexpected failure", exc_info=True)


    def maybe_warn_on_memory(self, context: str = "timer wake") -> Optional[str]:
        """Read-only memory watch for the daemon process and its host.

        Added 2026-11-25 after the 16 GB Mac mini ran out of RAM
        (docs/known_issues/mac_mini_ram_exhaustion_2026_11.md). Logs one INFO
        line with this process's RSS and the host's available memory, a second
        with the apps holding the most memory (macOS), and
        fires a WARNING alert (``dedup_key='daemon_memory'``, so a lasting
        problem re-fires as a periodic reminder, not every wake) when RSS is
        above ``DAEMON_MEMORY_WARN_RSS_GB``, available memory is below
        ``DAEMON_MEMORY_WARN_AVAILABLE_GB`` or macOS reports critical memory
        pressure. Like the stall watchdog it never restarts the daemon or
        cancels a cycle: this process also serves the APIs the webapp needs,
        and killing it would turn a warning into an outage.

        Returns the warning text when one fired (tests), else None. Never
        raises (CONSTRAINT #6). A value it cannot read is reported as
        unavailable, never as 0 (CONSTRAINT #4).
        """
        try:
            if not settings.DAEMON_MEMORY_GUARD_ENABLED:
                return None
            from shared.memory_guard import (GIB, process_rss_bytes, read_snapshot,
                                             top_memory_users)
            rss = process_rss_bytes()
            snap = read_snapshot()
            rss_text = "unavailable" if rss is None else f"{rss / GIB:.2f} GiB"
            host_text = "host memory unavailable" if snap is None else snap.describe()
            logger.info("Daemon memory (%s): RSS %s; %s", context, rss_text, host_text)
            # Which apps hold the memory, so a cycle slowed by swapping can be explained
            # afterwards. Its own line: tools parse the one above.
            users = top_memory_users()
            users_text = "; ".join(u.describe() for u in users) if users else "unavailable"
            logger.info("Memory by app (%s), compressed pages included: %s", context, users_text)

            problems = []
            rss_limit = float(settings.DAEMON_MEMORY_WARN_RSS_GB)
            if rss is not None and rss / GIB > rss_limit:
                problems.append(f"daemon RSS {rss / GIB:.2f} GiB is above "
                                f"DAEMON_MEMORY_WARN_RSS_GB={rss_limit:g}")
            floor = float(settings.DAEMON_MEMORY_WARN_AVAILABLE_GB)
            if snap is not None and floor > 0 and snap.available_gib < floor:
                problems.append(f"host has only {snap.available_gib:.2f} GiB available "
                                f"(DAEMON_MEMORY_WARN_AVAILABLE_GB={floor:g})")
            if snap is not None and snap.pressure_level is not None and snap.pressure_level >= 4:
                problems.append("macOS memory pressure is critical")
            if not problems:
                return None
            message = (f"Memory warning ({context}): " + "; ".join(problems)
                       + f". Host: {host_text}. Biggest users: {users_text}. Close heavy jobs (test suites, builds, extra "
                       "agent sessions) or restart the daemon if its RSS keeps growing. See "
                       "docs/known_issues/mac_mini_ram_exhaustion_2026_11.md.")
            logger.warning(message)
            from observability.alerts import send_alert
            send_alert("WARNING", message, dedup_key="daemon_memory")
            return message
        except Exception:  # noqa: BLE001 - CONSTRAINT #6, this check must never break the caller
            logger.warning("maybe_warn_on_memory: unexpected failure", exc_info=True)
            return None

    def maybe_refresh_google_trends(self) -> None:
        """Download, store and stitch Google Trends data for the terms that are due.

        Gated by ``settings.GOOGLE_TRENDS_ENABLED``. Never raises.

        **Which terms.** The tracked universe (``_google_trends_universe``),
        not ``DEFAULT_TICKERS`` alone. A term is due when its last download
        attempt is older than ``GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS`` (default
        168 h: about once a week per term; see ``_google_trends_due_terms``).
        Each pass takes at most ``GOOGLE_TRENDS_MAX_TERMS_PER_PASS`` due terms,
        oldest attempt first, and no more than the hourly cap
        (``ceil(universe / interval_hours) + 1`` starts, counted from
        ``trends_download_batches`` over the last 55 minutes, so two passes can
        start up to twice that in one clock hour), so a large universe trickles out evenly over
        the week instead of bursting. This method runs once per timer wake (the
        orchestrator cycle, hourly by default), so the hourly cap is also about
        the per-pass count.

        **Schedule survives restarts.** "Last downloaded" comes from the
        ``trends_download_batches`` table, not from process memory. The old
        in-memory throttle refetched everything on every daemon start (three
        passes in one day were seen in the live DB).

        **One batch per term per pass.** The windows fetched together share a
        ``batch_id`` and are recorded with their status. Only a *complete*
        batch (every planned window returned) is stitched. The batch row, its
        raw windows and the stitch (replacing the term's stored series, so no
        older, differently-scaled days are left behind) are written in one
        transaction. One pytrends client is built per pass and shared by its
        terms; a client that cannot be built stops the pass like a 429. Raw rows are pruned to the
        newest ``GOOGLE_TRENDS_RAW_RETENTION_BATCHES`` complete batches.

        If the client's 429 cooldown opens, the pass stops. The terms not
        reached stay due and are picked up on a later wake.

        **Incremental refresh** (``GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED``,
        default off). A due term whose full download is younger than its own
        period (between half of ``GOOGLE_TRENDS_FULL_REFRESH_DAYS`` and all of
        it, staggered per term) downloads only its newest window
        (1 request instead of 6) and splices it onto the stored series
        (``GoogleTrendsStitcher.splice_newest_window``); see
        ``_google_trends_refresh_kind`` for the rule. Which terms are due,
        and the rate-limit handling, are the same for both kinds. Google
        allows about 36 full downloads a day, about 109 terms were tracked
        in 2026-11, so full-only refreshes left each term about 3 days apart
        (``docs/known_issues/google_trends_rate_limit_phase_lock_2026_11.md``).
        """
        if not getattr(settings, "GOOGLE_TRENDS_ENABLED", False):
            return

        try:
            import pandas as pd

            from data.google_trends_client import (
                build_client,
                fetch_windows,
                is_in_cooldown,
                plan_windows,
            )
            from data.trends_stitcher import GoogleTrendsStitcher
            from data.trends_store import (
                BATCH_COMPLETE,
                BATCH_FAILED,
                BATCH_KIND_FULL,
                BATCH_KIND_INCREMENTAL,
                BATCH_PARTIAL,
                RATE_LIMIT_REASON,
                TrendsStore,
                batch_window_id,
                new_batch_id,
            )

            store = self._trends_store
            if store is None:
                store = TrendsStore()
                self._trends_store = store

            # The batch table stores naive UTC datetimes (SQLite DateTime has
            # no time zone), so every comparison here is naive UTC too.
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            interval_hours = float(settings.GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS)
            # br15-005: 55 minutes, not 60. Wakes come about an hour apart and can
            # land a few seconds short of it, so a 60-minute window still saw the
            # previous pass's batches and the cap skipped this pass entirely.
            started_last_hour = store.count_batches_since(now - timedelta(minutes=55))
            if started_last_hour is None:
                # Cannot tell how many terms started this hour: fail closed
                # (CONSTRAINT #6) rather than risk a burst at Google.
                logger.warning(
                    "maybe_refresh_google_trends: could not count this hour's "
                    "downloads; skipping the pass."
                )
                return
            # Cheap check first: with the cap already used up (most wakes, and
            # every overrun poll), skip the universe build and last_attempts().
            # The cap comes from the universe size the last pass saw; a
            # universe that grew since can only raise the cap by a term or so,
            # which delays that one extra start by one pass at most.
            cached_size = self._trends_universe_size
            if cached_size is not None:
                cached_cap = _google_trends_hourly_cap(cached_size, interval_hours)
                if cached_cap is not None and started_last_hour >= cached_cap:
                    logger.debug(
                        "maybe_refresh_google_trends: hourly cap used up (%d of %d); "
                        "skipping the pass.", started_last_hour, cached_cap,
                    )
                    return

            universe = self._google_trends_universe()
            if not universe:
                return
            self._trends_universe_size = len(universe)

            due = _google_trends_due_terms(
                universe,
                store.last_attempts(),
                now,
                interval_hours=interval_hours,
                max_terms=int(settings.GOOGLE_TRENDS_MAX_TERMS_PER_PASS),
                hourly_cap=_google_trends_hourly_cap(len(universe), interval_hours),
                started_last_hour=started_last_hour,
            )
            if not due:
                return

            window_days = int(settings.GOOGLE_TRENDS_WINDOW_DAYS)
            overlap_days = int(settings.GOOGLE_TRENDS_OVERLAP_DAYS)
            end_dt = datetime.strptime(now.strftime("%Y-%m-%d"), "%Y-%m-%d")
            start_dt = end_dt - timedelta(days=365)
            start_date = start_dt.strftime("%Y-%m-%d")
            end_date = end_dt.strftime("%Y-%m-%d")
            windows_expected_full = len(plan_windows(start_dt, end_dt, window_days, overlap_days))
            # The incremental download asks for exactly the newest window.
            inc_start_dt = end_dt - timedelta(days=window_days)
            inc_start_date = inc_start_dt.strftime("%Y-%m-%d")
            windows_expected_inc = len(plan_windows(inc_start_dt, end_dt, window_days, overlap_days))

            incremental_on = bool(getattr(settings, "GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED", False))
            min_overlap_days = int(getattr(settings, "GOOGLE_TRENDS_INCREMENTAL_MIN_OVERLAP_DAYS", 30))
            kinds: dict[str, str] = {}
            if incremental_on:
                full_completes = store.last_full_completes()
                summary = store.stitched_summary()
                for sym in due:
                    # A term whose kind cannot be worked out gets a full
                    # download (today's behaviour); it never stops the pass.
                    try:
                        latest = store.latest_batch(sym, complete_only=False)
                        kinds[sym] = _google_trends_refresh_kind(
                            term=sym,
                            enabled=True,
                            last_full_complete=full_completes.get(sym),
                            stored_last_date=(summary.get(sym) or {}).get("last_date"),
                            latest_reason=(latest or {}).get("reason"),
                            now=now,
                            full_refresh_days=int(settings.GOOGLE_TRENDS_FULL_REFRESH_DAYS),
                            window_days=window_days,
                            min_overlap_days=min_overlap_days,
                        )
                    except Exception as kind_exc:  # noqa: BLE001
                        logger.warning(
                            "maybe_refresh_google_trends: could not choose a refresh kind "
                            "for %s (%s); doing a full download", sym, kind_exc,
                        )
            logger.info(
                "Google Trends refresh: %d due term(s) this pass (of %d tracked): %s",
                len(due), len(universe),
                ", ".join(
                    f"{sym} (incremental)" if kinds.get(sym) == BATCH_KIND_INCREMENTAL else sym
                    for sym in due
                ),
            )

            def _now() -> datetime:
                return datetime.now(timezone.utc).replace(tzinfo=None)

            # One pytrends client for the whole pass, built on the first term
            # that needs it (its constructor sends a cookie GET, which used to
            # go out unpaced once per term).
            client: Any = None

            # Each symbol is isolated in its own try/except so one bad symbol
            # (a malformed stitcher input, a transient DB write error, ...)
            # never aborts the remaining symbols in this pass -- matching this
            # repo's convention for per-ticker loops (see CLAUDE.md).
            for sym in due:
                # A cooldown left open by an earlier pass makes the client
                # return [] without sending anything. Stop before fetching so
                # the term is not recorded as a failed attempt it never made.
                if is_in_cooldown():
                    logger.warning(
                        "maybe_refresh_google_trends: rate-limit cooldown open; "
                        "stopping this pass before %s. Remaining terms stay due.",
                        sym,
                    )
                    break
                kind = kinds.get(sym, BATCH_KIND_FULL)
                windows_expected = (
                    windows_expected_inc if kind == BATCH_KIND_INCREMENTAL else windows_expected_full
                )
                stop_pass = False
                try:
                    batch_id = new_batch_id(kind)
                    started_at = _now()

                    stored_rows: Optional[list[dict]] = None
                    if kind == BATCH_KIND_INCREMENTAL:
                        # Read the stored series BEFORE the fetch, strictly: a
                        # DB error is an ordinary error (retried next pass, at
                        # no cost to Google), not a splice failure.
                        try:
                            stored_rows = store.get_stitched_series_strict(sym)
                        except Exception as read_exc:  # noqa: BLE001
                            reason = (
                                f"{STORED_SERIES_READ_FAILED}: "
                                f"{type(read_exc).__name__}: {read_exc}"
                            )[:500]
                            logger.warning(
                                "maybe_refresh_google_trends: %s for %s", reason, sym,
                            )
                            store.record_batch(
                                batch_id=batch_id, query_term=sym,
                                started_at=started_at, finished_at=_now(),
                                windows_expected=windows_expected, windows=[],
                                status=BATCH_FAILED, reason=reason,
                            )
                            continue

                    if client is None:
                        client = build_client()
                    if client is None:
                        result = None
                        client_error = "could not build a Google Trends client"
                        series_list: list = []
                        cut_short = False
                    else:
                        result = fetch_windows(
                            sym,
                            inc_start_date if kind == BATCH_KIND_INCREMENTAL else start_date,
                            end_date,
                            window_days=window_days, overlap_days=overlap_days,
                            client=client,
                        )
                        client_error = getattr(result, "client_error", None)
                        series_list = list(getattr(result, "windows", None) or [])
                        cut_short = bool(getattr(result, "cut_short", False))
                    finished_at = _now()

                    windows: list[tuple[str, list[dict]]] = []
                    clean_series: list = []
                    for series in series_list:
                        series = series.dropna()
                        if series.empty:
                            continue
                        idx = pd.to_datetime(series.index)
                        series = pd.Series(series.to_numpy(dtype=float), index=idx)
                        window_id = batch_window_id(batch_id, idx[0].date(), idx[-1].date())
                        windows.append((
                            window_id,
                            [{"date": d.date(), "value": float(v)} for d, v in series.items()],
                        ))
                        clean_series.append(series)

                    cooling_down = cut_short or is_in_cooldown()
                    stitched_rows: list[dict] = []
                    if client_error:
                        # No client (network down, pytrends failing to
                        # start): says nothing about the term. Recorded as a
                        # rate-limit stop so the term stays due at once, and
                        # the pass stops instead of burning every due term.
                        status = BATCH_FAILED
                        reason = f"{RATE_LIMIT_REASON}: client unavailable: {client_error}"[:500]
                        stop_pass = True
                    elif kind == BATCH_KIND_INCREMENTAL and windows_expected and len(windows) == windows_expected:
                        # Splice the newest window onto the stored series.
                        # A splice that cannot be scaled is a failed batch
                        # whose reason asks for a full download next.
                        try:
                            stored = GoogleTrendsStitcher.rows_to_series(stored_rows or [])
                            spliced, meta = GoogleTrendsStitcher.splice_newest_window(
                                stored, clean_series[-1], min_overlap_days=min_overlap_days,
                            )
                            stitched_rows = [
                                {"date": d.date(), "value": float(v)}
                                for d, v in spliced.dropna().items()
                            ]
                            if stitched_rows:
                                status = BATCH_COMPLETE
                                reason = json.dumps({"incremental": meta}, sort_keys=True)
                            else:
                                status = BATCH_FAILED
                                reason = f"{INCREMENTAL_SPLICE_FAILED}: splice produced no rows"
                        except Exception as splice_exc:  # noqa: BLE001
                            status = BATCH_FAILED
                            reason = (
                                f"{INCREMENTAL_SPLICE_FAILED}: {splice_exc}; full download next"
                            )[:500]
                    elif windows_expected and len(windows) == windows_expected:
                        # Stitch before recording, so a batch is only marked
                        # complete once its stitch exists. A stitch that
                        # raises (adjacent windows with no shared dates, or a
                        # degenerate seam inside the latest ASVI baseline:
                        # DegenerateSeamError) or comes back empty marks the
                        # batch failed and leaves the stored series alone.
                        try:
                            stitched = GoogleTrendsStitcher.stitch_multiple_intervals(
                                clean_series,
                                fail_on_degenerate_seam_within_days=_ASVI_BASELINE_GUARD_DAYS,
                            )
                            stitched_rows = [
                                {"date": d.date(), "value": float(v)}
                                for d, v in stitched.dropna().items()
                            ]
                            if stitched_rows:
                                status, reason = BATCH_COMPLETE, None
                            else:
                                status, reason = BATCH_FAILED, "stitch produced no rows"
                        except Exception as stitch_exc:  # noqa: BLE001
                            status = BATCH_FAILED
                            reason = f"stitch failed: {type(stitch_exc).__name__}: {stitch_exc}"[:500]
                    elif windows:
                        status = BATCH_PARTIAL
                        reason = f"{len(windows)} of {windows_expected} windows returned"
                        if cooling_down:
                            reason += f"; {RATE_LIMIT_REASON} opened"
                    elif not windows_expected:
                        status = BATCH_FAILED
                        reason = (
                            "no windows planned: GOOGLE_TRENDS_WINDOW_DAYS must be "
                            "greater than GOOGLE_TRENDS_OVERLAP_DAYS"
                        )
                    else:
                        status = BATCH_FAILED
                        reason = (
                            RATE_LIMIT_REASON if cooling_down
                            else "no data returned (or pytrends unavailable; see log)"
                        )

                    # The batch, its raw windows and (when complete) the new
                    # stitched series commit together or not at all.
                    store.record_batch(
                        batch_id=batch_id,
                        query_term=sym,
                        started_at=started_at,
                        finished_at=finished_at,
                        windows_expected=windows_expected,
                        windows=windows,
                        status=status,
                        reason=reason,
                        stitched_rows=stitched_rows if status == BATCH_COMPLETE else None,
                        stitched_at=finished_at,
                    )
                    if status != BATCH_COMPLETE:
                        logger.warning(
                            "maybe_refresh_google_trends: %s batch for %s (%s); "
                            "stored series left unchanged",
                            status, sym, reason,
                        )
                    stop_pass = stop_pass or cooling_down
                except Exception as sym_exc:  # noqa: BLE001 - one bad symbol must not abort the rest
                    logger.warning(
                        "maybe_refresh_google_trends: symbol %s failed: %s", sym, sym_exc
                    )
                    # Record the attempt so the schedule moves on. Without a
                    # batch row the term would look never-attempted and be
                    # retried first on every wake. record_batch writes in one
                    # transaction, so a failed write above left nothing behind.
                    try:
                        failed_at = _now()
                        store.record_batch(
                            batch_id=new_batch_id(kind),
                            query_term=sym,
                            started_at=failed_at,
                            finished_at=failed_at,
                            windows_expected=windows_expected,
                            windows=[],
                            status=BATCH_FAILED,
                            reason=f"error: {type(sym_exc).__name__}: {sym_exc}"[:500],
                        )
                    except Exception as rec_exc:  # noqa: BLE001
                        logger.warning(
                            "maybe_refresh_google_trends: could not record failure for %s: %s",
                            sym, rec_exc,
                        )

                # After every attempt, so a term that never completes does not
                # accumulate partial/failed raw rows forever. Housekeeping: a
                # prune error is logged and never becomes a failed attempt.
                try:
                    store.prune_raw_batches(
                        sym, int(settings.GOOGLE_TRENDS_RAW_RETENTION_BATCHES)
                    )
                except Exception as prune_exc:  # noqa: BLE001
                    logger.warning(
                        "maybe_refresh_google_trends: could not prune raw batches for %s: %s",
                        sym, prune_exc,
                    )

                if stop_pass:
                    logger.warning(
                        "maybe_refresh_google_trends: rate-limit cooldown open or no "
                        "client; stopping this pass after %s. Remaining terms stay due.",
                        sym,
                    )
                    break
        except Exception as exc:
            logger.warning("maybe_refresh_google_trends: unexpected failure: %s", exc)

    def _google_trends_universe(self) -> list[str]:
        """The tracked universe, for Google Trends.

        Goes through ``pipeline/advisory_inputs.py::build_universe_detailed``
        as CLAUDE.md requires -- the same builder the daemon's pipeline uses:
        main-account and Agentic-account holdings ∪ ``WATCHLIST`` ∪ the
        default watchlist file ∪ discovered candidates, minus rating
        auto-drops, plus recently-closed positions; ``DEFAULT_TICKERS`` when
        that is empty. Like ``GET /data/universe`` it reads only the cached
        Robinhood snapshot (``allow_live_fetch=False``), never a live broker
        login. Never raises.
        """
        try:
            from pipeline.advisory_inputs import build_universe_detailed

            snapshot = None
            try:
                from data.robinhood_portfolio import fetch_account_snapshot

                snapshot = fetch_account_snapshot(allow_live_fetch=False)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Google Trends universe: cached snapshot unavailable: %s", exc)
            # warn_stale_discovery=False: the cycle's own build already
            # reports a stale scan_candidates.json once per cycle.
            symbols = list(
                build_universe_detailed(snapshot, warn_stale_discovery=False).symbols or []
            )
            if symbols:
                return symbols
            return list(settings.DEFAULT_TICKERS or [])
        except Exception as exc:  # noqa: BLE001
            logger.warning("Google Trends universe: failed to resolve: %s", exc)
            return []


    def maybe_dispatch_weekly_digest(self) -> None:
        """Periodic trigger for the weekly digest.

        Gated by ``settings.WEEKLY_DIGEST_ENABLED``. Throttled to at most
        once per ``settings.WEEKLY_DIGEST_INTERVAL_HOURS`` via a DURABLE
        state file (``_weekly_digest_state_path()``, under
        ``settings.OUTPUT_DIR``) -- NOT just the in-process
        ``self._last_weekly_digest_dispatch`` attribute, which resets to
        unset on every fresh ``OrchestratorDaemon()`` construction (i.e.
        every daemon restart).

        Why the in-process attribute alone was not enough (2026-09 fix):
        a restart occurring more than ``settings.ALERT_DEDUP_WINDOW_SECONDS``
        (900s / 15 min default) after the digest's last successful send --
        the realistic case, since restarts happen hours or days apart, not
        minutes -- used to (a) treat the fresh instance as never having
        dispatched (the throttle check's ``> 0.0`` guard on an unset
        attribute is ``False``) AND (b) fall outside
        ``observability.alerts.send_alert()``'s own ``dedup_key``
        suppression window, which exists to collapse RAPID re-evaluation of
        a still-true condition within roughly the same short window (its own
        module docstring's example: "sustained portfolio heat on every
        pipeline cycle") -- not to provide durable "already sent this exact
        key, ever" protection hours or days later. Net effect: a daemon
        restart mid-week used to re-fire the digest immediately. See
        ``.claude/weekly-digest_task.md``'s WP-D/E audit for the full
        writeup, and ``tests/test_daemon_runtime.py::TestWeeklyDigest``'s
        durability-across-restart test for the regression proof.

        The durable file is now consulted on EVERY check, not just the
        first one made by a given process (2026-09 follow-up fix) --
        ``last_dispatch`` is the MAX of the durable file's value and this
        process's own in-process record, for two independent reasons:
        (1) if a prior durable-write attempt failed, this process must
        still never forget a dispatch it ITSELF already made (see the
        catch-up-retry paragraph below); (2) re-reading the file on every
        check -- not caching it after the first read for the rest of the
        process's life -- lets this process notice a DIFFERENT daemon
        process's dispatch within one polling interval, narrowing (though
        not eliminating; there is no cross-process file lock here) the
        window for two co-existing daemon processes (a documented,
        real-if-uncommon operational hazard -- see the stale-daemon note
        on port 8601 in docs/FEATURE_TIER_HISTORY.md) to both
        independently decide to dispatch. The pre-existing ``dedup_key``
        passed to ``send_alert()`` is kept too, as defense in depth for a
        rapid duplicate call within one process's own short window -- but
        note it is PURELY in-process (``observability/alerts.py``'s own
        docstring: "never persisted to disk"), so it offers no cross-process
        protection at all, which is exactly why the durable file is the
        real mechanism here.

        Catch-up retry for a previously-failed durable write: if this
        process's own in-process record is MORE RECENT than what the
        durable file currently shows, a prior ``_write_weekly_digest_state``
        call must have failed -- this method retries that write on every
        subsequent check until it succeeds, rather than leaving the file
        stuck at a stale value forever. This is what actually closes the
        restart gap: without it, a persistently-failing write would leave
        the durable file wrong indefinitely, and a RESTART (which loses
        the in-process record entirely) would then re-send.

        A "no_items" outcome (``compose_digest()`` returned an honestly
        empty payload -- the realistic default state right after a fresh
        install/restart, per the introducing plan's own framing) does
        ``[nothing to advance the throttle]``: unlike a real "sent"
        dispatch, it never updates ``last_dispatched_at`` (in-process or
        durable) -- only a diagnostic ``last_status``/``last_checked_at``
        is recorded. Advancing the throttle on a no-op check used to defer
        the NEXT check by the full interval (up to 7 days at the default),
        even though real data could show up within hours.

        Never raises (CONSTRAINT #6).
        """
        if not settings.WEEKLY_DIGEST_ENABLED:
            return

        try:
            interval = timedelta(hours=settings.WEEKLY_DIGEST_INTERVAL_HOURS)
            now = datetime.now(timezone.utc)

            durable_last_dispatch = _read_weekly_digest_last_dispatch()
            in_process_last_dispatch = getattr(self, "_last_weekly_digest_dispatch", None)
            candidates = [d for d in (durable_last_dispatch, in_process_last_dispatch) if d is not None]
            last_dispatch = max(candidates) if candidates else None

            # Catch-up retry: this process knows about a dispatch the
            # durable file doesn't yet reflect -- a prior write attempt
            # failed. Retry it now; see this method's own docstring.
            if in_process_last_dispatch is not None and (
                durable_last_dispatch is None or in_process_last_dispatch > durable_last_dispatch
            ):
                _write_weekly_digest_state(last_dispatched_at=in_process_last_dispatch, last_status="sent")

            if last_dispatch is not None and (now - last_dispatch) < interval:
                self._last_weekly_digest_dispatch = last_dispatch
                return

            from pilots.weekly_digest import compose_digest
            from observability.alerts import send_alert

            # _weekly_digest_snapshot_path(), NOT compose_digest() called
            # bare -- see that helper's own docstring for the confirmed
            # bug this closes (the bare-call default resolved a
            # CWD-relative path the daemon's working directory almost
            # never matches, so this automatic dispatch path silently
            # never found real data in a real deployment).
            payload = compose_digest(_weekly_digest_snapshot_path())
            if payload and payload.items:
                lines = [f"Weekly Digest ({len(payload.items)} items):"]
                for item in payload.items:
                    lines.append(f"- {item.symbol} ({item.selection_type}): {item.reason}")
                message = "\n".join(lines)

                week_id = int(now.timestamp() / (7 * 86400))
                dedup_key = f"weekly_digest_{week_id}"

                # send_alert() never raises (see its own module docstring) --
                # a channel-level failure (ntfy unreachable, an SMTP error,
                # ...) is caught and logged at ERROR *inside* send_alert
                # itself, per channel. There is no return value/exception
                # from here that could distinguish "delivered" from "every
                # channel failed", so last_status below can only honestly
                # mean "a dispatch was attempted", not "confirmed delivered".
                # Full webapp-surfacing of PER-CHANNEL delivery failure is a
                # disclosed, NOT-done follow-up -- see this PR's summary.
                send_alert("INFO", message, dedup_key=dedup_key)
                logger.info(
                    "maybe_dispatch_weekly_digest: Dispatched weekly digest with %d items.",
                    len(payload.items),
                )
                self._last_weekly_digest_dispatch = now
                _write_weekly_digest_state(last_dispatched_at=now, last_status="sent")
            else:
                logger.info("maybe_dispatch_weekly_digest: No items for weekly digest.")
                # Do NOT advance the throttle clock (in-process OR
                # durable) -- see this method's own docstring on why a
                # no-op check must retry on the next wake, not defer up to
                # a full WEEKLY_DIGEST_INTERVAL_HOURS.
                _write_weekly_digest_state(last_dispatched_at=last_dispatch, last_status="no_items")
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6, this check must never break the caller
            logger.warning("maybe_dispatch_weekly_digest: unexpected failure: %s", exc)
            # Distinct, durable record of the failure -- never silently
            # dropped (CONSTRAINT #6 / plan §6's fabrication-risk checklist)
            # -- WITHOUT advancing the throttle clock: a genuine failure
            # (e.g. compose_digest() itself raising) should be retried on
            # the next check, matching this method's pre-existing behavior
            # of never updating the throttle timestamp on this path.
            # last_dispatched_at is RE-READ from disk (not assumed from the
            # in-process cache) so a failure record can never clobber a real
            # prior successful-dispatch timestamp with a stale/None value.
            try:
                _write_weekly_digest_state(
                    last_dispatched_at=_read_weekly_digest_last_dispatch(),
                    last_status="failed",
                    last_error=str(exc),
                )
            except Exception:  # pragma: no cover - best-effort only
                pass


    # ------------------------------------------------------------------
    # Scheduled daily Robinhood device-approval login (step 5, decision 6)
    # ------------------------------------------------------------------

    def _scheduled_login_window(self) -> Optional[tuple[tuple[int, int], tuple[int, int]]]:
        """``((start_h, start_m), (cutoff_h, cutoff_m))`` ET when the
        scheduled login is enabled and both times are valid with the cut-off
        strictly after the start, else ``None``. A login is only STARTED in
        ``[start, cutoff)``. An invalid window warns once per value pair."""
        if not settings.ROBINHOOD_SCHEDULED_LOGIN_ENABLED:
            return None
        raw = settings.ROBINHOOD_SCHEDULED_LOGIN_TIME_ET
        raw_cutoff = settings.ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET
        start = parse_scheduled_login_time(raw)
        cutoff = parse_scheduled_login_time(raw_cutoff)
        problem: Optional[str] = None
        if start is None:
            problem = (
                f"ROBINHOOD_SCHEDULED_LOGIN_TIME_ET={raw!r} is not a valid HH:MM time"
            )
        elif cutoff is None:
            problem = (
                f"ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET={raw_cutoff!r} is not a valid "
                "HH:MM time"
            )
        elif cutoff <= start:
            problem = (
                f"ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET={raw_cutoff!r} is not after "
                f"ROBINHOOD_SCHEDULED_LOGIN_TIME_ET={raw!r}"
            )
        if problem is not None:
            key = f"{raw!s}|{raw_cutoff!s}"
            if self._scheduled_login_warned_value != key:
                self._scheduled_login_warned_value = key
                logger.warning("%s; the scheduled Robinhood login is disabled.", problem)
            return None
        return start, cutoff

    def _scheduled_login_attempted_date(self) -> Optional[str]:
        """The latest ET date (ISO) a scheduled login was attempted -- this
        process's own claim, else the durable state file's (so a daemon
        restart the same day does not prompt again)."""
        durable = _read_scheduled_login_state().get("last_attempted_et_date")
        durable = durable if isinstance(durable, str) else None
        return max(filter(None, (self._scheduled_login_claimed_date, durable)), default=None)

    def seconds_until_scheduled_login(self, now_utc: Optional[datetime] = None) -> Optional[float]:
        """Seconds until the scheduled login is next due (``0.0`` if due now),
        or ``None`` when disabled/invalid. Weekdays only (US/Eastern, no
        holiday calendar); a weekday already attempted counts as done.
        Used by ``_timer_loop`` to wake near the target time even when the
        pipeline interval is much longer. Never raises."""
        try:
            window = self._scheduled_login_window()
            if window is None:
                return None
            hm, cut = window
            now_et = (now_utc or datetime.now(timezone.utc)).astimezone(_ET)
            attempted = self._scheduled_login_attempted_date()
            for offset in range(8):
                day: date = now_et.date() + timedelta(days=offset)
                if day.weekday() >= 5:
                    continue
                target = datetime.combine(day, dtime(hm[0], hm[1]), tzinfo=_ET)
                if offset == 0:
                    if attempted == day.isoformat():
                        continue
                    # Past today's cut-off: nothing more today, so the next
                    # target is the next weekday's start (no repeated wakes
                    # all evening).
                    if now_et >= datetime.combine(day, dtime(cut[0], cut[1]), tzinfo=_ET):
                        continue
                    if now_et >= target:
                        return 0.0
                return max(0.0, (target - now_et).total_seconds())
            return None  # pragma: no cover - a weekday always exists within 8 days
        except Exception:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning("seconds_until_scheduled_login: unexpected failure", exc_info=True)
            return None

    def _bounded_wait_timeout(self, base: float) -> float:
        """``base``, shortened so the timer loop wakes just after the
        scheduled login is due. Exactly ``base`` when the scheduled login is
        off, so the timer loop's pre-existing waits are unchanged."""
        until = self.seconds_until_scheduled_login()
        if until is None:
            return base
        return min(
            base,
            max(until + _SCHEDULED_LOGIN_WAKE_SLACK_SECONDS, _SCHEDULED_LOGIN_MIN_WAIT_SECONDS),
        )

    def _anchored_first_interval_wait(
        self, interval: float, now_utc: Optional[datetime] = None
    ) -> float:
        """The first interval wait after the timer thread starts, anchored to
        the last cycle's start time persisted in ``OUTPUT_DIR/progress.json``
        so a daemon restart does not reset the interval countdown
        (``docs/known_issues/daemon_timer_reset_on_restart_2026_11.md``).

        ``clamp(interval - (now - last_started_at), floor, interval)`` with
        ``floor = min(_FIRST_INTERVAL_WAIT_FLOOR_SECONDS, interval)``. Any
        recorded state anchors, including a stale ``running`` left by a killed
        process. A missing/unreadable/naive/unparseable timestamp, or one in
        the future (clock skew), gives the full ``interval`` -- the
        pre-existing behaviour -- so the result is never longer than before.
        Wall clock is used only for this one elapsed-time read; the wait
        itself runs on ``time.monotonic()`` in ``_wait_out_interval``. Never
        raises (CONSTRAINT #6)."""
        full = float(interval)
        elapsed = self._anchor_elapsed_seconds(interval, now_utc)
        if elapsed is None:
            return full
        floor = min(_FIRST_INTERVAL_WAIT_FLOOR_SECONDS, full)
        wait = max(floor, min(full, full - elapsed))
        logger.info(
            "Timer anchor: last cycle started %.0fs ago; first interval wait "
            "%.0fs instead of %ss.", elapsed, wait, interval,
        )
        return wait

    def _anchor_elapsed_seconds(
        self, interval: float, now_utc: Optional[datetime] = None
    ) -> Optional[float]:
        """Seconds since the last cycle's persisted start
        (``OUTPUT_DIR/progress.json``), or None when it is missing, unreadable,
        naive, unparseable or in the future (clock skew) -- callers then wait
        the full interval. Never raises (CONSTRAINT #6)."""
        try:
            started_at = read_last_cycle_started_at()
            if started_at is None:
                return None
            now = now_utc or datetime.now(timezone.utc)
            elapsed = (now - started_at).total_seconds()
            if not (elapsed >= 0.0):  # future-dated (or NaN): don't trust it
                logger.warning(
                    "Timer anchor: last cycle started_at %s is in the future; "
                    "waiting the full interval (%ss).", started_at.isoformat(), interval,
                )
                return None
            return elapsed
        except Exception:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning("Timer anchor: unexpected failure; waiting the full interval.", exc_info=True)
            return None

    def _next_interval_wait(self, interval: float) -> float:
        """How long the timer waits before its next interval tick.

        ``clamp(interval - (now - _last_tick), min(60, interval), interval)``
        on the monotonic clock. ``_last_tick`` is seeded once per timer
        thread from ``_anchored_first_interval_wait`` (so a restart keeps the
        persisted countdown) and moved to "now" by the loop each time a wait
        runs out. Because every wait is measured from that tick, an early
        wake (``set_interval`` to a new value, a runtime-flags refresh) never
        restarts the countdown: 3600 -> 1800 at minute 50 ticks ~1 minute
        later (the floor), not at minute 80. Never raises (CONSTRAINT #6)."""
        full = float(interval)
        try:
            now = _monotonic()
            if self._last_tick is None:
                # The last cycle's persisted start becomes a virtual last
                # tick (its TRUE age, not the floored wait), so a later
                # interval change measures from the same, real reference.
                elapsed = self._anchor_elapsed_seconds(interval)
                self._last_tick = now - (elapsed if elapsed is not None else 0.0)
                logger.info(
                    "Timer anchor: last cycle started %s; first interval wait %.0fs.",
                    "unknown (full interval)" if elapsed is None else f"{elapsed:.0f}s ago",
                    max(min(_FIRST_INTERVAL_WAIT_FLOOR_SECONDS, full),
                        min(full, full - (elapsed or 0.0))),
                )
            elapsed = now - self._last_tick
            if not (elapsed >= 0.0):  # NaN/clock oddity: never wait longer than before
                return full
            floor = min(_FIRST_INTERVAL_WAIT_FLOOR_SECONDS, full)
            return max(floor, min(full, full - elapsed))
        except Exception:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning("Timer: could not compute the next wait; waiting the full interval.", exc_info=True)
            return full

    def _wait_out_interval(self, interval: float) -> bool:
        """Wait ``interval`` seconds for the next interval cycle, waking early
        (without shortening the cycle cadence) to run the scheduled login
        when it falls inside the wait. Returns True if woken by
        ``_wake_event`` (interval change or shutdown), False once the full
        interval has elapsed. With the scheduled login off this is exactly
        one ``_wake_event.wait(interval)`` -- the pre-existing behaviour."""
        deadline = time.monotonic() + interval
        timeout = self._bounded_wait_timeout(interval)
        while True:
            if self._wake_event.wait(timeout=timeout):
                return True
            if self._stop_event.is_set():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self.maybe_run_scheduled_robinhood_login()
            timeout = self._bounded_wait_timeout(remaining)

    def maybe_run_scheduled_robinhood_login(self, now_utc: Optional[datetime] = None) -> Optional[str]:
        """Start the day's Robinhood device-approval login at the scheduled
        time, so the approval push arrives when the operator can tap it
        (shrink step 5, operator decision 6 -- replaces main.py's 08:45 ET
        launchd run as the thing that triggers the daily prompt).

        Gated on ``settings.ROBINHOOD_SCHEDULED_LOGIN_ENABLED`` (default
        False -> returns immediately, no I/O). Fires at most once per US/
        Eastern weekday, at/after ``ROBINHOOD_SCHEDULED_LOGIN_TIME_ET`` and
        before ``ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET`` (default 18:00). After
        the cut-off nothing is started AND the day is not claimed, so a
        daemon first started in the evening does nothing that day and fires
        at the next weekday's scheduled time. Inside the window the
        day is claimed (in-process, then in
        ``OUTPUT_DIR/robinhood_scheduled_login_state.json``) BEFORE anything
        that could prompt, so neither a later wake nor a same-day daemon
        restart prompts again -- whatever the outcome. Skips (still claiming
        the day) when no credentials are configured or when the cached
        account snapshot is already newer than today's scheduled time.

        Non-blocking: ``data.robinhood_login.start_login("refresh")`` spawns
        the killable worker and returns; a daemon thread watches the job and
        logs/alerts the outcome. Single-flight: a refresh already running
        (e.g. the webapp's Refresh button) is joined; a running connect is
        left alone, as is a login running in ANOTHER process (cross-process
        lock in ``data.robinhood_login``). Returns the outcome (``started``, ``skipped_fresh``,
        ``skipped_no_credentials``, ``skipped_login_in_progress``,
        ``start_failed``) or ``None`` when nothing was due. Never raises
        into the timer loop.
        """
        try:
            window = self._scheduled_login_window()
            if window is None:
                return None
            hm, cut = window
            now_et = (now_utc or datetime.now(timezone.utc)).astimezone(_ET)
            if now_et.weekday() >= 5:
                return None
            target = datetime.combine(now_et.date(), dtime(hm[0], hm[1]), tzinfo=_ET)
            if now_et < target:
                return None
            today = now_et.date().isoformat()
            if self._scheduled_login_attempted_date() == today:
                return None
            cutoff = datetime.combine(now_et.date(), dtime(cut[0], cut[1]), tzinfo=_ET)
            if now_et >= cutoff:
                # After the evening cut-off: never prompt, and do NOT claim
                # the day -- there is nothing to dedup, and the next attempt
                # is simply the next weekday's scheduled time. Logged once
                # per ET day per process.
                if self._scheduled_login_cutoff_logged_date != today:
                    self._scheduled_login_cutoff_logged_date = today
                    logger.info(
                        "Scheduled Robinhood login not started today: it is past "
                        "the %02d:%02d ET cut-off. Next attempt: the next weekday "
                        "at %02d:%02d ET.", cut[0], cut[1], hm[0], hm[1],
                    )
                return None

            # Claim the day first -- see the docstring.
            self._scheduled_login_claimed_date = today
            _write_scheduled_login_state(
                last_attempted_et_date=today, last_outcome="claimed",
                job_id=None, last_error_code=None,
            )

            from data.brokerage_credentials import rh_credentials_present

            if not rh_credentials_present():
                logger.warning(
                    "Scheduled Robinhood login skipped: RH_USERNAME/RH_PASSWORD "
                    "are not configured."
                )
                _write_scheduled_login_state(last_outcome="skipped_no_credentials")
                return "skipped_no_credentials"

            fetched_at = _latest_account_snapshot_fetched_at()
            if fetched_at is not None and fetched_at >= target.astimezone(timezone.utc):
                logger.info(
                    "Scheduled Robinhood login skipped: the account snapshot "
                    "(%s) is already newer than today's %02d:%02d ET.",
                    fetched_at.isoformat(), hm[0], hm[1],
                )
                _write_scheduled_login_state(last_outcome="skipped_fresh")
                return "skipped_fresh"

            from data.robinhood_login import RobinhoodLoginInProgress, start_login

            try:
                job = start_login("refresh")
            except RobinhoodLoginInProgress as exc:
                # exc.job is None when the running login belongs to ANOTHER
                # process (cross-process lock); its job id is then in
                # exc.owner (diagnostic sidecar, may be empty).
                running_id = exc.job.job_id if exc.job is not None else exc.owner.get("job_id")
                running_mode = exc.job.mode if exc.job is not None else exc.owner.get("mode", "?")
                logger.info(
                    "Scheduled Robinhood login skipped: a %s login (%s) is "
                    "already in progress%s.", running_mode, running_id,
                    "" if exc.job is not None else " in another process",
                )
                _write_scheduled_login_state(
                    last_outcome="skipped_login_in_progress",
                    job_id=running_id if isinstance(running_id, str) else None,
                )
                return "skipped_login_in_progress"
            except Exception as exc:  # noqa: BLE001 - e.g. OSError from Popen
                logger.error("Scheduled Robinhood login could not start: %s", exc)
                _write_scheduled_login_state(last_outcome="start_failed")
                self._send_scheduled_login_alert(
                    "WARNING",
                    "Scheduled Robinhood login could not start. Use Refresh in "
                    "the webapp to log in.",
                )
                return "start_failed"

            logger.info(
                "Scheduled Robinhood login started (job %s): approve the push "
                "in the Robinhood app within %ss.",
                job.job_id, settings.RH_LOGIN_DEADLINE_SECONDS,
            )
            _write_scheduled_login_state(last_outcome="started", job_id=job.job_id)
            self._send_scheduled_login_alert(
                "INFO",
                f"Robinhood login started: approve the push in the Robinhood "
                f"app within {settings.RH_LOGIN_DEADLINE_SECONDS}s.",
            )
            threading.Thread(
                target=self._watch_scheduled_login, args=(job.job_id,),
                name="ScheduledRobinhoodLoginWatcher", daemon=True,
            ).start()
            return "started"
        except Exception:  # noqa: BLE001 - CONSTRAINT #6, never break the timer loop
            logger.warning("maybe_run_scheduled_robinhood_login: unexpected failure", exc_info=True)
            return None

    def _watch_scheduled_login(self, job_id: str) -> None:
        """Wait for the scheduled login job to finish, then record and alert
        its outcome. Bounded by the job's own RH_LOGIN_DEADLINE_SECONDS;
        stops early on daemon shutdown. Never raises."""
        try:
            from data.robinhood_login import get_login_state

            while True:
                if self._stop_event.is_set():
                    return
                job = get_login_state(job_id)
                if job is None:
                    return
                with job._lock:
                    state, error_code = job.state, job.error_code
                if state != "running":
                    break
                self._stop_event.wait(timeout=_SCHEDULED_LOGIN_WATCH_POLL_SECONDS)
            _write_scheduled_login_state(last_outcome=state, last_error_code=error_code)
            if state == "succeeded":
                logger.info("Scheduled Robinhood login %s succeeded.", job_id)
                self._send_scheduled_login_alert(
                    "INFO", "Robinhood login succeeded; account snapshot refreshed.",
                )
            else:
                logger.warning(
                    "Scheduled Robinhood login %s ended %s (%s).", job_id, state, error_code,
                )
                self._send_scheduled_login_alert(
                    "WARNING",
                    f"Scheduled Robinhood login ended '{state}' ({error_code}). It "
                    "will not retry today; use Refresh in the webapp to log in.",
                )
        except Exception:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning("scheduled Robinhood login watcher failed", exc_info=True)

    @staticmethod
    def _send_scheduled_login_alert(level: str, message: str) -> None:
        """Best-effort operator alert; never raises."""
        try:
            from observability.alerts import send_alert

            send_alert(level, message, dedup_key="robinhood_scheduled_login")
        except Exception as exc:  # noqa: BLE001 - alerting is best-effort
            logger.debug("scheduled Robinhood login alert failed: %s", exc)

    def _timer_loop(self) -> None:
        # Every interval wait is measured from self._last_tick (see
        # _next_interval_wait): seeded once per timer thread from the last
        # cycle's persisted start, so a restart does not reset the countdown,
        # and moved to "now" only when a wait runs out. An early wake --
        # set_interval() with a NEW value (an unchanged value no longer wakes
        # at all), or a runtime-flags refresh changing
        # ORCHESTRATOR_INTERVAL_SECONDS (_apply_interval_from_store, #1281) --
        # therefore re-waits only the remainder under the new interval, never
        # a full interval from the wake. See
        # docs/known_issues/daemon_timer_reset_on_restart_2026_11.md.
        self._last_tick = None
        while not self._stop_event.is_set():
            # Clear BEFORE reading the interval. If set_interval() fires
            # between this clear and the read below, we read its NEW value
            # AND observe the event already set -> one harmless spurious
            # loop iteration, never a lost wake. Clearing AFTER the read
            # would instead risk dropping that wake and sleeping out the
            # OLD interval -- that ordering bug is exactly what this
            # comment exists to prevent from being "cleaned up" later.
            self._wake_event.clear()
            # Gated on the SAME flag desktop/orchestrator_daemon.py's
            # standalone refresher thread checks before it is even spawned
            # (settings.RUNTIME_FLAGS_REFRESH_ENABLED) -- maybe_refresh_settings()
            # itself has no opinion on whether cross-process refresh is
            # wanted at all (see its own docstring), so an unconditional
            # call here would silently keep polling/applying
            # output/runtime_flags.json on every timer wake even when an
            # operator has explicitly set the flag to False to opt out.
            if settings.RUNTIME_FLAGS_REFRESH_ENABLED:
                self.maybe_refresh_settings()
            # The trends refresh, weekly digest and stall check each run on
            # their own single-flight background thread (network sends, file
            # parsing), so none of them can stall this loop. Each self-gates
            # on its own settings flag.
            self._start_background_google_trends_refresh()
            self._start_background_weekly_digest()
            self._start_background_stall_check()
            self._start_background_memory_check()
            self.maybe_run_scheduled_robinhood_login()
            with self._lock:
                interval = self._interval_seconds
            if self._stop_event.is_set():
                break
            if interval <= 0:
                # Re-enabling later re-seeds from the persisted last-cycle
                # start (which includes manual runs made while parked), not
                # from a pre-park tick that would fire at the 60 s floor.
                self._last_tick = None
                # Bounded park (NOT an unbounded wait()): _stop_event.wait(0)
                # would spin a core, but an unbounded self._wake_event.wait()
                # -- woken only by set_interval()/shutdown() -- would leave
                # every self-gated periodic check above (this loop's own
                # maybe_dispatch_weekly_digest included) with no chance to
                # run again for the rest of the process's life once parked.
                # See _PARKED_TIMER_POLL_SECONDS's own module-level docstring
                # for the full rationale; every check above already self-
                # gates on its own settings flag, so a periodic wake-and-
                # recheck costs nothing when they're disabled.
                # Shortened (never lengthened) so the scheduled Robinhood
                # login fires within seconds of its time; unchanged when off.
                self._wake_event.wait(
                    timeout=self._bounded_wait_timeout(_PARKED_TIMER_POLL_SECONDS)
                )
                continue
            # _wait_out_interval is one _wake_event.wait(interval) unless the
            # scheduled Robinhood login falls inside this interval; then it
            # wakes for it and resumes waiting to the SAME deadline, so the
            # interval-cycle cadence is not shortened.
            wait = self._next_interval_wait(interval)
            if self._wait_out_interval(wait):
                continue  # interval changed OR shutting down -- re-check at the top
            # A tick: the next wait counts from here, whether the cycle below
            # runs or the market-hours gate skips it.
            self._last_tick = _monotonic()
            if self._stop_event.is_set():
                break
            # Only the settings refresh here: flags must be fresh before the
            # trigger below. The other periodic checks already ran at the top
            # of this iteration and run again there right after the trigger,
            # so repeating them here only doubled the work each tick.
            if settings.RUNTIME_FLAGS_REFRESH_ENABLED:
                self.maybe_refresh_settings()
            # ALREADY_RUNNING (previous interval cycle still in flight) is
            # expected and fine -- just proceed to the next wait.
            if is_automatic_run_gated(
                datetime.now(timezone.utc), extended_hours_only=settings.ORCHESTRATOR_EXTENDED_HOURS_ONLY
            ):
                logger.debug("Market-hours gate: skipping interval cycle (outside 4am-8pm ET weekday window).")
                continue
            result = self.trigger_run(reason="interval")
            if result.outcome == TriggerOutcome.ALREADY_RUNNING and self._wait_for_interval_overrun(result.run_id):
                if not is_automatic_run_gated(
                    datetime.now(timezone.utc), extended_hours_only=settings.ORCHESTRATOR_EXTENDED_HOURS_ONLY
                ):
                    self.trigger_run(reason="interval")
                # The cycle started late (after the overrun), so the next
                # tick is a full interval after THIS start, not after the
                # original tick -- otherwise long cycles run back to back.
                self._last_tick = _monotonic()

    def _wait_for_interval_overrun(self, run_id: Optional[str]) -> bool:
        """When the previous INTERVAL cycle is still running at the next tick,
        wait for it to finish so the next cycle starts right after it, instead
        of being dropped for a whole interval. Returns True when the caller
        should trigger now; False when the in-flight run is not an interval
        run (a manual run just refreshed everything), or on wake/shutdown."""
        with self._lock:
            record = self._run_history.get(run_id) if run_id else None
        if record is None or record.reason != "interval":
            return False
        # Finding 10: the trends pass is started at most once per
        # _PARKED_TIMER_POLL_SECONDS from this poll, not every
        # _INTERVAL_OVERRUN_POLL_SECONDS, so a long cycle does not re-run it
        # (a DB count, and possibly a universe build) every few seconds.
        last_trends_kick: Optional[float] = None
        while self.is_running:
            if self._wake_event.wait(timeout=_INTERVAL_OVERRUN_POLL_SECONDS):
                return False  # interval change or shutdown: re-check at the top
            if self._stop_event.is_set():
                return False
            # The in-flight cycle may be the one that wedged: keep the stall
            # check (and the trends refresh) running while we wait, or the
            # stall alert could never fire from an interval-only daemon.
            self._start_background_stall_check()
            self._start_background_memory_check()
            now_mono = _monotonic()
            if last_trends_kick is None or now_mono - last_trends_kick >= _PARKED_TIMER_POLL_SECONDS:
                last_trends_kick = now_mono
                self._start_background_google_trends_refresh()
            self.maybe_run_scheduled_robinhood_login()
        return not self._stop_event.is_set()

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def effective_dry_run(self) -> bool:
        """``--dry-run`` CLI flag OR ``settings.DRY_RUN`` (read each cycle).

        Mirrors ``main_orchestrator.main()`` (``dry_run or settings.DRY_RUN``)
        so the warm daemon honors the same switch as a one-shot run; the
        runtime-flags refresh can flip ``settings.DRY_RUN`` between cycles.
        """
        return bool(self._dry_run) or bool(settings.DRY_RUN)

    def status(self) -> dict:
        with self._lock:
            current_run_id = self._current_run_id
            last_run = self._run_history[self._run_order[-1]] if self._run_order else None
            interval_seconds = self._interval_seconds
            # Bounded run history, most-recent-first (matches the frozen
            # GET /status contract). _run_order is oldest->newest (append), so
            # reverse it. Records are snapshotted under the lock; the caller
            # (api/control_api.py) serializes each RunRecord.
            run_history = [self._run_history[rid] for rid in reversed(self._run_order)]
        return {
            "is_running": current_run_id is not None,
            "current_run_id": current_run_id,
            "interval_seconds": interval_seconds,
            "last_run": last_run,
            "run_history": run_history,
            "engines_warm": self._engines is not None,
            "started_at": self._started_at,
            "abandoned_threads_alive": self.abandoned_threads_alive(),
            "dry_run": self.effective_dry_run,
        }

    def get_run(self, run_id: str) -> Optional[RunRecord]:
        with self._lock:
            return self._run_history.get(run_id)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._current_run_id is not None

    @property
    def last_result(self) -> Optional[RunRecord]:
        with self._lock:
            if not self._run_order:
                return None
            return self._run_history[self._run_order[-1]]
