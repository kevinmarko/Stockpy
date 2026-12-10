# Watch alert outbox: walkthrough

## What changed
- `watch_engine.py`: outbox helpers, persist-before-queue in `_AlertDispatcher.submit`, per-alert removal in `_process`, `replay_watch_alert_outbox()`, new flush warning text.
- `desktop/orchestrator_daemon.py`: `WatchAlertOutboxReplay` thread started before `daemon.start()`.
- `settings.py`, `shared/env_io.py`, `.env.example`: `WATCH_ALERT_OUTBOX_MAX_AGE_HOURS` (24.0, ge=0).
- Tests: `tests/test_watch_alert_outbox.py`; `tests/test_orchestrator_daemon.py` lists the new thread name among non-watcher threads.
- Docs: see the plan's documentation step.

## Behavior
A queued alert is on disk from `submit` until its push was attempted. At the next start the leftovers go out as template text, first line `(Delayed: queued <ET>; not sent before the daemon stopped)`; entries over 24 h old or malformed are dropped with a WARNING naming them. At-least-once: a stop between the POST and the removal resends one alert, marked Delayed.

## Deviations from the spec
- (Superseded by review item 1 below.) The replay was first launched before `daemon.start()`.
- Outbox write-failure test patches `watch_engine._outbox_write_locked` rather than `os.replace`: patching `os.replace` process-wide also hits the corrupt-file rename and other threads. Same code path (`_outbox_add` catches and degrades).
- Expired entries are removed from the outbox as part of replay (as are malformed ones), so they are not logged again at every start.
- RUNBOOK has no text on the shutdown alert flush, so it is unchanged; the docs paragraph went in `docs/HOW_TO_GUIDE.md` (where the dispatcher is described), not `observability-and-apis.md`.
- `tests/_process_global_caches.py` needed no change: the new module lock is not a cache and the registry test passes.

## Independent review of PR #1703 (follow-up commit)
| # | Finding | Resolution |
|---|---|---|
| 1 | Replay ran before the single-instance guard, so a second daemon that was about to abort could replay and prune the live daemon's outbox. The read-modify-write was only thread-safe, but a fallback subprocess cycle writes the same file. | Replay moved after the Control API readiness check passes (nothing runs when startup aborts). The main thread takes the snapshot (`load_watch_alert_outbox_snapshot()`: read, prune expired and malformed, one rewrite); the `WatchAlertOutboxReplay` thread only sends (`replay_watch_alert_outbox(snapshot=...)`). Every outbox read/write holds `fcntl.flock(LOCK_EX)` on `watch_alert_outbox.json.lock` inside the thread lock, non-blocking attempts for up to 5 s; on timeout a `TimeoutError` becomes a failed add (alert still queued, WARNING) or a skipped remove. A missing outbox takes no lock and creates no file. |
| 2 | A failed push during replay removed the entry. | `_send_one_alert` returns False when notify returned False or raised (`None` counts as sent); the live `_process` ignores it and still removes unconditionally. Replay removes only on success, retries the failures up to 3 attempts in all (waits 30 s, 60 s: `_REPLAY_RETRY_WAITS_SECONDS`), and leaves the rest for the next start. Log: "replayed N sent, M failed (kept for the next start), E expired, K malformed"; the result dict gained `failed`. |
| 3 | Pruning came after the `alerting` import check. | Pruning is in the snapshot, before any import. |
| 4 | Malformed entries without an id (or non-dicts) stayed. | The snapshot rewrites the file keeping only well-formed, unexpired entries; `_outbox_remove` ignores `None` ids. |
| 5 | An OSError on read moved the file aside. | Only `ValueError` (JSON, UTF-8, schema) sets it aside; an OSError propagates, so `_outbox_add` returns False and `_outbox_remove` logs and skips. A file that could not be read is never overwritten. |
| 6 | No fsync. | The temp file is written with `open()`, flushed and fsynced before `os.replace`. |
| 7 | Source-text startup test. | Replaced with two behavioural `run_forever` tests in `tests/test_orchestrator_daemon.py`: the thread is created and started after the API thread and `daemon.start()`, its target calls the replay with the snapshot, and nothing is read or started when startup aborts on a bind failure. |
| nits | Marker, wording, zero | Title is `[Delayed] <title>`; message line is `(Delayed: queued <stamp> ET; not sent before the daemon stopped)`; the setting description and HOW_TO_GUIDE say 0 drops every leftover at start. |

Deviation: replay skips the retry waits when `ALERT_NTFY_TOPIC` is unset (`notify` returns False then, and waiting cannot help); the entries stay until the max age. The thread is started only when the snapshot has entries to send; otherwise the counts are logged on the main thread.
