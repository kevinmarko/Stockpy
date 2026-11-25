# Forecast ledger price score: implementation plan

## Goal
Keep two outcomes per scored forecast row: total return (`actual_price`, from #1376) for
point-forecast skill, blend weights and the naive gate; and the plain due-date share price
(`actual_price_raw`, new) for the Monte Carlo band, which forecasts the price since #1366.

## Why
#1366's band calibration and coverage read `actual_price`. #1376 made that total return.
Together they would count every dividend as a band miss and widen dividend payers' bands.

## Changes
1. `forecasting/forecast_tracker.py`
   - Additive column `actual_price_raw REAL` (DDL + PRAGMA-guarded migration).
   - `_raw_due_price(due, by_day, plain_close)`: due day's naive price, else stored close.
   - `band_actual_sql(cols, alias)`: `COALESCE(actual_price_raw, actual_price)`.
   - `plan_actuals` returns `raw`; `update_actuals_detail` writes it.
   - `plan_rescore` returns `rescore_raw`; new `apply_raw_rescore` writes only that column.
   - `mc_band_calibration`, `coverage_report`, `interval_score_stats` read `band_actual_sql`.
2. `pilots/observability.py`: the bulk coverage aggregate reads `band_actual_sql`.
3. `scripts/rescore_forecast_ledger.py`: reports and (with `--write`) fills the price score.
4. Tests: `tests/test_forecast_price_score.py`; schema column lists in `tests/test_forecast_tracker.py`.
5. Docs: known-issues entries (#1376's and #1366's), README index, signal-engines.

## Not changed
Point-forecast skill stays on total return (agreed basis). No backfill on open; the
re-score script's `--write` is the operator's call.
