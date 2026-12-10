# Watch alert outbox: implementation plan (batch review 28 br007)

## Problem
`run_watch_engine` queues alerts on the background dispatcher (in-memory) and saves `watch_state.json` at once.
Watch rules are edge-triggered, so an alert lost to a stop (restart, deploy, crash, SIGKILL) before the push never fires again. The shutdown flush gets a few seconds; a crash gets none.

## Design (chosen): persisted outbox replayed at daemon start (at-least-once)
Rejected: save `watch_state` only after delivery. The next cycle would re-evaluate against stale state and fire duplicates every cycle while a batch is in flight, and the state commit would wait on an LLM-bound thread.

1. `OUTPUT_DIR/watch_alert_outbox.json` (path resolved per call), `{"version":1,"alerts":[{id,queued_at,dashboard_url,alert{...}}]}`. Atomic writes, one module lock, helpers `_outbox_path/_load/_add/_remove` in `watch_engine.py`, none raises; a corrupt file is renamed `.corrupt-<stamp>`.
2. `_AlertDispatcher.submit` (queued branch) writes entries before `queue.put`, carrying ids with the batch. A failed write still queues (WARNING).
3. `_process` removes each alert's id after its push attempt (sent or failed); if `alerting` cannot be imported the ids stay.
4. `replay_watch_alert_outbox(max_age_hours=None)`: drops expired (new `WATCH_ALERT_OUTBOX_MAX_AGE_HOURS`, default 24) and malformed entries with WARNINGs, sends the rest as template text with a `(Delayed: queued <ET time> before a daemon restart)` first line, removes each after its attempt, returns counts, never raises, no-op without a file.
5. `desktop/orchestrator_daemon.py`: replay launched in a daemon thread `WatchAlertOutboxReplay` before `daemon.start()`, errors logged, never blocks startup.
6. `flush_watch_alerts` leftover WARNING says the rest stays in the outbox for the next start.

Duplicates: a stop between the ntfy POST and the removal resends one alert, marked Delayed. Accepted.

## Defaults changed
New `WATCH_ALERT_OUTBOX_MAX_AGE_HOURS=24` (ships on; in `shared/env_io.ALLOWED_KEYS` and `.env.example`).

## Tests
`tests/test_watch_alert_outbox.py` (write-before-send, drain empties, br007 end to end, stop mid-batch + replay with Delayed prefix and no LLM, expiry, malformed, corrupt file, write failure, missing file, never raises, daemon wiring). `tests/test_orchestrator_daemon.py`: the new thread name is a known non-watcher thread.

## Documentation update step
`docs/known_issues/batch_review_28_fixes_2026_12.md` (br007 fixed, footer 12/0), `docs/known_issues/README.md` row, `docs/HOW_TO_GUIDE.md` alert-commentary paragraph (outbox, replay, max age, at-least-once), `docs/architecture/testing.md`. CLAUDE.md/AGENTS.md: no change. RUNBOOK: no shutdown-alert-flush text exists, so nothing to amend.
