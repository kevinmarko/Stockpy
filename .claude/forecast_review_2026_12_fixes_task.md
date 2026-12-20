# Forecast review fixes (2026-12): task tracker

- [x] Fix 1: publish the GBM median; `monte_carlo_median` blend-eligible, `monte_carlo` measurement-only (Opus)
- [x] Fix 1 side decision: forecast-alignment ±1% neutral band; advisory goldens regenerated (MSFT only)
- [x] Fix 2: per-horizon band-calibration lookback (Sonnet)
- [x] Fix 3: drop the "annualized" rescale; out-of-range daily mu/sigma -> NaN (Sonnet)
- [x] Fix 4: `clean_log_returns`; last finite positive close (Sonnet)
- [x] Fix 5: read paths pass `persist_forecast=False` (Sonnet)
- [x] Follow-up (a): gate equal-weight shrink, setting default 0.5 (Sonnet)
- [x] Follow-up (b): Student-t Monte Carlo shadow `monte_carlo_t` (Opus)
- [x] Follow-up (c): adaptive conformal band report `--aci`, per-horizon pool (Opus + coordinator)
- [x] Follow-up (d): DM-type relabel + `scripts/garch_vol_qlike_report.py` (Sonnet)
- [x] Docs: known_issues doc + index, FEATURE_TIER_HISTORY, signal-engines, forecast_alignment, ito/undercoverage notes
- [x] Full forecasting test set + `make local-ci ARGS="--profile quick"`
- [ ] Walkthrough, push, draft PR, merge when green (operator OK, 2026-12-20)
