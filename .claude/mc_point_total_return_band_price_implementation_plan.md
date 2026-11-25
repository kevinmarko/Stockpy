# Plan: Monte Carlo point on total return, band on price (2026-11-25)

Follow-up to #1366 (Monte Carlo dividend drift + band calibration), #1376
(point scoring on total return) and #1412 (price score `actual_price_raw` for
the band).

Problem: after #1366 the Monte Carlo mean and median were PRICE forecasts
(drift minus the dividend yield), but since #1376 every point forecast,
including Monte Carlo's, is scored on total return, and the blend mixes Monte
Carlo with models that extrapolate the dividend-adjusted (total-return)
series. On a 15% yielder the Monte Carlo point read ~1.7% low at 30 days and
pulled the blend down by its weight.

Plan:
1. `run_monte_carlo(band_log_shift=0.0)`: multiply p5/p95 by
   `exp(band_log_shift)` after `band_scale`; mean and median untouched.
2. `generate_forecast`: pass the total-return `mu` to Monte Carlo again and
   `band_log_shift = -dividend_daily_log_drift(Div Yield) * h` at both call
   sites. Under GBM this is the price band of the same paths, draw for draw,
   so the band (scored on price since #1412) is unchanged from #1366.
3. Tests: spy on the drift and shift, the draw-for-draw equivalence, published
   keys end to end, point unbiased on total return in the coverage simulation.
4. Docs: known-issues entries and README row. Regenerate
   `docs/settings_liveness.json` (it was already stale on main).

Out of scope: `forecast_tracker.py` (owned by #1412's work), the other
models' bases, ETF yields, a pooled calibration fallback.
