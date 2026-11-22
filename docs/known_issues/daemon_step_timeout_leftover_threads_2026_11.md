# Timed-out pipeline steps kept writing, and held the run slot for 5 minutes (2026-11)

**Status: Fixed (2026-11-22).** Found by a code review of the daemon (review findings #1 and #2,
left open by PR #1275).

## Symptom

- **Leftover writes.** When a synchronous pipeline step hit `PIPELINE_STEP_TIMEOUT_SECONDS`, the
  cycle was recorded FAILED, but the step's worker thread kept running. It kept changing the
  shared `RunContext` and writing forecast-ledger rows, `dead_letter.json`, cap-audit and
  symbol-rating rows, the PIT snapshot and `state_snapshot.json`, possibly while the next cycle
  wrote the same things. `RunPipelineStep` wraps the whole inner pipeline (Macro → TrendVol →
  Processing → Forecasting → StrategyEval) in one such thread.
- **Held run slot.** `OrchestratorDaemon._run_one_cycle` ran the cycle with `asyncio.run()`, which
  ends by joining the loop's default executor for up to 300 s
  (`asyncio.constants.THREAD_JOIN_TIMEOUT`), and that includes threads whose `wait_for` already
  timed out. So `POST /run` answered 409 for up to 5 minutes after a step or a data fetch timed
  out.

## Root cause

CPython cannot stop a thread. `asyncio.wait_for(asyncio.to_thread(step.run, ctx), timeout)` only
stops *waiting*. Only the agentic queue had a run-ownership token
(`pipeline/agentic_queue.py::close_cycle_queue_writer`), so every other writer kept going. The
300 s join was hiding part of the overlap: it was the only thing keeping a leftover thread from
running alongside the next cycle, which is why the two findings had to be fixed together.

## Fix

- **`pipeline/cycle_abandon.py`.** Each cycle gets one `threading.Event`, shared by reference with
  `run_pipeline`'s inner `RunContext`. `AsyncPipelineRunner` marks the cycle abandoned when a step
  times out, and `main_orchestrator._main_body_impl` closes the cycle in its `finally` on every
  exit.
- **Writers.** Every write the synthetic-data gate already skips now checks
  `should_persist(ctx)` (not synthetic and not abandoned) when it writes. In the per-symbol
  forecast and advisory calls, that is per symbol.
- **Winding down.** The inner `PipelineRunner` starts no further step once the cycle is abandoned.
  The per-symbol loops (trend/vol, forecasting, advisory) return early, so a leftover thread stops
  at its next checkpoint.
- **Bounded join.** The daemon runs each cycle on its own named executor
  (`OrchestratorCycle-<run id>`). It joins those threads for at most
  `DAEMON_CYCLE_THREAD_JOIN_SECONDS` (default 30) and then frees the run slot. Threads still
  running are logged and counted in `OrchestratorDaemon.status()["abandoned_threads_alive"]`
  (daemon-side only; the frozen `GET /status` contract is unchanged).
- **Fresh warm engines after a leftover.** A leftover thread writes nothing durable, but it can
  still mutate the shared in-memory warm engines (`EngineContext`, e.g. the MacroEngine's
  persistent HMM detector mid-`fit()`) and the warm `DataEngine`. When the bounded join leaves
  any thread alive, `_run_one_cycle` rebuilds both before freeing the run slot, so the next
  cycle never reuses a half-mutated engine. If the rebuild fails, the warm engines are dropped
  (`engines_warm: false`) and each cycle builds its own until the daemon restarts. An unmeasurable
  thread count is treated as unknown and does not trigger a rebuild.
- **Slot freed before the run-history write.** The final `RunRecord` is published and the run
  slot cleared before the `pipeline_runs` SQLite write, so a locked DB cannot hold `POST /run`
  at 409.

## Disclosed limits

- **One write can still land.** Check-then-write is not atomic: a thread that passed the check
  just before the cycle was marked can still land one in-flight write (one symbol's ledger row,
  or one file replace). Only the agentic queue commits under a held lock (`commit_guard`).
- **One symbol's forecast is decided at its start.** `generate_forecast(persist=...)` is decided
  when that symbol's forecast starts, so a mark during that one symbol's fit does not stop its
  `record_forecasts` call.
- **Data-fetch threads finish.** Leftover data-fetch threads still finish their vendor calls and
  the `HistoricalStore` top-up of real vendor bars. This is the same "real vendor archive is
  kept" class the synthetic gate keeps. They hold the shared FMP limiter until they return.
- **Wedged threads stay alive.** A thread that never returns stays alive (and counted) until the
  process restarts. The existing pipeline-stall alert covers a persisting wedge.

## Tests

`tests/test_daemon_step_timeout_abandon.py`; engine rebuild and slot ordering:
`tests/test_daemon_runtime.py::TestReviewRound2Lifecycle`.
