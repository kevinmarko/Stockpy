# Closed-form Gaussian Monte Carlo: walkthrough

Plan: `.claude/forecast_mc_closed_form_implementation_plan.md`.

## What changed
`ForecastingEngine.run_monte_carlo` no longer simulates 4000 seeded paths. The sum of T i.i.d.
N(mu, sigma^2) daily log returns is exactly N(mu*T, sigma^2*T), so:

- median = S0*exp(mu*T)
- mean = S0*exp(mu*T + sigma^2*T/2)
- p5/p95 = S0*exp(mu*T -/+ z*sigma*sqrt(T)), z = 1.6448536 (`_MC_Z95`)

Signature, return shapes, early returns, `band_scale` and `band_log_shift` are unchanged.
`simulations`/`seed` are ignored (kept for call sites). The Student-t shadow stays simulated;
`FORECAST_MC_RANDOM_SEED` now seeds only that.

## Measured
| | closed form | 200k-path simulation |
|---|---|---|
| mu=0, sigma=2%, h=1: mean/p5/p95/median | 100.020 / 96.764 / 103.344 / 100.000 | 100.015 / 96.770 / 103.334 / 99.996 |
| mu=0.0005, sigma=2%, h=10 | 100.702 / 90.572 / 111.520 / 100.501 | 100.686 / 90.590 / 111.485 / 100.488 |
| mu=0, sigma=3%, h=90 | 104.133 / 62.617 / 159.701 / 100.000 | 104.049 / 62.673 / 159.475 / 99.940 |

Speed: about 0.8 µs per call instead of about 3.6 ms (about 18 ms per symbol per cycle before).

## Behaviour found by the tests
With the drift shrunk to exactly 0 (`shrink_drift`, |t| <= 1), the median is exactly today's price, a
log move of 0, so no clamp can drop it. In the extreme `FORECAST_CLAMP_SIGMA_K=1e-12` test a cycle now
publishes a measured flat forecast (`Is_Fallback` False) instead of the fallback; forecast_alignment
scores both 0. `test_forecast_rebuild_f2.py` keeps its "all models dropped" test with a measured
drift and pins the new zero-drift behaviour in a companion test.

Note for later: at zero drift the Monte Carlo point is the same number as the naive (random-walk)
forecast, so the naive gate can admit `monte_carlo_median` only where the drift is measured. That was
already true up to sampling noise; the closed form makes it exact.

## Checks
- Wide selection (108 forecasting/signal/advisory files plus docs/settings guards): 2968 passed,
  1 failed (the f2 test above, fixed), 2 skipped; then `test_forecast_rebuild_f2.py` 46 passed.
- `tests/test_forecast_mc_closed_form.py`: 37 passed.
- Quick local CI profile on 44cbaa29: all steps passed.
