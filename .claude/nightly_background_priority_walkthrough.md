# Nightly red from background priority: walkthrough

- `scripts/local_ci.py`: the nightly step adds `-o faulthandler_timeout=570`.
- `tests/test_local_ci.py`: the dump must be set to fire before `--timeout`.
- `docs/RUNBOOK.md` §5.1b: the second-Mac install deletes `ProcessType` and `LowPriorityIO`.
- `docs/known_issues/nightly_background_priority_2026_12.md`.

Checked in a cloud container with a sleeping test under
`-n 1 --timeout=4 --timeout-method=thread`: without the option the log says only
`worker 'gw0' crashed`; with `faulthandler_timeout=2` it also names the function the test was in.
Both failing tests pass on Linux, and on the Studio at normal priority.
