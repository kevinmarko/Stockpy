"""Cross-process minimum-request-spacing throttle.

Why this exists
----------------
``data/fmp_client.py``'s and ``data/edgar_fundamentals.py``'s existing spacing
throttles are plain module-level globals guarded by a ``threading.Lock`` --
safe across every thread within ONE process, but blind to every other OS
process. This repo routinely runs many simultaneous git worktrees on one
machine (see CLAUDE.md's Branch Workflow section); each is an independent
Python process that believes it owns the FULL per-account FMP/SEC request
budget. When several run ``scripts/refresh_validations.py``/backfill scripts
at the same time, their combined request rate can exceed the real shared
limit, producing a timing-dependent, non-deterministic subset of 429/5xx/
timeout failures per run.

This was empirically confirmed as a real production issue, not a theoretical
one, twice independently: ``docs/known_issues/xsec_universe_coverage_concurrency_variance.md``
(2026-08-22) found ``cross_sectional_momentum``/``sector_quality_rank`` runs
under concurrent ``--workers 6`` load hitting FMP's cooldown breaker
(``FMP cooldown active for another 299s/300s after 12/15 consecutive failed
requests``) while bit-identical in isolation -- and closed the *symptom*
(silently swinging ``deployable`` verdicts) with a fail-closed universe-
coverage gate, explicitly disclosing this module's fix as out-of-scope
follow-up work: "a cross-worktree coordination mechanism (e.g. a shared lock
file, a serialized request queue...)". ``docs/VALIDATION_STRATEGY_FIX_LOG.md``'s
2026-08-22 ``lgbm_ranker`` entry independently traced the same mechanism via
DB-timestamp evidence of overlapping ``refresh_validations.py`` sweeps.

What this module does
----------------------
:func:`wait_turn` enforces "at least ``min_interval`` seconds since the last
call against this ``state_path``, across every process on this machine" via
a POSIX advisory file lock (``fcntl.flock``, held across the sleep -- the
same "hold the lock across the sleep, not just the read/write" rule the
existing in-process throttles already use, since releasing before sleeping
would let every waiting process compute the same gap and wake together, a
thundering herd that breaks the limit exactly when concurrency is added) on
a tiny state file recording the last request's ``time.monotonic()``
timestamp.

Two properties make this safe and correct:

- ``flock`` locks are scoped at the OS/kernel level to the FILE, not the
  process -- it serializes every thread of every process holding a
  reference to the same path, not just this one process's threads (which
  the existing ``threading.Lock`` already handled). It is automatically
  released if the holding process dies (crash, ``SIGKILL``), so there is no
  stale-lock cleanup concern, unlike a naive pidfile/mutex scheme.
- ``time.monotonic()`` on POSIX (Linux/macOS -- this repo's only supported
  platforms) is backed by ``CLOCK_MONOTONIC``, a single clock instance
  shared by the whole KERNEL since boot, not a per-process one -- so a
  timestamp persisted by one process and read by another is directly and
  safely comparable. (Unlike ``time.time()``, this also cannot be stepped
  backward by an NTP correction mid-run -- the same NTP-immunity rationale
  ``data/fmp_client.py``'s/``data/edgar_fundamentals.py``'s own in-process
  throttles already rely on, now extended to the cross-process case.)

This is an ADDITIONAL outer layer, not a replacement for the existing
in-process throttles; each gains one call to :func:`wait_turn` immediately
before issuing the request. EDGAR and GDELT call it with the defaults, which
behave exactly as the original. FMP (2026-12-10) hands its in-process wait to
it (``min_wait``) so a request sleeps once, here, and stamps the scheduled slot
with up to half an interval of credit (``max_credit``, :func:`slot_stamp`):
stamping the late wake had slowed every FMP request by the timer's lateness
(docs/known_issues/fmp_throttle_late_wake_drift_2026_12.md).

``min_interval <= 0`` is a no-op with ZERO file I/O -- matches every other
``_MIN_REQUEST_INTERVAL_SECONDS=0`` "disable" convention in this codebase,
and is exactly what keeps ``conftest.py``'s ``_no_fmp_throttle_in_tests``
session-wide autouse fixture (which already zeroes
``FMP_MIN_REQUEST_INTERVAL_SECONDS``) safe with no changes needed -- this
module is never touched by ~all of the test suite.

Deliberately stdlib-only, no project imports -- a dependency-free leaf
(matching ``runtime_flags.py``'s "stdlib-only leaf" convention), so it can be
imported from any data-layer module with zero circular-import risk.

Deliberately scoped to the SPACING throttle only. Each process's own
consecutive-failure/cooldown circuit breaker (``data/fmp_client.py``'s
``_fmp_cooldown_until`` etc.) stays process-local -- making that cross-
process too is real added complexity (a shared atomic counter, cross-process
"logged once" semantics) for a secondary concern; the spacing throttle is
the mechanism identified above as causing the joint budget overrun.
"""

from __future__ import annotations

import logging
import math
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

try:
    import fcntl
except ImportError:  # pragma: no cover - POSIX-only; this repo targets macOS/Linux
    fcntl = None  # type: ignore[assignment]

_no_fcntl_warned = False
_nonfinite_warned = False

# Spacing used when a caller passes a NaN or +inf ``min_interval`` (a broken
# setting such as ``FMP_MIN_REQUEST_INTERVAL_SECONDS=nan``). NaN used to slip
# past the ``<= 0`` check and fail every ``elapsed < nan`` comparison, so
# spacing was silently OFF; +inf reached ``time.sleep(inf)`` while holding the
# exclusive lock (OverflowError out of this "never raises" function, and every
# other process queued on the lock). Neither is a usable rate, so the throttle
# fails closed to a bounded spacing instead: 5 s, the strictest default any
# caller uses (GDELT's documented one request per 5 s), so no host is pushed
# past its limit and nothing waits unboundedly. -inf stays a no-op like every
# other negative value (the codebase's "<= 0 disables" convention).
_NONFINITE_INTERVAL_FALLBACK_SECONDS = 5.0


def slot_stamp(scheduled: float, woke: float, max_credit: float) -> float:
    """The time to record as "the last request" after a throttle sleep.

    A sleep never wakes exactly on time: macOS coalesces timers, so a 0.25 s
    sleep wakes 5-10 ms late in a shell, ~66-130 ms late in the daemon's
    launchd tier and ~190 ms late at Background QoS. Stamping the WAKE time
    measures the next slot from that late moment, so every period becomes
    interval + lateness and the lost time is never made up (the FMP quote pass
    ran at 0.32-0.38 s per request against a 0.25 s interval:
    docs/known_issues/fmp_throttle_late_wake_drift_2026_12.md). Stamping the
    SCHEDULED slot instead keeps the long-run pace at the interval.

    Two bounds keep that safe:

    - never later than ``woke``: no stamp is ever in the future, so the
      reboot guard in :func:`wait_turn` (``last > now`` means a prior boot)
      stays valid;
    - never earlier than ``woke - max_credit``: at most ``max_credit`` seconds
      of lateness is forgiven, so two requests are always at least
      ``interval - max_credit`` apart, however late a wake was.

    ``max_credit`` of 0 returns ``woke``: exactly the old behavior.
    """
    return min(woke, max(scheduled, woke - max_credit))


def _bounded(value: float, cap: float) -> float:
    """``value`` limited to ``[0, cap]``; NaN, +/-inf and negatives become 0
    (a broken credit or floor must never widen spacing past one interval or
    shrink it to nothing)."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return min(value, cap)


def wait_turn(state_path: Path, min_interval: float, *, min_wait: float = 0.0,
              max_credit: float = 0.0) -> bool:
    """Block the calling thread until at least ``min_interval`` seconds have
    elapsed since the last call to this function against ``state_path``,
    across every process on this machine holding a reference to the same
    path. See the module docstring for the full mechanism and rationale.

    ``min_wait`` (seconds, relative, capped at one interval) is the caller's
    own remaining in-process wait, measured before this call queued on the
    lock: the sleep here is the longer of the file gap and what is left of it
    after the time spent blocked on the lock, so a caller with an in-process
    layer sleeps ONCE per request, here, instead of twice. ``max_credit`` (seconds, capped at one interval) lets the stamp be
    the scheduled slot rather than the late wake, by at most that much
    (:func:`slot_stamp`). Both default to 0, which is exactly the original
    behavior (EDGAR and GDELT keep it).

    Returns True once spacing was applied and the stamp written; False on
    every path that applied none (``min_interval <= 0``, no ``fcntl``, an
    open/lock/read/write failure), so a caller can fall back to its own
    in-process spacing.

    Never raises: any I/O failure (permission error, disk full, an
    unparseable state file left by a corrupted prior write) degrades to a
    logged warning and a no-op for that call, rather than blocking a data
    fetch on a rate-limiter implementation detail (CONSTRAINT #6 -- fail
    open here is the correct default, since the WORST case is a few extra
    requests issued slightly too fast, not a crash).
    """
    global _no_fcntl_warned, _nonfinite_warned
    if min_interval <= 0:
        return False
    if not math.isfinite(min_interval):
        if not _nonfinite_warned:
            logger.warning(
                "cross_process_throttle.wait_turn: min_interval %r is not finite "
                "-- spacing %s by the %.1fs fallback instead (check the caller's "
                "*_MIN_REQUEST_INTERVAL_SECONDS setting).",
                min_interval, state_path, _NONFINITE_INTERVAL_FALLBACK_SECONDS,
            )
            _nonfinite_warned = True
        min_interval = _NONFINITE_INTERVAL_FALLBACK_SECONDS
    if fcntl is None:
        if not _no_fcntl_warned:
            logger.warning(
                "cross_process_throttle.wait_turn: fcntl is unavailable on this "
                "platform (Windows?) -- cross-process spacing is disabled; only "
                "the caller's own in-process throttle applies."
            )
            _no_fcntl_warned = True
        return False
    floor = _bounded(min_wait, min_interval)
    credit = _bounded(max_credit, min_interval)

    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(state_path), os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        logger.warning(
            "cross_process_throttle.wait_turn: could not open state file %s (%s) "
            "-- cross-process spacing skipped for this call.", state_path, exc,
        )
        return False

    applied = False

    try:
        entered = time.monotonic()
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            try:
                raw = os.pread(fd, 64, 0).decode("ascii", "replace").strip()
                last = float(raw) if raw else 0.0
            except (OSError, ValueError):
                # A corrupt/partial state file (e.g. a prior crash mid-write)
                # degrades to "no prior request known" rather than raising --
                # the safe default is to NOT throttle on unreadable state.
                last = 0.0

            now = time.monotonic()
            if last > now:
                # `last` was written during a PRIOR boot session. POSIX
                # monotonic clocks (mach_absolute_time on macOS,
                # CLOCK_MONOTONIC on Linux) reset to near-zero on every
                # reboot, so a value written before a reboot always reads as
                # "in the future" to a process running in a new boot session
                # -- something that can never happen validly, since `last` is
                # only ever written from `time.monotonic()` a moment before.
                # Without this guard, `elapsed = now - last` goes deeply
                # negative and the sleep below blocks -- WHILE HOLDING this
                # exclusive lock -- for the full magnitude of the gap.
                # Observed in production: a multi-day sleep (the file's stale
                # timestamp was ~914,497s / ~10.6 days into a prior boot
                # session; the reading process was only ~232,906s / ~2.7 days
                # into the new one, giving an ~681,591s / ~7.9-day sleep)
                # that froze EVERY process on the machine wanting to make an
                # FMP/EDGAR request, since they all queue on this same lock.
                # Treat it identically to a corrupt/unreadable state file: no
                # prior request known. See
                # docs/known_issues/cross_process_throttle_monotonic_clock_reboot_reset.md.
                last = 0.0

            elapsed = now - last
            # At least the file's own remaining gap and at least what is left of
            # the caller's in-process wait: one sleep covers both layers. Time
            # spent blocked on the lock above already served part of that wait
            # (the caller computed it before queueing), so it is credited; the
            # file gap is measured from the stamp and is never shortened.
            floor_remaining = max(0.0, floor - (now - entered))
            wait = max(min_interval - elapsed, floor_remaining)
            scheduled = now
            if wait > 0:
                scheduled = now + wait
                time.sleep(wait)

            # The scheduled slot, not the (always late) wake, by at most
            # `credit` seconds; credit 0 stamps the wake exactly as before.
            stamp = f"{slot_stamp(scheduled, time.monotonic(), credit):.6f}".encode("ascii")
            os.pwrite(fd, stamp, 0)
            os.ftruncate(fd, len(stamp))
            applied = True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError as exc:
        logger.warning(
            "cross_process_throttle.wait_turn: lock/read/write failed for %s "
            "(%s) -- cross-process spacing skipped for this call.", state_path, exc,
        )
        applied = False
    finally:
        os.close(fd)
    return applied
