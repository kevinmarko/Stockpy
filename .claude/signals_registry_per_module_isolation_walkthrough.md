# Signals registry per-module isolation — walkthrough

Backlog B1 / signals sweep P1. Plan: `.claude/signals_registry_per_module_isolation_implementation_plan.md`.
Write-up: `docs/known_issues/signal_registry_module_exception_aborts_cycle_2026_11.md`.

## What was wrong
`SignalRegistry.run_pre_compute`, `compute_all` and `compute_all_vectorized` looped over the
modules with no try/except. The first module that raised ended the loop. For `run_pre_compute`
that also ended `StrategyEvalStep`, because the step calls it unwrapped, so the cycle got no
scores at all.

## What changed (signals/registry.py only)
- `run_pre_compute`: each module's call is wrapped. Before the call the registry takes a shallow
  snapshot of the shared `SignalContext` (each dict field copied). If the call raises, the
  registry restores the snapshot, logs the module name and the exception at WARNING, records the
  name in `last_pre_compute_failed` (also folded into `last_pre_compute_skipped`) and continues.
  The rollback matters because modules write their dict fields in place: a module that wrote
  half its ranks and then raised would otherwise leave a partial field that later readers
  (per-ticker `compute`, dashboard columns) treat as real.
- `compute_all` / `compute_all_vectorized`: each call is wrapped, and a failure leaves the module
  out of the dict (the same shape as the existing missing-feature skip). Modules in
  `last_pre_compute_failed` are also left out, because with an empty context their output would be
  a placeholder.
- Why fold the failures into `last_pre_compute_skipped`: its one consumer,
  `production_steps._module_score_rows` (the per-module score panel and module sleeves), already
  uses it to mean "this module's outputs are placeholders this cycle, do not record them".

## The aggregator (checked, not changed)
`SignalAggregator.aggregate` / `aggregate_vectorized` start from 50 and add `score × weight` for
each module that is present. An absent module adds nothing, and the other weights are not
renormalised. That is the aggregator's documented design (its non-finite guard also says "never
renormalized"), so the brief's "renormalises over survivors" premise does not hold. Surviving
modules are scored exactly as if the failing module had never been registered, which the tests
check bit for bit.

## Evidence
- New tests in `tests/test_signal_registry.py` (10): old registry → 10 failed / 10 passed; new
  registry → 20 passed. (The old file was put back in place with `git show origin/main:...`, not
  by stashing.)
- Targeted: `tests/test_signal_registry.py` + `tests/test_aggregator_nan_guard.py` (`-n 3`): 45 passed.
  (No `tests/test_signal_aggregator*.py` file exists.) Every test file importing the registry or
  aggregator (36 files, `-n 3`, not network): 1293 passed.
- `scripts/local_ci.py --profile quick` at 967affc: lint, webapp typecheck/test/build and bandit
  PASS; ml-audit and ml-lookahead SKIPPED (no watched path changed).

## Not done / follow-ups
- Signals sweep P2 (`signals/multifactor.py` raises on a duplicate `Symbol`) is the known trigger
  and stays unfixed. With this change it costs only the multifactor module for that cycle.
