# lab_grades_coverage walkthrough
Run after 20:00 ET (bulk hours) or with `--force`:
`NO_VENV_REEXEC=1 .venv/bin/python -m scripts.lab_grades_coverage --dry-run`, then `--limit 25`, then the full run.
Snapshots: `LOCAL_DATA_ROOT/lab_caches/grades/`. Back-fill test a week or more later:
`... --diff <old snapshot> [--new-snapshot <newer>] --json`. Exit 75 = job not admitted (nothing fetched).
Failed/unfetched names are unavailable, never zero events. One snapshot cannot prove point-in-time.

Review fixes (2026-12-21): only run-ending skip causes stop the loop (`dead_param_value` skips that one name, cause recorded);
a same-day snapshot is reused only when no name is fetch_failed/not_fetched, otherwise just those names are fetched in a new
admitted job and merged into the snapshot; `--limit` must be >= 1; a snapshot write OSError exits 1; `row_key` normalizes dates.
