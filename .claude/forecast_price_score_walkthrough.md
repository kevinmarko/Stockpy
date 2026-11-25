# Walkthrough: forecast ledger price score

## What changed
Every newly scored `forecast_errors` row gets two outcomes:
- `actual_price` (total return, unchanged from #1376), read by skill stats, blend weights,
  the naive gate and `squared_error`;
- `actual_price_raw` (new), the plain due-date share price: the naive row recorded on the
  due date, else the stored due-date close.

The Monte Carlo band (#1366) forecasts the price, so `mc_band_calibration`,
`coverage_report`, `interval_score_stats` and the observability coverage aggregate now read
`COALESCE(actual_price_raw, actual_price)` (`band_actual_sql`). Older rows without the
column value fall back to `actual_price`, which the old rule recorded as the plain close.

## How it was verified
- `tests/test_forecast_price_score.py` (14 tests): migration, helpers, both outcomes
  written (scorable, unscorable, legacy fallback), calibration and coverage read the price
  score (a band right for the price needs no widening even with total-return outcomes 6%
  higher), re-score planning/apply/idempotency, the script's dry run and write.
- Full `scripts/local_ci.py` run: see the PR description.

## Known limits
- A symbol with no naive row on its due date (one that left the universe) uses the stored
  close, which is low by any dividend that went ex after the due date when scored late.
- Monte Carlo's point skill is still measured on total return (agreed basis), so it reads
  low by about the dividend yield over the horizon.
