# lab_grades_coverage walkthrough
Run after 20:00 ET (bulk hours) or with `--force`:
`NO_VENV_REEXEC=1 .venv/bin/python -m scripts.lab_grades_coverage --dry-run`, then `--limit 25`, then the full run.
Snapshots: `LOCAL_DATA_ROOT/lab_caches/grades/`. Back-fill test a week or more later:
`... --diff <old snapshot> [--new-snapshot <newer>] --json`. Exit 75 = job not admitted (nothing fetched).
Failed/unfetched names are unavailable, never zero events. One snapshot cannot prove point-in-time.
