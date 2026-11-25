# Plan: make the advisory golden test platform-independent

## Context
`test_daemon_advisory_shadow_equivalence::TestDaemonShadowMatchesGolden` has been
red on `main` since #1207 regenerated the goldens on the operator's Mac. The
operator approved fixing it (2026-11-20), on the condition that nothing is
skipped and no tolerance is loosened.

## Diagnosis (measured)
1. The failing key varies only through `frozenset` iteration order
   (`PYTHONHASHSEED`). Values are identical across seeds on one machine.
2. JNJ's GJR-GARCH(1,1)-t on the frozen i.i.d. bars converges to
   alpha = gamma = 0, beta = 0.9955. That point is unidentified: omega and beta
   lie on a flat ridge. Linux and the Mac differ by 7.5%, beyond the 1%
   tolerance.
3. It reproduces on one machine: `NPY_DISABLE_CPU_FEATURES` moves the real JNJ
   fit 0.4%, and INTC's moves to the Mac's value.

## Change (tests only)
- `tests/advisory_frozen_inputs.py`:
  - `_frozen_arch_model` patches `volatility.garch.arch_model` so `.fit()`
    returns `model.fix(fixed params)` (alpha .05, gamma .10, beta .85, nu 8;
    omega set so the long-run variance equals the sample variance). The real
    estimator code still runs.
  - Remove the 1% GARCH tolerance; compare byte for byte with a first-difference
    message.
  - Import `main_orchestrator` / `desktop.daemon_runtime` before patching
    `MacroEngine`/`DataEngine` (fixes a leak found on the way).
  - Use a per-test macro-engine cache.
- Regenerate the three goldens and review the field diff: decisions must be
  unchanged.
- Update the golden test's docstring history.

## Documentation
- New `docs/known_issues/advisory_golden_garch_platform_dependence_2026_11.md`
  and its index row.
- A `docs/architecture/testing.md` entry for the harness.

## Verification
- The five golden-harness files, run several ways: serial with hash seeds 1 and
  99, SIMD off, 1 BLAS thread, and xdist.
- The leak pair: fails without the fix, passes with it.
- `make local-ci ARGS="--profile pr"`, which should now be fully green.
