# Watch outbox keeps failed pushes: walkthrough (2026-12-18)

Batch review 29 finding br004 (`docs/known_issues/batch_review_29_fixes_2026_12.md`). Operator decisions
2026-12-18: "Keep br004 failed pushes in the outbox, as recommended", then "add the hourly retry".

**The defect.** The background dispatcher removed each outbox entry after its push, whether or not the push
succeeded. The watch state is saved when the batch is queued, so the edge never fires again, and a transient
ntfy failure lost the alert for good.

**Change 1, keep.** In `_AlertDispatcher._process`, the entry is removed only when `_send_one_alert` returns
True, or when `ALERT_NTFY_TOPIC` is unset. `notify()` returns False for "no topic" too, and replaying to
nowhere helps nobody. A batch with kept entries logs one WARNING.

**Change 2, retry hourly.** Keeping alone was not enough. The replay ran only at a daemon start, entries
expire after `WATCH_ALERT_OUTBOX_MAX_AGE_HOURS` (24), and the daemon runs for days. So:
- The dispatcher remembers its own failed ids in memory (`_kept`).
- `pipeline/agentic_queue.py::run_watch_engine` calls `watch_engine.retry_kept_watch_alerts()` every cycle,
  right after its queue-ownership check, quiet cycles included. A cycle that lost the queue retries nothing.
- The call queues a `_RETRY` job on the dispatcher thread; the cycle never waits.

Each retry:
- sends `[Delayed] ...`, with first line `(Delayed: queued <ET>; the first push failed)`;
- removes the entry on success and keeps it on another failure;
- drops it with a WARNING past the max age;
- drops everything when no topic is set;
- stops at shutdown, leaving the rest on disk for the next start's replay.

Only this process's ids are retried, never another process's outbox entries (no double send, br005's race).

**Proof.** `tests/test_watch_alert_outbox.py`:
- `TestBatchReview29KeepFailedLivePushes`: 3 of 4 fail on main.
- `TestBatchReview29HourlyRetry` and `TestBatchReview29RetryHookInTheCycle`: new API.

1111 tests pass across the 14 files touching `agentic_queue`/`watch_engine`.

**Docs.** `docs/HOW_TO_GUIDE.md` (watch alerts section) and `docs/architecture/testing.md`.
