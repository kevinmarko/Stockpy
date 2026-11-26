# Audit script review fixes: walkthrough

Fixes the 10 findings of a `/code-review high` pass over #1158/#1159. Plan:
`.claude/audit_script_review_fixes_implementation_plan.md`.

## What changed

**`scripts/audit_synthetic_data_leftovers.py`**
- `scan_daemon_starts` streams each file and decodes only lines containing `OrchestratorDaemon started`.
  The 50 MB tail cap is gone, so the oldest start lines of a long append-only log are read.
- `_main_checkout_root(repo_root)` resolves the main checkout from a worktree's `.git` file. `main()`
  adds its `output/` (where `scripts/investyo_stack_service.sh` writes `stack_daemon.log`) to the scanned
  dirs.
- `scan_cap_audit` flags three kinds of cycle as likely test rows: a non-timestamp cycle_id, fewer than
  `min_cycle_rows` rows (new `--min-cycle-rows`, default 10), and a burst within `--burst-seconds`. It
  reports `likely_test_cycles_by_reason`. `plausible_real_rows` no longer includes non-timestamp ids.
- The database path comes from the new `db_config.sqlite_file_path`; the local `_sqlite_path` is removed.

**`db_config.py`**: `sqlite_file_path(db_url)` returns the SQLite file path, or None for another backend
or `:memory:`. `scripts/cleanup_symbol_rating_test_rows.py::_sqlite_path_from_url` now calls it (same
SystemExit on non-SQLite).

**`conftest.py`**
- The `LOCAL_DATA_ROOT` comment states what the redirect does not reach. Each process removes its own
  temp root at exit.
- `_session_baseline_store_isolation` keeps the cap-audit and RLHF DB URL redirects (an explicit
  `DATABASE_URL` bypasses the temp root) and adds `INVESTYO_RUNTIME_FLAGS_PATH`. The PIT, sync-report
  and rate-limit redirects and their seven imports are removed: those paths derive from
  `settings.LOCAL_DATA_ROOT`.

**Tests**: `tests/test_audit_synthetic_data_leftovers.py` covers the new cap-audit rules, a start line at
the head of a long log, the worktree lookup and `sqlite_file_path`. `TestMain` keeps `main()` off the
real checkout logs. The isolation test compares against the coded default root and checks the
runtime-flags store. The `tests/test_sentiment_sources.py` hunk from #1159 is reverted, since nothing
sets that override now.

## Verification
- Targeted: 389 passed across the audit, cleanup, db_config, sentiment, runtime-flags, cap-audit,
  store-isolation, output-dir isolation, census and liveness tests.
- `tests/test_orchestrator_e2e.py` under `-n 2`: 16 passed. No temp roots left behind; the real
  `sizing_cap_events` row count was unchanged.
- `make ci`: 12706 passed, 17 skipped.
- Read-only run against real data from a worktree: 178 log files, 102 daemon starts (all `DataEngine`),
  done in ~4 s. 6,506 likely leaked cap-audit rows, almost all one-row AAPL cycles that the old
  burst-only check missed.
- `make local-ci`: table in the PR.
