# Implementation plan: Monte Carlo band coverage on high-dividend names

Branch `fix-mc-band-coverage-dividends`. Tier: "Everything else" (forecasting engine), so this
plan ships with the draft PR for operator review before merge. Evidence and numbers:
`docs/known_issues/forecast_mc_band_undercoverage_2026_11.md`.

## Problem
The Monte Carlo 90% band held 79% (10 d) / 68% (30 d) of outcomes on the live ledger, 72% / 62%
on names yielding 6%+. Two causes: (1) drift measured on dividend-adjusted (total-return) bars but
scored on the price; (2) the Gaussian band is too thin for high-yield names.

## Changes
1. `forecasting_engine.py`
   - `ForecastingEngine.dividend_daily_log_drift(y)` -> `ln(1+y)/252`, `0.0` for 0, `None` for
     unknown/implausible (CONSTRAINT #4: never invent a yield).
   - `generate_forecast`: `mu_mc = mu - dividend drift` from `row['Div Yield']` (both MC call sites).
     Flag `MC_DIVIDEND_DRIFT_ENABLED = True`.
   - `run_monte_carlo(..., band_scale=1.0)`: widen p5/p95 around the simulated median in log space;
     mean/median unchanged. Invalid scale ignored.
   - One `tracker.mc_band_calibration(...)` read per symbol (all horizons), passed per horizon; the
     kwarg is only passed when != 1.0 so stubs without it keep working. Recorded to the ledger via
     `record_forecasts(model_band_scales=)`. Flag `MC_BAND_CALIBRATION_ENABLED = True`.
2. `forecasting/forecast_tracker.py`
   - `band_scale REAL` column (DDL + additive idempotent migration).
   - `record_forecasts(model_band_scales=)` writes it (only alongside stored bounds).
   - Pure `compute_band_scale(rows)`: q90(|z_raw|)/1.645 clipped to [1, 3], where
     `z_raw = band_scale_row * z_published` (measured against the RAW band, no oscillation).
   - `mc_band_calibration(symbol, horizons, as_of)`: matured, scorable, F1 `monte_carlo` rows in
     180 days, due strictly before as_of's ET day (no lookahead), >= 40 rows and >= 3
     non-overlapping outcomes; else 1.0. Never raises.
3. `engine/advisory.py`: put `Div Yield` on the advisory forecast row (daemon/advisory parity).
4. Tests: `tests/test_forecast_mc_band_calibration.py` (helper, MC scaling, pure scale, tracker read
   incl. lookahead perturbation and pre-F1 exclusion, simulated coverage for payer vs non-payer and
   out-of-sample calibration). `tests/test_forecast_tracker.py` exact column sets gain `band_scale`.

## Documentation
- New `docs/known_issues/forecast_mc_band_undercoverage_2026_11.md` + index row in
  `docs/known_issues/README.md`. No CLAUDE.md/AGENTS.md change (no rule or command changed).

## Not in scope
Other models' total-return bias; pooled calibration fallback; `settings` fields (census regen).
