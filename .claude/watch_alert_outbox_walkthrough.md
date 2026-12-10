# Watch alert outbox: walkthrough

## What changed
- `watch_engine.py`: outbox helpers, persist-before-queue in `_AlertDispatcher.submit`, per-alert removal in `_process`, `replay_watch_alert_outbox()`, new flush warning text.
- `desktop/orchestrator_daemon.py`: `WatchAlertOutboxReplay` thread started before `daemon.start()`.
- `settings.py`, `shared/env_io.py`, `.env.example`: `WATCH_ALERT_OUTBOX_MAX_AGE_HOURS` (24.0, ge=0).
- Tests: `tests/test_watch_alert_outbox.py`; `tests/test_orchestrator_daemon.py` lists the new thread name among non-watcher threads.
- Docs: see the plan's documentation step.

## Behavior
A queued alert is on disk from `submit` until its push was attempted. At the next start the leftovers go out as template text, first line `(Delayed: queued <ET> before a daemon restart)`; entries over 24 h old or malformed are dropped with a WARNING naming them. At-least-once: a stop between the POST and the removal resends one alert, marked Delayed.

## Deviations from the spec
- The replay thread is launched immediately before `daemon.start()` (the spec said "before the first cycle can run"); `start()` is where cycles can begin.
- Outbox write-failure test patches `watch_engine._outbox_write_locked` rather than `os.replace`: patching `os.replace` process-wide also hits the corrupt-file rename and other threads. Same code path (`_outbox_add` catches and degrades).
- Expired entries are removed from the outbox as part of replay (as are malformed ones), so they are not logged again at every start.
- RUNBOOK has no text on the shutdown alert flush, so it is unchanged; the docs paragraph went in `docs/HOW_TO_GUIDE.md` (where the dispatcher is described), not `observability-and-apis.md`.
- `tests/_process_global_caches.py` needed no change: the new module lock is not a cache and the registry test passes.
