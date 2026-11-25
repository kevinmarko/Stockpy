# Walkthrough: Monte Carlo band coverage on high-dividend names

## What changed and why
See `docs/known_issues/forecast_mc_band_undercoverage_2026_11.md` for the measurements. In short:
the published 90% band held 79% / 68% of 10- / 30-day outcomes, worst on high-yield names.

1. **Price drift, not total-return drift.** History bars are dividend-adjusted, so the measured
   drift includes the dividend; the outcome is the price. `generate_forecast` now subtracts
   `ln(1 + Div Yield) / 252` per day from the Monte Carlo drift. This moves MC_Target and the band
   down by about the dividend paid over the horizon (e.g. ~2.2% over 30 days at 20% yield) and so
   also moves the MC input to the blend.
2. **Calibrated width.** Each symbol's band is widened by
   `q90(|past standardized errors|) / 1.645` (floor 1, cap 3), from its own matured ledger rows.
   The point forecast does not change; only `Forecast_{h}_Lower/_Upper`, `MC_Lower/_Upper` and the
   ledger bounds do. The factor is stored per row (`band_scale`) so later factors are measured
   against the raw band.

## Verification done here
- `tests/test_forecast_mc_band_calibration.py`: 39 passed in the drafting sandbox, run with stub
  modules for `settings`, `statsmodels` and `db_config` (pydantic-settings, statsmodels and
  sqlalchemy are not installed there). Simulated 30-day coverage: non-payer 91.6%; 15%-yield payer
  86.9% (11.8% below / 1.3% above) without the dividend fix, 91.3% (4.9% / 3.8%) with it;
  calibration out of sample takes a 1.7x-too-thin band from ~67% to ~90%.
- Not run: the rest of the suite and `make local-ci`. Run `make local-ci` before merging.

## Rollback
Set `forecasting_engine.MC_DIVIDEND_DRIFT_ENABLED` / `MC_BAND_CALIBRATION_ENABLED` to False, or
revert the PR. The `band_scale` column is additive and harmless if unused.
