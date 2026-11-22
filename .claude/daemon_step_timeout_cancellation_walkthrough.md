# Daemon step-timeout cancellation — walkthrough

Plan: `.claude/daemon_step_timeout_cancellation_implementation_plan.md`. Closes review findings
#1 and #2, left open by PR #1275. Write-up:
`docs/known_issues/daemon_step_timeout_leftover_threads_2026_11.md`.

## What changed

1. **`pipeline/cycle_abandon.py`** (new, stdlib-only). Each cycle gets one `threading.Event` in
   `ctx.context_extras["cycle_abandon_event"]`. `mark_cycle_abandoned` and `close_cycle` set it.
   `should_persist(ctx)` returns `not synthetic and not abandoned`. `propagate_abandon_event`
   shares the same object with the inner context.
2. **`pipeline/runner.py`.** `AsyncPipelineRunner` marks the cycle abandoned when a sync step's
   `wait_for` times out, then re-raises. The inner `PipelineRunner` starts no step once the cycle
   is abandoned.
3. **`main_orchestrator.py`.** `run_pipeline(..., abandon_event=)` propagates the Event.
   `_main_body_impl`'s `finally` calls `close_cycle(ctx)` next to `close_cycle_queue_writer`.
4. **`pipeline/production_steps.py`.**
   - `RunPipelineStep` passes the outer Event (guarded by `_accepts_kwarg`, so test stand-ins keep
     their call shape).
   - `StrategyEvalStep` replaces its write-time `synthetic` checks with a local `_writes_blocked()`
     (synthetic, or abandoned right now).
   - MacroStep's HMM `persist=` and the data-fetch freshness marker use `should_persist`.
   - Forecasting and advisory decide `persist` per symbol, and their per-symbol loops (plus
     trend/vol) return early once the cycle is abandoned. Advisory results come back as
     `("abandoned", None)` and are dropped, not counted as errors.
   - StateSnapshotStep checks at entry and again just before `_write_state_snapshot` and the HTML
     report. BrokerExecutionStep checks at entry.
5. **`desktop/daemon_runtime.py`.**
   - `_run_one_cycle` → `_run_cycle_coroutine`: a new loop with its own
     `ThreadPoolExecutor(thread_name_prefix="OrchestratorCycle-<run id[:8]>")`. When it finishes
     it cancels pending tasks, runs `shutdown_asyncgens`, calls
     `executor.shutdown(wait=False, cancel_futures=True)`, then joins this cycle's threads within
     `DAEMON_CYCLE_THREAD_JOIN_SECONDS` and logs any still alive.
   - `abandoned_threads_alive()` (also in `status()`; not added to the frozen `GET /status`
     payload) counts them, or returns None if they couldn't be measured.
6. **`settings.py`.** `DAEMON_CYCLE_THREAD_JOIN_SECONDS: float = 30.0` (ge=0).

## Disclosed limits

- **One write can still land.** A writer that passed `should_persist` just before the mark can
  still land one write. Only the agentic queue commits under a held lock.
- **One symbol's forecast is decided at its start.** `generate_forecast(persist=...)` is decided
  per symbol at the start of that symbol's fit.
- **Data-fetch threads finish.** Leftover data-fetch threads still finish their real-vendor
  `HistoricalStore` top-ups, the same class the synthetic gate keeps.
- **Wedged threads stay alive.** A thread that never returns stays alive (and counted) until the
  process restarts.

## Defaults changed

- New `DAEMON_CYCLE_THREAD_JOIN_SECONDS=30`. Before, the wait was asyncio's fixed 300 s.
- A timed-out cycle's leftover threads no longer write durable output.

## Tests

`tests/test_daemon_step_timeout_abandon.py` covers:
- the flag: all four `should_persist` combinations, first reason wins, the Event is shared, the
  readers never raise;
- the inner runner stops;
- a timed-out step is marked abandoned and its late write is skipped;
- forecasting stops mid-loop;
- the snapshot is not written once abandoned;
- `_main_body` closes the cycle even on success;
- the daemon frees the run slot in under 5 s with a wedged thread, counts it, and the count
  returns to 0 after release;
- a clean cycle leaves no threads.
