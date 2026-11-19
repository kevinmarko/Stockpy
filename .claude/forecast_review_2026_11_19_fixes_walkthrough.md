# Forecast review fixes (2026-11-19): walkthrough

## What changed
- **CNN-LSTM is back on.** The refit needed 310 feature rows; the live `BARS_BACKFILL_DAYS=400` window gives ~256, so it was skipped for every symbol (only AAPL ran, from an old cache). Floor is now `lookback + max_h - 1 + 60` = 209, and the skip logs at INFO. Scalers and targets now use every row through the origin (only the last 90 rows are excluded, as window ends), so the model can forecast above an old price range. Walk-forward inference scales its window by min/max through the origin, matching training.
- **No more $0 forecasts.** `generate_forecast` seeds NaN and re-raises unexpected errors, so ForecastingStep's disclosed Monte Carlo fallback and advisory's `forecast_failed` run.
- **Prophet** failure returns NaN (left out of the blend, ledger and dashboard). A cached model is reused only when its fit ends on the current last bar; otherwise it is refit.
- **MC_Target/Lower/Upper and ARIMA** come from the guarded `target_days` horizon result; no duplicate unguarded simulation.
- **Warnings:** no module-level `filterwarnings("ignore")` or `basicConfig`; fits are wrapped locally.
- **Ledger:** due date = ET day of `forecast_ts` + BDay(h); scored only after that day is over, against the bar dated that day (prior bar only across NYSE holidays). An unresolvable row stays pending instead of taking today's price. One bar read per symbol per cycle.
- **Pipeline fallback:** ARIMA is NaN (was today's price), Target_Days follows the sector config, `Forecast_30_Prophet` reaches the dashboard, and the tracker is only built when no engine is injected.

## Known trade-offs
- At ~256 feature rows the purged train/val split's 149-row embargo leaves no training windows, so it falls back to the unpurged split (logged). That only affects EarlyStopping's epoch choice; the forecast still uses data up to the origin only. A purged split needs ~340+ rows.
- Cached CNN-LSTM models saved before this change keep their old scaler until they go stale (`FORECAST_MODEL_RETRAIN_DAYS`). Clear the cache if you flip `FORECAST_CNN_LSTM_WALKFORWARD_SCALING`.
- With persistence on, the Prophet cache only helps when a cycle reruns on the same last bar.
- A symbol whose bar store is permanently broken keeps ledger rows pending (visible in `pending_count`).
- `catch_warnings` swaps a process-wide filter list, so parallel fits can show or hide a stray warning; forecasts are unaffected.

## Not done
- Finding 12 (drift extrapolation, skill weight effective n): needs operator decision.
