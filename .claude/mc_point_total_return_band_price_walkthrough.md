# Walkthrough: Monte Carlo point on total return, band on price

`forecasting_engine.run_monte_carlo` gained `band_log_shift` (default 0.0).
After the calibration factor widens p5/p95 around the median, both bounds are
multiplied by `exp(band_log_shift)`; the mean and the median do not move.
Invalid values (NaN, inf, non-numeric) are ignored.

`generate_forecast` used to pass `mu_mc = mu - d` (d = `ln(1+y)/252`). It now
passes `mu` and `band_log_shift = -d*h`, so:

| Output | #1366 | Now | Scored on |
|---|---|---|---|
| MC mean / `MC_Target`, MC share of the blend | price | total return | `actual_price` (#1376) |
| `monte_carlo_median` ledger row | price | total return | `actual_price` |
| MC band (`Forecast_{h}_Lower/_Upper`, `MC_Lower/Upper`, ledger bounds) | price | price (same values) | `actual_price_raw` (#1412) |

`MC_DIVIDEND_DRIFT_ENABLED = False` still gives the pre-#1366 forecast.
`test_equals_simulating_the_price_drift` shows the band equals the old
lowered-drift band with the same seed, with and without `band_scale`.
