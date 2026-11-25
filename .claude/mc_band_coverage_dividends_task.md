# Task: Monte Carlo band coverage on high-dividend names

- [x] Measure live ledger coverage by symbol and yield bucket (read-only DB)
- [x] Long rolling-origin backtest 2016-2026 (FMP adjusted + split-only closes)
- [x] Root-cause: total-return drift vs price scoring; band too thin for high yield
- [x] Dividend drift correction in `generate_forecast`
- [x] Band calibration (`compute_band_scale`, `mc_band_calibration`, `band_scale` column)
- [x] Tests (`tests/test_forecast_mc_band_calibration.py`), column-set tests updated
- [x] Docs (known issue + index)
- [ ] `make local-ci` on the operator's machine (could not run in the drafting sandbox)
- [ ] Operator review and merge
