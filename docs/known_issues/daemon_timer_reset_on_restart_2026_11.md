# Daemon restart reset the interval timer, so no hourly cycle ran (2026-11-20)

**Status:** fixed in code (2026-11-21); a running daemon picks it up on its next restart. No
settings flag (see "Why no flag" below).

## What happened
On 2026-11-20 the live daemon ran with `ORCHESTRATOR_INTERVAL_SECONDS=3600`. Concurrent agent
sessions restarted it at 09:23, 09:57, 10:58 and 12:10 ET. No interval cycle completed all
morning; the one that started at 11:58 was SIGTERMed mid-run by the 12:10 restart.

## Root cause
`desktop/daemon_runtime.py::OrchestratorDaemon._timer_loop` started every interval wait as a
fresh `interval` seconds from *now*, including the first one after `start()`. The countdown
lived only in the process, so each restart threw it away and began a new hour. With restarts
less than an hour apart the timer never ran out.

A second path did the same thing without a restart: `maybe_refresh_settings()` calls
`set_interval()` whenever a runtime-flags store write re-applies `ORCHESTRATOR_INTERVAL_SECONDS`,
even with an unchanged value, and that wake also restarts the wait. On 2026-11-21 the live store
did not hold that key, so this path was not what happened that morning. It is still open for
steady-state waits (see "Residual risk").

## Fix
The first interval wait after the timer thread starts is anchored to the last cycle's start time,
which is persisted in `OUTPUT_DIR/progress.json` (`ProgressReporter` writes `started_at` for every
cycle, manual or interval):

```
first_wait = clamp(interval - (now - last.started_at),
                   low  = min(60 s, interval),   # _FIRST_INTERVAL_WAIT_FLOOR_SECONDS
                   high = interval)
```

- `reporting/progress.py::read_last_cycle_started_at()` reads `started_at` strictly. It returns
  `None` for a missing, empty, corrupt or non-object file, a missing or non-string value, an
  unparseable timestamp, or a naive one (the writer always writes aware UTC). `read_progress()`
  was not reused because its `_parse_dt` falls back to *now*, which would make a corrupt file
  look like a cycle that just started.
- Any recorded state anchors, including a stale `running` left by a killed process. A cycle
  killed 12 minutes in is retried about 48 minutes later, not an hour or more later and not right
  away.
- `None`, a future-dated `started_at` (clock skew) or any unexpected error gives the full interval,
  which is the old behaviour. The anchored wait is never longer than the old one (CONSTRAINT #6:
  `_anchored_first_interval_wait` never raises).
- The 60 s floor: an overdue daemon runs its first cycle 60 s after start, not at once, so
  engines, APIs and the discovery file are settled and a restart that follows within a minute
  starts nothing. Once a cycle has started, its own `started_at` anchors every later restart, so
  a restart storm cannot start back-to-back cycles: at most one cycle start per interval comes
  from the anchor.
- The wait stays anchored across early wakes (`set_interval()`, or the runtime-flags refresh above
  calling it right after start) until one wait runs out. After that, every wait is the full
  interval, as before. `set_interval()` still wakes the loop at once. The next wait is anchored
  to the new interval until the first cycle fires.
- Unchanged: the 04:00–20:00 ET market-hours gate (an anchored cycle that comes due outside the
  window is skipped as before), `ALREADY_RUNNING` handling, the parked `interval <= 0` path (it
  never reads the anchor), the scheduled Robinhood login wake inside `_wait_out_interval`, and
  shutdown. Wall clock is read once, for the elapsed time. The wait itself still runs on
  `time.monotonic()`.

Tests: `tests/test_daemon_timer_anchor_last_run.py`. `tests/test_daemon_runtime.py` pins the anchor
off (an autouse fixture) so its timer tests do not depend on a `progress.json` left in the
session's shared temp `OUTPUT_DIR`.

## Why no flag
CLAUDE.md's default-value policy makes new settings that change **trading behaviour** (signals,
sizing, data sources, forecasting, execution) default to today's behaviour. This change is
scheduling only. It does not change what a cycle computes, sizes or orders. It only removes a
reset that stopped the configured cadence from happening. The interval the operator set
(`ORCHESTRATOR_INTERVAL_SECONDS`) stays the opt-in, and the wait is never longer than before. It
can be shorter, so the first cycle after a restart comes sooner (as early as 60 s). That cycle
runs the same queue, push and paper-order steps as any interval cycle, at the time the configured
cadence would have run it anyway. If the operator wants the old behaviour back, that needs a
new flag, which the feature freeze reserves for the operator's OK.

## Residual risk
- A runtime-flags store write that re-applies `ORCHESTRATOR_INTERVAL_SECONDS` (unchanged value)
  still resets a steady-state wait (after the first cycle). This is separate and not fixed here.
- `progress.json` lives under the machine-global `OUTPUT_DIR`. A standalone
  `python3 main_orchestrator.py` or `make verify` dry run also writes it. Such a run anchors the
  daemon's first wait as if it were a daemon cycle, which can delay the first interval cycle by up
  to one interval. That is no worse than before the fix.
- A manual `POST /run` just before a restart also anchors the first wait. A daemon that is not
  restarted does not reset its countdown on a manual run.
