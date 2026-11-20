# Walkthrough: advisory golden test made platform-independent (2026-11-20)

**Status: fixed (test-only).** No production code changed.

## Symptom
`tests/test_daemon_advisory_shadow_equivalence.py::TestDaemonShadowMatchesGolden`
was red on `main` from #1207 (2026-11-19) onward. That PR had regenerated the
goldens on the operator's Mac. In this Linux environment it failed on JNJ's
GARCH-derived fields, and the failing field changed from run to run (`kelly_raw`,
then `kelly_target_post_regime`). That made it look nondeterministic.

## What was really going on
Two separate things, each found by measuring instead of guessing.

1. **The "varying" field was hash order, not numbers.** The helper looped over
   a `frozenset` of key names, and Python randomizes string hashing per process
   (`PYTHONHASHSEED`). Printing every value with two different seeds gave
   identical numbers. On one machine the fit is deterministic.
2. **The GARCH fit is not identified on the frozen bars.**
   - The frozen inputs are seeded i.i.d. returns, with no volatility clustering.
   - For JNJ, arch's GJR-GARCH(1,1)-t converged ("Optimization terminated
     successfully", `convergence_flag` 0) to alpha = gamma = 0, beta = 0.9955.
     At that point omega and beta trade off along a nearly flat likelihood ridge.
   - Different floating-point paths stop at different points on that ridge:
     JNJ `garch_vol` was 0.1127 here and 0.1048 on the Mac, 7.5% apart. The
     test's 1% "cross-platform" tolerance could never cover that.
   - The dependence shows up even on one machine. With numpy's AVX/AVX2/FMA3/
     AVX-512 paths disabled (`NPY_DISABLE_CPU_FEATURES`), the real JNJ fit moved
     0.4% (0.112714 → 0.112251), and INTC moved to 0.257489, the Mac golden's
     own value (0.257488).

## Fix
`tests/advisory_frozen_inputs.py::_frozen_arch_model` evaluates GJR-GARCH at
fixed parameters (`model.fix`) instead of fitting it:

| Parameter | Value |
|---|---|
| alpha | 0.05 |
| gamma | 0.10 |
| beta | 0.85 |
| nu | 8 |
| omega | set so the long-run variance equals the sample variance |

- The real estimator still runs: sanitizing, scaling, the variance recursion,
  the multi-horizon forecast, the term-structure sum and the bounds. Only the
  platform-dependent optimizer is skipped. The fit itself stays covered by
  `tests/test_volatility_garch.py`.
- With the inputs truly frozen, the 1% tolerance was removed. Recommendations
  and both queue files are compared **byte for byte** again, with the first
  differing JSON path in the failure message.
- Goldens were regenerated:
  - `garch_vol`, the Kelly weights and the GARCH-scaled `timeseries_momentum`
    contribution moved;
  - three scores moved one point (JNJ 52→53, KO 29→28, MSFT 57→58);
  - no action, conviction, size or queue intent changed.

## A second, older bug found on the way
Running these files serially (`shadow_equivalence` or `agentic_queue_primary`,
then `test_synthetic_data_gate_inner_writers.py`) failed on clean `main` with
`'_FakeMacroEngine' object has no attribute '_hmm_detector'`.

- **Cause:** the frozen inputs patch `macro_engine.MacroEngine`. When
  `main_orchestrator` was first imported inside that patched window, its
  top-level `from macro_engine import MacroEngine` bound the fake.
- **Why it stuck:** monkeypatch restores `macro_engine.MacroEngine`, not a copy
  bound in another module, so the fake stayed for the rest of the process.
- **Fix:** `_install_frozen_inputs` imports `main_orchestrator` and
  `desktop.daemon_runtime` (the modules that copy the name) before patching. The
  macro-engine cache is also a per-test dict.
- The full suite never hit this, because xdist `--dist loadgroup` happened to
  put these files on different workers.

## Production note (no change)
The same identification problem can hit real symbols whose returns show little
volatility clustering. Their GARCH vol is still deterministic on one machine,
and production runs on one machine, but it can differ between machines by more
than the optimizer tolerance. Nothing compares GARCH numbers across machines in
production, so this is disclosed, not changed.
