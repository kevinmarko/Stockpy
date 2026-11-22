# Daemon review: bottleneck and bug fixes — walkthrough

Branch: `callingallships/daemon-review-bottlenecks-293745`

A code review of the orchestrator daemon (`desktop/daemon_runtime.py`, `pipeline/runner.py`,
`pipeline/production_steps.py`) found 9 problems. This change fixes 7 of them. It skips two
and says why below.

## Fixed

| # | Where | Problem | Fix |
|---|-------|---------|-----|
| 3 | `_timer_loop` | An interval cycle that ran past the interval was skipped (ALREADY_RUNNING), and the next try came a whole interval later, so the run rate halved | `_wait_for_interval_overrun`: when the run still in flight is an **interval** run, check every `_INTERVAL_OVERRUN_POLL_SECONDS` (5 s) and start the next cycle as soon as it finishes. The market-hours gate is checked again first. An overlapping manual run is still skipped as before |
| 4 | `_timer_loop` | The Google Trends download ran on the timer thread and held up the interval cycle, the scheduled login and the stall check | `_start_background_google_trends_refresh`: a single-flight daemon thread; no-op when `GOOGLE_TRENDS_ENABLED` is off |
| 5 | `maybe_refresh_settings` | The stat was recorded before `apply_overrides()`, so a failed apply was never retried | On an apply exception, reset `_last_seen_store_stat` to `_STORE_UNCHECKED`; the next tick retries |
| 6 | `trigger_run` | If `Thread.start()` raised, `_current_run_id` was never cleared, so every later trigger got ALREADY_RUNNING | On a failed start: mark the record FAILED, release the slot, re-raise |
| 7 | `_run_one_cycle` | A new `RunHistoryStore()` (engine + `create_all`) was built every cycle and never disposed | Built lazily once per daemon and reused |
| 8 | `trigger_run` | The stall check (which can send a push alert) ran on the `POST /run` request thread | `_start_background_stall_check`: a single-flight daemon thread |
| 9 | `AdvisoryOverlayStep._evaluate` | A symbol whose advisory evaluation failed got conviction 0.0 and position 0.0 (CONSTRAINT #4) | Both the up-front fill and the final `.map()` blank now use NaN (as the fallback path at line ~3169 already did). The readers (`_safe_float_or_none`, `diagnostics_and_visuals._num`) already handle NaN |

## Skipped (needs its own reviewed plan)

- **#1 — timed-out sync steps keep running.** `wait_for(to_thread(step.run))` cannot stop
  the worker thread. Stopping it properly means giving every durable writer in the inner
  pipeline, the advisory step and the snapshot step a cooperative cancel or ownership check,
  like the one the agentic queue already has. That is runtime-tier work and needs a plan.
- **#2 — after a timeout, `asyncio.run` waits up to 300 s for leftover threads.** This was
  left alone on purpose. Today that wait is what keeps a timed-out step from overlapping the
  next cycle. Cutting it short before #1 is fixed would let a timed-out step keep writing
  while a new cycle runs. #1 and #2 should land together.

## Tests

- New: `tests/test_daemon_runtime.py::TestReviewFixesDaemonBottlenecks` (the slot is
  released when the thread start fails; a failed settings apply is retried on the same file
  content).
- Updated: `tests/test_daemon_advisory_shadow_equivalence.py::test_per_symbol_failure_is_dead_lettered`
  now expects NaN, not 0.0.
- Regenerated `docs/settings_liveness.json` and `docs/settings_field_census.{json,md}`. The
  counts changed by exactly the new settings reads.

## Defaults and behavior

No settings defaults changed. The paper pipeline behaves differently in one way: an interval
cycle that overruns its interval is now followed straight away by the next cycle instead of
waiting a whole interval. The running daemon picks this up only after a restart.
