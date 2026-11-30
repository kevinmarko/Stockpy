# Audit fixes G (scripts): implementation plan

Branch `audit-fixes-g-scripts`. Findings w004, w005, w012 of the wiring-verify audit. Maintenance scripts only (no runtime or trading path), but each fix gets a regression test that fails on the old code.

1. w004 `repair_forecast_errors_horizon.py`: retire rather than fix. `score_pending_forecasts.py` and `rescore_forecast_ledger.py` already apply `ForecastTracker`'s due-date and origin-scale rules on stored bars, read-only, dry-run by default. Move to `legacy/scripts/`, record in `legacy/README.md`, fix doc references, pin with a test.
2. w005 `migrate_to_local_data_root.py`: sidecars (`-wal`, `-shm`) get a `leader` link to the main DB item; skipped when the main file is skipped, absent, or fails to move.
3. w012 `backfill_naive_forecasts.py`: for matured keys rescale the reconstructed close by `sibling actual / due-date close` (same bars); skip and report keys without a due-date bar.

Documentation: `docs/known_issues/audit_group_g_scripts_2026_11.md` plus README row; `legacy/README.md`; reference fixes in `forecast_ito_double_correction_and_horizon_units.md`. CLAUDE.md is unchanged (no rule, command or top-level fact changed).

Verification: targeted tests, then `scripts/local_ci.py --profile quick`.
