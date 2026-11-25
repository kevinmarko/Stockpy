# Forecast scores: both conventions — task tracker

- [x] Read #1366, #1376, #1412 and the 2026-11-25 review findings; map stored columns
- [x] `squared_error_raw` column, migration and backfill; written by the scorer and the raw re-score; NULLed on unscorable
- [x] Convention-aware `skill_vs_naive`, `coverage_report` and `get_error_by_model` (strict, no cross-fill)
- [x] `forecast_summary` + `forecast_skill_view` expose both (additive fields only)
- [x] Webapp types, mock (degraded fixture) and Forecasts ledger card side by side; help note
- [x] Tests: `tests/test_forecast_scores_both_conventions.py` (17), ForecastViewer vitest (+3)
- [x] Docs + regenerated settings census/liveness
- [x] Browser check (mock) + live uvicorn field check
- [x] `local_ci.py --profile quick`
- [x] Draft PR with the calibration report + operator item
