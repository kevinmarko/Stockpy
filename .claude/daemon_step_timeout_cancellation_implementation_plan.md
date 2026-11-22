# Daemon: stop timed-out steps from writing, and bound the post-timeout wait (review findings #1, #2)

Repo copy on the branch: `.claude/daemon_step_timeout_cancellation_implementation_plan.md` (+ `_task.md`, `_walkthrough.md`).

## Context

The daemon review (PR #1275) left two linked findings open:

- **#1 — a timed-out sync step keeps running.** `pipeline/runner.py::AsyncPipelineRunner` runs each sync step as `asyncio.wait_for(asyncio.to_thread(step.run, ctx), PIPELINE_STEP_TIMEOUT_SECONDS)`. On timeout the cycle fails, but the thread can't be killed. It keeps changing `ctx` and writing to the DB and files. `RunPipelineStep` wraps the whole inner pipeline (Macro → TrendVol → Processing → Forecasting → StrategyEval) in one such thread. Today only `AgenticQueueStep` is protected, by its run-ownership token (`pipeline/agentic_queue.py::claim_queue_writer` / `close_cycle_queue_writer`).
- **#2 — after a timeout, `asyncio.run` waits up to 300 s for leftover threads.** `OrchestratorDaemon._run_one_cycle` uses `asyncio.run(...)`, which ends with `shutdown_default_executor(THREAD_JOIN_TIMEOUT=300)`. That keeps `_current_run_id` set (POST /run → 409) for up to 5 minutes after a step or fetch timed out. Today this wait is also the only thing keeping a leftover thread from overlapping the next cycle, so #2 must not ship without #1.

Goal: once a cycle has timed out, its leftover threads write nothing durable and stop at the next checkpoint. The daemon releases the run slot within a short, configurable wait, not 300 s.

Under the feature freeze this is a bug fix, so it is allowed. It is runtime-tier work, so it goes on a branch with a PR.

## Approach: an "abandoned cycle" flag that reuses the synthetic-data gate's checkpoints

The synthetic-data gate (`pipeline/synthetic_gate.py`) already lists every durable writer in the cycle. Each one checks `is_cycle_synthetic(ctx)` or receives a `persist=` flag derived from it, and the flag is copied into the inner `run_pipeline` context with `propagate_synthetic_flag`. We reuse exactly those checkpoints instead of finding the writers again.

### 1. New leaf module `pipeline/cycle_abandon.py` (stdlib only, like `synthetic_gate.py`)
- `ABANDON_EVENT_KEY = "cycle_abandon_event"`. Holds one `threading.Event` per cycle, created lazily in `ctx.context_extras`.
- `cycle_abandon_event(ctx) -> threading.Event`: get it, or create it.
- `mark_cycle_abandoned(ctx, reason)`: set the event, record the reason and log one WARNING. Idempotent.
- `is_cycle_abandoned(ctx) -> bool`.
- `should_persist(ctx) -> bool`: `not is_cycle_synthetic(ctx) and not is_cycle_abandoned(ctx)`. The single check every writer calls.
- `propagate_abandon_event(outer_ctx, inner_ctx)`: share the **same** Event object with the inner context, so marking the outer one also stops the inner steps.

### 2. Mark the cycle abandoned
- `pipeline/runner.py::AsyncPipelineRunner.run`: on the `TimeoutError` from `wait_for(to_thread(...))`, call `mark_cycle_abandoned(ctx, f"step {step.name} timed out")` before re-raising.
- `main_orchestrator._main_body_impl`'s existing `finally` (next to `close_cycle_queue_writer`): mark the cycle abandoned on **every** exit, success included. After the runner returns, nothing from this cycle may write. This also covers the data-fetch `wait_for` timeouts.

### 3. Leftover threads stop at the next checkpoint
- `pipeline/runner.py::PipelineRunner.run` (the inner sync runner): before each step, if `is_cycle_abandoned(ctx)`, log and return. A wedge in Forecasting then never reaches StrategyEval.
- The per-symbol loops in `TrendVolatilityStep`, `ForecastingStep`, `StrategyEvalStep` and `AdvisoryOverlayStep._eval_one` return early per symbol once the cycle is abandoned. Their `ThreadPoolExecutor.map` calls then drain quickly instead of finishing the whole universe.
- `main_orchestrator.run_pipeline` gains an `abandon_event=` keyword. `RunPipelineStep` passes the outer event, and `run_pipeline` calls `propagate_abandon_event`. This follows the `data_is_synthetic=` / `_accepts_kwarg` pattern `RunPipelineStep` already uses.

### 4. Every durable writer checks `should_persist(ctx)` at write time
- Replace each `not is_cycle_synthetic(ctx)` that gates a write with `should_persist(ctx)`.
- Where a flag is computed once at the top of a step and then reused per symbol (`ForecastingStep`'s `persist_forecasts`, `AdvisoryOverlayStep`'s `persist_forecast`), compute it per call inside the per-symbol function, so a cancel during the loop takes effect for the next symbol.
- Writers to change (from the synthetic-gate inventory in `pipeline/synthetic_gate.py` and `.claude/synthetic_data_gate_inner_writers_walkthrough.md`):
  - AsyncDataFetchStep: the freshness marker.
  - MacroStep: the `macro_history` top-up and the HMM calibration (`persist=`).
  - ForecastingStep: `generate_forecast(persist=...)`.
  - StrategyEvalStep: PIT snapshot, `dead_letter.json`, cap-audit and symbol-rating rows, sizing-cap alert, `_refresh_dynamic_signal_weights(persist=)`.
  - AdvisoryOverlayStep: `persist_forecast`.
  - StateSnapshotStep: the snapshot, `history/` and the dashboards. Check again immediately before each atomic replace, not only at step entry.
  - BrokerExecutionStep: async, so never left running in a thread, but it also gets an entry check for defense in depth.
- `AgenticQueueStep` keeps its ownership token unchanged. The token already guarantees the queue commits atomically under a lock.
- **Disclosed limit:** check-then-write is not atomic. A thread that passes the check just before the cycle is marked can still land **one** in-flight write (at most one symbol's row, or one file replace). Only the queue gets a lock-held commit guard. Extending a `commit_guard`-style lock to every writer is out of scope; say so in the walkthrough.

### 5. Finding #2: bounded executor shutdown in the daemon
- `desktop/daemon_runtime.py::_run_one_cycle`: replace `asyncio.run(...)` with an explicit `asyncio.Runner`-equivalent: new loop → `run_until_complete(main)` → cancel remaining tasks → `shutdown_asyncgens()` → `shutdown_default_executor(timeout=settings.DAEMON_CYCLE_THREAD_JOIN_SECONDS)` → `loop.close()`.
- New setting `DAEMON_CYCLE_THREAD_JOIN_SECONDS` (int, default **30**; validator ≥ 0). It ships on per the default-value policy. Not a `DANGEROUS_KEYS` member.
- When the join times out, log WARNING with the names of the still-alive threads. Keep a count of abandoned-but-alive cycle threads on the daemon and expose it in `status()` as `abandoned_threads_alive` (an int, honestly measured with `threading.enumerate()` by name prefix). The existing stall alert covers a persisting wedge.
- `main_orchestrator.py`'s standalone `asyncio.run(main(...))` is unchanged. That process exits anyway.

### 6. Out of scope (stated in the PR)
- Real thread cancellation (not possible in CPython).
- The leftover data-fetch threads (`fetch_*_raw`) still finish their vendor calls and the `HistoricalStore` top-up of **real** vendor bars. That is the same "real vendor archive is kept" class the synthetic gate already keeps. They do hold the shared FMP limiter until they return.

## Files to change
- New: `pipeline/cycle_abandon.py`
- `pipeline/runner.py` (both runners)
- `main_orchestrator.py` (`run_pipeline` kwarg + propagation, `_main_body_impl` finally)
- `pipeline/production_steps.py` (writer checks and per-symbol early exits: the pattern above, applied at each synthetic-gate checkpoint)
- `macro_engine.py` / `forecasting_engine.py`: no signature change; callers pass `persist=should_persist(ctx)`
- `desktop/daemon_runtime.py` (bounded loop shutdown, `abandoned_threads_alive` status field)
- `settings.py` (+ `.env.example` entry if the repo keeps one), then regenerate `docs/settings_liveness.json` and `docs/settings_field_census.*`
- `api/control_api.py`: only if the `GET /status` serializer needs the new field. Check `tests/test_control_api.py`'s frozen-shape test; if the contract is frozen, keep the count in logs and the RunRecord only.

## Documentation updates (part of the deliverable)
- New `docs/known_issues/daemon_step_timeout_leftover_threads_2026_11.md` (root cause, fix, disclosed one-write race, status), indexed in `docs/known_issues/README.md`.
- `docs/architecture/orchestration-entrypoints.md` and `docs/architecture/webapp-and-gui.md` (daemon section): the abandon flag, `DAEMON_CYCLE_THREAD_JOIN_SECONDS`, and the new status field.
- `pipeline/synthetic_gate.py` module docstring: writers now call `should_persist(ctx)`.
- `CLAUDE.md` / `AGENTS.md` (mirrored): extend the Synthetic-data gate bullet with one sentence: "a writer checks `pipeline/cycle_abandon.py::should_persist(ctx)` (synthetic **or** abandoned) at write time."
- `docs/RUNBOOK.md`: one line in the stalled-cycle playbook about `abandoned_threads_alive`.

## Tests (new file `tests/test_daemon_step_timeout_abandon.py`; extend existing ones where they already cover a writer)
- `cycle_abandon` unit tests: the event is shared between outer and inner contexts; `should_persist` covers all four synthetic/abandoned combinations.
- Runner: a sync step that sleeps past a tiny `PIPELINE_STEP_TIMEOUT_SECONDS` and then writes to a sentinel store → the write is skipped, and the cycle is marked abandoned with a reason.
- Inner `PipelineRunner`: when abandoned before step 2, steps 2..n never run.
- ForecastingStep: abandoned mid-loop → no `persist=True` calls after the mark (patch `generate_forecast` to record its `persist` argument).
- StateSnapshotStep: abandoned → no `_write_state_snapshot` call.
- Daemon: `_run_one_cycle` with a stubbed `_main_body` that leaves a `to_thread` worker blocked on an Event → returns within `DAEMON_CYCLE_THREAD_JOIN_SECONDS + slack`, the record is FAILED, `is_running` is False, and the worker is reported alive. Release the worker in the test's teardown.
- Regression: `_main_body_impl`'s finally marks the cycle abandoned after a **successful** run.
- Existing suites that must stay green: `test_synthetic_*`, `test_daemon_runtime.py`, `test_daemon_advisory_shadow_equivalence.py`, `test_state_snapshot_parity.py`, `test_control_api.py`, `test_agentic_queue*`.

## Verification
1. Targeted tests above + `pytest tests/test_daemon_runtime.py tests/test_daemon_step_timeout_abandon.py`.
2. `python -m ruff check . --select=F821,F822,F823,E9` and `make ci`.
3. `make local-ci`; paste the table in the PR.
4. Manual on a restarted daemon (operator's call): set `PIPELINE_STEP_TIMEOUT_SECONDS` low in the runtime-flags store, trigger `POST /run`, and confirm that `GET /status` stops showing the run as running within about 30 s of the timeout, that the log shows the abandon WARNING, and that no `forecast_tracker` rows are added after the abandon timestamp. Then restore the flag.

## Defaults changed (say so in the PR)
- New `DAEMON_CYCLE_THREAD_JOIN_SECONDS=30` (was effectively 300, hard-coded by asyncio).
- Behavior: a timed-out cycle's leftover threads no longer write durable output. A timed-out cycle frees the run slot about 30 s after the timeout instead of up to 300 s.
