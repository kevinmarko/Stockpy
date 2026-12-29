# Nightly red from background priority: plan

Problem and measurements: `docs/known_issues/nightly_background_priority_2026_12.md`.

1. `scripts/local_ci.py`: add `-o faulthandler_timeout=570` to the nightly pytest step, pinned in
   `tests/test_local_ci.py`. A per-test timeout kills the worker with no traceback.
2. `docs/RUNBOOK.md` §5.1b, second Mac: delete `ProcessType` and `LowPriorityIO` from the installed
   plist.
3. Template unchanged: on the live Mac the nightly should yield to the daemon
   (`tests/test_launchd_plist_process_types.py`).
4. Docs: the known-issues write-up and its index row.
