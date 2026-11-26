# local_ci timeout summary + nightly budget: walkthrough (2026-11-26)

## What happened

The first nightly run on the operator's Mac (2026-11-25 22:30, HEAD 705d2b47)
reached 99% of the full suite and was then killed by its 3 h step timeout
(`last_status` exit=2). It had run on 2 xdist workers (the timer's
`--max-workers 2`, memory-capped).

The log shows several `F` marks but names no test: on a timeout
`_kill_group` sent SIGTERM and then SIGKILL, so pytest never printed its
"short test summary info".

The per-test `--timeout=600` rules out a single hung test, so this is a
throughput problem: about 22k tests on 2 workers don't fit in 3 h.

## Changes

- **`scripts/local_ci.py::_kill_group`:** a timed-out (or memory-aborted, or
  Ctrl-C'd) step's process group now gets SIGINT first, with
  `INTERRUPT_GRACE_SECONDS` (45 s). pytest's KeyboardInterrupt path then prints
  the failures so far. After that come the existing SIGTERM and SIGKILL; a step
  that ignores SIGINT is still killed.
- **Nightly step budget:** raised from 10800 to 14400 s (4 h). The worst case,
  22:30 start + 1 h precheck wait + 4 h, ends at 03:30, before the daemon's
  04:00 ET window.
- **Docs:** RUNBOOK §5.1b and the plist comment now state that a Sunday run can
  overlap the 02:00 weekly-edgar job. Strictly, the old 3 h budget could too,
  after a full precheck wait. The fix for that is the operator's call: move the
  timer to 20:30, which needs a plist reinstall.

## Verification

- `tests/test_local_ci.py::TestTimeoutInterruptsFirst` has 3 tests. All 3 fail
  on `origin/main`'s `local_ci.py` and pass here.
- `tests/test_local_ci.py`, `tests/test_local_ci_memory_guard.py` and
  `tests/test_nightly_local_ci_schedule.py`: 131 passed.
- The slow and network tests were run on the Mac to look for real failures;
  the result is in the PR.
