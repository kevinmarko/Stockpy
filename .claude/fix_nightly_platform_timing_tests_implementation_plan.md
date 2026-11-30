# Fix nightly platform/timing tests: implementation plan

**Branch:** `fix-nightly-platform-timing-tests` · **Tier:** test-only (targeted tests) · **Defaults changed:** none

## Goal
The Mac nightly local CI was red on 2026-11-28 and 2026-11-29 with the same three failures.
Make the three tests robust across platforms and machine load while keeping what each one
pins. Change no production code; if a real production bug turns up, stop and report it.

## Steps
1. **Multifactor digest** (`tests/test_signals_sweep_operator_decisions.py`).
   - On Linux, prove the live run still hashes to the #1506 digest `fdb80b7c…`.
   - Capture the 33 capped names' factor values, scores and explanations into
     `tests/fixtures/multifactor_capped_pre_change_golden.json` (with a `_meta` key).
   - Compare the live values to the golden file with `np.testing.assert_allclose`. Measure
     ulp-level noise to pick the tolerance. Keep exact equality for the explanation text and
     the name set, and keep `len(capped) == 33`.
   - Add a test that re-hashes the golden file to the original digest.
2. **Shutdown poll loop** (`tests/test_daemon_runtime.py`).
   - Read `shutdown()` for any 0.2 s path. Report it if one exists.
   - Otherwise replace the wall-clock bound with a fake clock that records the requested
     sleep slices. Hold the run on an `Event` instead of a 0.5 s timer.
3. **Scheduled-login wait** (`tests/test_daemon_runtime.py`). Drive `_wait_out_interval` with
   the fake clock and a fake `_wake_event.wait`. Assert the waits are sized from the single
   deadline and count the hook calls.
4. **Evidence.**
   - Reproduce under CPU burners, and under a plugin that makes timed waits return late.
   - Run before/after.
   - Mutation-check both rewritten tests against the bugs they pin.
   - Run the four required test files in full.
5. **Docs.**
   - `docs/known_issues/nightly_platform_and_timing_tests_2026_11.md` plus a row in
     `docs/known_issues/README.md`.
   - `tests/fixtures/README.md` entry for the new machine-captured golden.
   - CLAUDE.md/AGENTS.md: no rule or command changes, so no edit.
