# One signal module raising aborted every later module and StrategyEval (2026-11)

**Status:** Fixed 2026-11-25 (improvement backlog B1, signals sweep P1). Latent: no live raise was
observed, but a trigger is known (signals sweep P2, below). Severity S3.

## Symptom

`signals/registry.py::SignalRegistry.run_pre_compute`, `compute_all` and `compute_all_vectorized`
called each module with no try/except. One module raising:

- in `pre_compute` aborted every later module's `pre_compute`, and, because
  `pipeline/production_steps.py::StrategyEvalStep` calls `global_registry.run_pre_compute(...)` without
  a wrapper, the whole StrategyEval step (no scores at all that cycle);
- in `compute` aborted `compute_all` for that ticker, so the aggregator scored nothing for it;
- in `compute_vectorized` failed the whole vectorized batch, and the caller fell back to the slower
  per-ticker path for every module.

Known trigger: `signals/multifactor.py` `pre_compute` raises `ValueError` on a duplicate `Symbol`
(sweep P2; no path that produces a duplicate was found, and P2 is not fixed here).

## Fix

Each module call is wrapped. On a raise the registry logs the module name and the exception at WARNING
and continues with the next module:

- `pre_compute`: the shared `SignalContext` is rolled back to its state before that module ran (a
  shallow snapshot of its fields, each dict copied), so a half-written field stays empty, never
  partial or 0.0 (CONSTRAINT #4). The name goes into the new `last_pre_compute_failed` and into
  `last_pre_compute_skipped`, so the per-module score panel and the module sleeves
  (`production_steps._module_score_rows`) do not record placeholder scores for it. `compute_all` and
  `compute_all_vectorized` leave the module out until the next `run_pre_compute()` resets the set.
- `compute` / `compute_vectorized`: the module is absent from the returned dict, the same as the
  existing missing-feature skip.

The aggregator was not changed. `SignalAggregator` is a weighted sum around a neutral 50 and already
treats an absent module as contributing nothing. It does not renormalise the remaining weights (it
never has, by design: see its module docstring on non-finite scores), so a module that fails scores
the same as a module that is missing its features. With no module raising, nothing changes.

Note: `last_pre_compute_failed` is registry state, like `last_pre_compute_skipped`. It describes the
most recent `run_pre_compute()` on that registry, which every in-cycle caller runs right before it
scores.

## Test

`tests/test_signal_registry.py`, the per-module isolation block: a fake module that raises in
`pre_compute` (after writing part of a context field), in `compute` and in `compute_vectorized`. The
other modules still produce output, the failing module is absent (not 0.0), its half-written field is
empty, the failed set resets on a clean run, and the survivors' aggregate scores (per-row and
vectorized, with the failing module registered before or after the healthy ones) are bit-identical
to a registry that never had the failing module. 10 tests; all 10 failed before the fix.
