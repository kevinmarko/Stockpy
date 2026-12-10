# Alert commentary off the cycle: walkthrough (2026-12-10)

Plan: `.claude/alert_commentary_offcycle_implementation_plan.md`. Branch `alert-commentary-offcycle`.

## What changed

- **Cheaper model (A).** New `LLM_COMMENTARY_ALERT_CLAUDE_MODEL` (default: a Haiku-tier model; the ID lives only in
  that setting's default). `llm/router.py::_construct_provider` takes `claude_model=`; only `get_alert_provider()`
  passes it. `get_rationale_provider()` and every other caller are unchanged. Gemini ignores it.
- **Cache key (B).** `llm/commentary.py::generate_alert_commentary` passes a 16-hex `variant` (hash of model when the
  provider is Claude, rule type, trigger detail and template) to `make_cache_key`. Two same-day alerts for one
  symbol and rule no longer share text. Old entries miss once.
- **Background dispatcher (C).** `watch_engine.py`:
  - `_fetch_alert_commentary` / `_send_one_alert` are the shared per-alert pieces; the synchronous
    `dispatch_watch_alerts` is built from them (same behavior as before).
  - `_AlertDispatcher`: one lazily started, lock-guarded daemon thread; per batch, daemon worker threads
    (at most `LLM_COMMENTARY_ALERT_MAX_CONCURRENCY`) fetch commentary, the batch waits at most
    `LLM_COMMENTARY_ALERT_BATCH_DEADLINE_SECONDS`, then every alert is pushed in its original order (commentary if
    it arrived, else the template). One summary line per batch.
  - `submit_watch_alerts`, `flush_watch_alerts(timeout)`, `drain_watch_alerts`, `reset_watch_alert_dispatcher`,
    `alert_commentary_configured`, `background_alerts_active`.
- `pipeline/agentic_queue.py::run_watch_engine` submits when `background_alerts_active()` (master switch on, alert
  provider key set, `LLM_COMMENTARY_ALERT_BACKGROUND` on), else dispatches synchronously. Gates and ownership check
  are untouched; the log says "queued" or "dispatched".
- `desktop/orchestrator_daemon.py::_teardown` calls `flush_watch_alerts(min(5 s, time left))` after
  `daemon.shutdown()` and before the terminal discovery write, inside the one shutdown deadline.

## Settings added (all ship on, non-secret, in `ALLOWED_KEYS` and `.env.example`)

| Setting | Default |
|---|---|
| `LLM_COMMENTARY_ALERT_CLAUDE_MODEL` | Haiku-tier model ID |
| `LLM_COMMENTARY_ALERT_BACKGROUND` | `True` |
| `LLM_COMMENTARY_ALERT_MAX_CONCURRENCY` | `4` (1..16) |
| `LLM_COMMENTARY_ALERT_BATCH_DEADLINE_SECONDS` | `60.0` |

The stale `LLM_COMMENTARY_ENABLED` description was corrected.

## Test isolation

`watch_engine._DISPATCHER` is a RESETTABLE attr in `tests/_process_global_caches.py`. The root conftest's
`_restore_process_global_caches_after_each_test` stops the dispatcher thread (`reset_watch_alert_dispatcher`) before
`restore` rebinds the attribute; a separate autouse fixture would tear down after the restore and orphan the thread.

## Verification

See the task file for the commands and counts.

## Review fixes (second commit)

- `_unsent` is changed in two places only (`submit` adds, `_finish_batch` releases) and a batch is released only
  after its "Watch alerts sent" summary is logged, so `drain`/`flush` cannot return before the summary exists
  (this was a ~50% flake under `-n 4`). The flush count is therefore per unfinished batch.
- A failure in the commentary phase (including thread start) or an `alerting` import failure no longer loses the
  batch: the first degrades to template text for every alert (logged); the second is logged as an error.
- The concurrency cap is one dispatcher-wide `BoundedSemaphore`, acquired per LLM call with a wait bounded by the batch
  deadline, so stragglers from a deadline-hit batch count against the next one.
- `llm/cache.py` `cache_get`/`cache_put` take a module lock around the read-modify-write.
- `flush_watch_alerts` is terminal: it closes the dispatcher and leaves the abort set. A later `submit` sends template
  text synchronously (logged). `reset`/`stop` sets `_stopped` under the thread lock, so nothing can start a new thread.
- The cache-key variant also hashes the alert's `priority`.

## Known limits

- Provider status recording is shared: both alert and rationale calls record under the one "claude" status, so a
  bad alert model (or a rejected alert call) can flip the shared Claude status. Not changed here.
- Stragglers past a batch deadline finish on their own (bounded by `LLM_COMMENTARY_TIMEOUT_SECONDS`) but now hold a
  global slot until they do.
- A cycle that later times out still has its already-submitted alerts sent, as before.
- The shutdown flush ceiling is 5 s; alerts it cannot send in time are counted in a WARNING.
- Not covered by a test: the `_teardown` call site itself (the existing teardown-budget tests stay green).
