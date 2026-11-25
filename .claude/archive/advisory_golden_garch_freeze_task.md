# Task: make the advisory golden test platform-independent

- [x] Measure: hash order explains the varying key; JNJ fit unidentified (alpha = gamma = 0); 7.5% gap between Linux and the Mac.
- [x] Reproduce on one machine with `NPY_DISABLE_CPU_FEATURES`.
- [x] Freeze the GARCH parameters (`_frozen_arch_model`, `model.fix`).
- [x] Remove the tolerance; byte-exact comparison with a first-difference message.
- [x] Regenerate the goldens; review the diff (no action, conviction, size or intent changed).
- [x] Fix the `MacroEngine` copy leak (import before patching) and use a per-test macro cache.
- [x] Matrix: hash seeds, SIMD off, 1 BLAS thread, xdist — all 110 pass.
- [x] Regression proof for the leak (fails without the fix, passes with it).
- [x] Docs: known-issue write-up, index row, `testing.md`, test docstring.
- [ ] `make local-ci ARGS="--profile pr"`, PR, merge, sync.
