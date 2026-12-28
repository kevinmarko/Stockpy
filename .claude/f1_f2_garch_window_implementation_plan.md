# F1/F2 GJR window: implementation plan (2026-12-27)

1. Re-check every live caller of the GJR estimator for its bar window.
2. Measure 504 sessions against 504 calendar days on synthetic data only.
3. Operator decision: (a) match live with a dated amendment, or (b) keep and disclose. **Chosen: (a).**
4. `validation/lab_forecast.py`: `GARCH_WINDOW_DAYS` + `window_start`, used by the GJR fits and `monte_carlo_drift`.
   `validation/lab_vol_shadow.py` and `scripts/lab_forecast_replay.py` pass the dates through.
5. Tests: `tests/test_lab_forecast.py` (parity with the store's trim, older closes ignored).
6. Docs: dated notes in `f1_volatility.md`, `f2_bands.md`, `lab_README.md`; `docs/architecture/validation-and-signals.md`,
   `docs/architecture/testing.md`.
