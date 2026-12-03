# Audit fixes G (scripts): walkthrough

See `docs/known_issues/audit_group_g_scripts_2026_11.md` for root causes. What changed:

- `scripts/repair_forecast_errors_horizon.py` moved to `legacy/scripts/` (superseded by `rescore_forecast_ledger.py` and `score_pending_forecasts.py`). Test: `tests/test_audit_group_g_repair_script_retired.py`.
- `scripts/migrate_to_local_data_root.py`: `MigrationItem.leader`; `compute_action` and `apply_items` skip a sidecar whose main DB is not moving (`skip_main_not_moved`). Tests: `TestDbAndSidecarsAreOneUnit`.
- `scripts/backfill_naive_forecasts.py`: `due_date_closes()` and a scale step in `plan_backfill`; new summary key `skipped.no_due_bar_scale`. Tests: two in `TestBackfillPlan`; the shared fixture gained a due-date bar.

Fail-on-old proof: each script was restored from `origin/main` with `git checkout origin/main -- <file>` and the tests run (migrate: 3 failed; backfill: 2 failed; retirement test: 2 failed with the script moved back), then the fixed file was restored. No script was run against real data.
