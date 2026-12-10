# Watch alert outbox: task tracker

- [x] Outbox helpers in `watch_engine.py` (path, load, add, remove, atomic, corrupt rename)
- [x] `_AlertDispatcher.submit` persists before queueing; `_process` removes per alert
- [x] `replay_watch_alert_outbox()` (expiry, malformed, Delayed prefix, counts)
- [x] `WATCH_ALERT_OUTBOX_MAX_AGE_HOURS` setting, `ALLOWED_KEYS`, `.env.example`
- [x] Daemon startup replay thread (`WatchAlertOutboxReplay`)
- [x] `flush_watch_alerts` warning text
- [x] `tests/test_watch_alert_outbox.py`; daemon test fake knows the new thread name
- [x] Docs: br28 fixes doc, known_issues README, HOW_TO_GUIDE, testing.md
- [x] Targeted tests green
- [x] Quick gate (`make local-ci ARGS="--profile quick"`): see the PR body
- [x] Push and DRAFT PR (not merged)
