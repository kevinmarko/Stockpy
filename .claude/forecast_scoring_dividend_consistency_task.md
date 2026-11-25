# Forecast scoring dividend consistency: task

- [x] Same-series realized move in `ForecastTracker.plan_actuals`
- [x] `plan_rescore` / `apply_rescore` + `scripts/rescore_forecast_ledger.py` (dry run by default)
- [x] `FORECAST_PROPHET_WEIGHT` default 0.0
- [x] Known-issue doc, index row, architecture doc sentence
- [x] Tests (`tests/test_forecast_scoring_dividend_consistency.py`)
- [x] Full suite run before and after (results in the PR)
- [ ] Operator: run `scripts/rescore_forecast_ledger.py` (dry run), then `--write` if the report looks right
- [ ] Operator: then run `scripts/score_pending_forecasts.py --write` for the pending backlog
