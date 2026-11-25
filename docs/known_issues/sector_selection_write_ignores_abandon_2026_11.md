# The sector-selection correlation write ignored the synthetic/abandon gate (2026-11)

**Status:** Fixed (2026-11-25). Found by the T4 `pipeline/` bug sweep
(`.claude/bug_sweep_pipeline_2026_11_findings.md`, finding P7; backlog item B6). Severity 4 (LOW).
Reachable only with `SECTOR_SELECTION_ENABLED=true` (default off). No setting changed.

## Symptom

`StrategyEvalStep.run` calls `pipeline/production_steps.py::_apply_sector_selection`, which calls
`sector_selection_engine.run_sector_selection`, which writes each target's ranking with
`SectorCorrelationStore.record_correlations`. That durable write had no `should_persist(ctx)` /
`_writes_blocked()` check, unlike every other write in the step. So:

- a synthetic cycle (`MockDataEngine` data) could persist rankings built on fake data;
- a thread left running after `RunPipelineStep` timed out (an abandoned cycle,
  `docs/known_issues/daemon_step_timeout_leftover_threads_2026_11.md`) could keep writing rows. The
  per-target SBERT ranking is the slow part, so this window is real.

## Fix

- `run_sector_selection(..., may_persist=None)`: when given, it is called right before each
  `record_correlations`. A falsy answer, or one that raises, skips that write (fails closed); the ranking is still
  returned. `None` keeps the old behaviour for other callers.
- `_apply_sector_selection(dashboard_df, may_persist=None)` returns before any work when the gate is already
  closed (the ranking is only computed to be persisted), and passes the gate through.
- `StrategyEvalStep` passes `may_persist=lambda: should_persist(ctx)`, checked at write time, as
  `pipeline/cycle_abandon.py` requires.

## Regression test

`tests/test_production_steps_sector_selection.py::TestWriteTimePersistGate`:

- a closed gate at entry runs no ranking and writes nothing;
- a cycle abandoned after the first target's write stops the second target's write. The real
  `run_sector_selection` runs, with heat, descriptions and ranking stubbed;
- a gate that raises fails closed and does not raise.

Before the fix these fail with `TypeError: _apply_sector_selection() got an unexpected keyword argument
'may_persist'`: there was no way to gate the write.
