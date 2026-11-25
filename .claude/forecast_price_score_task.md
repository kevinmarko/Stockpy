# Task: forecast ledger price score

- [x] Add `actual_price_raw` column and migration
- [x] Score both outcomes in `plan_actuals` / `update_actuals`
- [x] Point Monte Carlo band calibration and coverage readers at the price score
- [x] Fill the price score from `plan_rescore` / `apply_raw_rescore` and the re-score script
- [x] Tests and docs
- [ ] Operator: run `scripts/rescore_forecast_ledger.py` dry run, then `--write` if it looks right
