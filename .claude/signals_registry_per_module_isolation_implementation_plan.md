# Signals registry per-module isolation — implementation plan

Branch: `signals-registry-per-module-isolation`. Backlog item B1
(`.claude/improvement_backlog_2026_11.md`), signals sweep P1
(`.claude/bug_sweep_signals_2026_11_findings.md`). Plan approved by the operator's coordinating
session as part of the 2026-11 improvement wave (no plan-mode review in this worker).

## Problem
`signals/registry.py::SignalRegistry.run_pre_compute`, `compute_all` and `compute_all_vectorized`
call each module with no try/except. One module raising aborts every later module, and in
`StrategyEvalStep` (`pipeline/production_steps.py`, the unwrapped `global_registry.run_pre_compute`
call) it aborts the whole step. A known trigger exists: sweep P2, `signals/multifactor.py`
raises `ValueError` on a duplicate `Symbol` (not fixed here).

## Change (signals/registry.py only)
1. `run_pre_compute`: wrap each module's `pre_compute` in try/except. On failure:
   - log the module name and exception at WARNING;
   - roll the shared `SignalContext` back to its state before that module ran (a shallow snapshot
     of each dataclass field, copying dict fields), so a half-written context field stays absent
     (empty), never a partial or 0.0 value (CONSTRAINT #4);
   - record the name in a new `last_pre_compute_failed` frozenset and also in
     `last_pre_compute_skipped`, whose consumer (`_module_score_rows`, the per-module score panel
     and module sleeves) must not record placeholder outputs for a module that did not pre-compute;
   - continue with the next module.
2. `compute_all` / `compute_all_vectorized`: wrap each module's `compute` / `compute_vectorized`;
   on failure log at WARNING and leave the module absent from the returned dict. A module listed
   in `last_pre_compute_failed` is left absent too (its context fields are empty this cycle).
3. No change to the aggregator. It is a weighted sum around a 50 base and already treats an absent
   module as "contributes nothing" (it does not renormalise; it never has). Reported in the PR.

## Tests (tests/test_signal_registry.py)
- fake module raising in `pre_compute`: later modules still pre-compute; its context field stays
  empty even if it wrote part of it before raising; it is in `last_pre_compute_failed` and
  `last_pre_compute_skipped`; it is absent from `compute_all` / `compute_all_vectorized`.
- fake module raising in `compute` and in `compute_vectorized`: absent, others present.
- surviving modules' aggregate scores (row and vectorized) are bit-identical to a registry
  without the failing module.
- the failed set resets on the next clean `run_pre_compute`.
Each regression test is run against the old code (fails) and the new code (passes).

## Docs
- `docs/known_issues/signal_registry_module_exception_aborts_cycle_2026_11.md` + README row.
- `docs/architecture/validation-and-signals.md` registry paragraph, if it describes the loop.
- Walkthrough `.claude/signals_registry_per_module_isolation_walkthrough.md`.

## Verification
Targeted: `tests/test_signal_registry.py`, `tests/test_signal_aggregator*.py`,
`tests/test_aggregator_nan_guard.py` (`-n 3`), then `scripts/local_ci.py --profile quick`.

## Real-money effect
None. No setting, default or execution path changes. With no module raising, scores are unchanged.
