# Forecast system review fixes (2026-11-19): implementation plan

Source: `/code-review xhigh` of the forecast system (13 findings). Bug fixes only (feature-freeze allowed).
Split across 4 isolated-worktree agents by file area, merged on `fix-forecast-review-findings`.

| Area | Findings | Files |
|---|---|---|
| CNN-LSTM | 1 history floor 310 → 209, INFO skip log; 6 scaler/targets through the origin; 7 walk-forward inference scaling | `forecasting_engine.py` (CNN-LSTM block), `tests/test_forecasting_lookahead.py` |
| Engine output | 2 NaN seeds + re-raise; 3 Prophet failure → NaN; 4 stale cached Prophet refit; 8 MC_*/ARIMA from guarded horizon results; 10 no process-wide warnings/basicConfig | `forecasting_engine.py`, engine tests |
| Ledger | 5 ET due date, score only finished bars, exact due bar, stay pending; 11 one bar read per symbol | `forecasting/forecast_tracker.py`, one call site in the engine |
| Pipeline step | 9 fallback ARIMA NaN + sector Target_Days; 13 carry Forecast_30_Prophet; 11 reuse engine tracker | `pipeline/production_steps.py` |

Not done: **12** (drift extrapolation / skill-weight effective n). It changes model behaviour, so it needs the operator's decision under the freeze.

Documentation step: `docs/architecture/signal-engines.md` (CNN-LSTM scaler/threshold), `docs/known_issues/forecast_ito_double_correction_and_horizon_units.md` (F5 superseded), `settings.py` description of `FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED`.
