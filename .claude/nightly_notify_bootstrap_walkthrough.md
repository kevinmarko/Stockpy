# Nightly notify bootstrap: walkthrough (batch review 31)

**The defect.** #1733 added `scripts/nightly_ci_notify.py` without a `bootstrap()` call.
`tests/test_scripts_bootstrap.py` failed on main, so the offline suite, and the 2026-12-20 20:30 nightly, would go
red.

**Fixes:**
- `bootstrap()` is now called under `__main__`, so importing the module in a test never re-execs.
- The step list also names ERROR and TIMEOUT steps. These are local_ci's other BAD_STATUSES; before, a timed-out
  suite read as "no failing test".
- The shell logs "nightly notify: skipped (...)" when the python or the script is missing, so no push never
  silently means green.

**Tests:** the bootstrap test is green again, and there is a new step-status test. 131 passed.
