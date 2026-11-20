# Forecast-ledger honesty (2026-11): task tracker

- [x] `MIN_SCORABLE_ORIGIN_PRICE` + `origin_price` / `unscorable_reason` columns (additive migration)
- [x] `record_forecasts` writes origin and marks sub-$1 rows when recording them
- [x] `update_actuals` -> `plan_actuals` + write; `bars=`; sub-$1 pending rows marked, never scored
- [x] `plan_unscorable_scored` / `mark_unscorable` for rows scored before the rule
- [x] `scorable_rows_sql` in every tracker aggregate and in `pilots/observability.py`
- [x] `matched_skill_vs_naive` (shares `_restrict_to_common_days` with `gate_side_by_side`)
- [x] `monte_carlo_median` ledger row (measurement only)
- [x] `HistoricalStore.read_stored_bars`
- [x] `scripts/score_pending_forecasts.py` (dry run by default, `--write`, synthetic gate)
- [x] `pilots/forecast_skill.py` `matched_skill`; `scripts/forecast_skill_report.py` MATCHED table + `--models`
- [x] Tests (targeted, `-p no:xdist`)
- [x] Live dry run, read-only (counts recorded in the known-issue doc)
- [x] Docs: known issue + index, signal-engines, testing index, rebuild-plan status, generated settings docs
- [ ] Coordinator: full gate (`make local-ci`), merge, daemon restart
- [ ] Operator: approve and run `scripts/score_pending_forecasts.py --write` (after a DB backup)
