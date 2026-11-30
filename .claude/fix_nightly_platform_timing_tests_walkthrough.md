# Fix nightly platform/timing tests: walkthrough

Detail and numbers: `docs/known_issues/nightly_platform_and_timing_tests_2026_11.md`.

## What changed (test-only)
- `tests/test_signals_sweep_operator_decisions.py`
  - `test_names_with_a_market_cap_are_bit_identical_to_before` now compares the live run to
    `tests/fixtures/multifactor_capped_pre_change_golden.json` with `rtol=atol=1e-12`. The
    explanation text, the name set and `len == 33` stay exact.
  - New `test_pre_change_golden_is_the_pinned_pre_change_output` re-hashes the golden file to
    the #1506 digest `fdb80b7c…`. This needs no numpy math, so it holds on every platform.
- `tests/test_daemon_runtime.py`
  - New `_TestThreadClock`: a fake `time` for `desktop.daemon_runtime`, owned by the test
    thread only.
  - The shutdown poll-loop test asserts the sleep slices requested (`max <= 0.01`, total
    0.01). The run is held on an `Event`.
  - The wait-out-interval test asserts waits `[0.5, 0.375, 0.25, 0.125]` from one deadline,
    3 hook calls, and 0.5 s total.
- `.gitignore`: un-ignores the new golden JSON (`*.json` is ignored repo-wide).

## Root causes
1. An exact hash of `float.hex()` over numpy results: the last bits differ between CPU code
   paths (Mac arm64 vs Linux x86_64). Reproduced on Linux by disabling AVX2/FMA3: 13 of 198
   values move by ≤5.6e-17.
2. and 3. Wall-clock assertions while timed sleeps woke ~0.2 s late in the launchd
   Background-QoS nightly. A 0.01 s sleep returning at 0.2 s gives `elapsed` ≈ 0.20; 0.05 s
   waits returning at 0.2 s and 0.4 s inside a 0.3 s interval give exactly one hook call.
   `shutdown()` has no 0.2 s path and asks for one 0.01 s slice, so this is not a production
   overshoot. The QoS cause is unverified on the Mac; the doc has the `taskpolicy -b` check.

## Evidence
- Linux: the old digest still matches the live run (so the golden file is the pre-change
  data).
- Under `NPY_DISABLE_CPU_FEATURES` without AVX2/FMA3, the old digest fails and the new test
  passes.
- 100 trials with ±4-ulp input noise: the old digest matched 0/100, the new test passed
  100/100. A 1e-9 shift of one value is caught.
- Late-timer plugin plus 16 burners: old tests 0/10 passed, new tests 10/10. With 16 burners
  only, the new tests passed 20/20.
- Mutations: a flat 0.1 s slice fails the new shutdown test; a deadline restarted after the
  hook fails the new wait-out test.
- `pytest -n 2` on test_signals_sweep_operator_decisions, test_daemon_runtime,
  test_process_global_cache_isolation and test_offline_network_guard_pinned: all passed.
