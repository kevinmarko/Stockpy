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

## Round 2 (operator approved finding 12 and "fix everything"; 3 agents)
- **Drift (finding 12).** `ForecastingEngine.shrink_drift` shrinks MC's daily log drift toward 0 (mu·max(0, 1−1/t²); NaN when unmeasurable), used in `generate_forecast` and ForecastingStep's fallback. ARIMA(1,1,1) `trend='n'`. Holt-Winters picks level-only / damped / additive trend by AICc on the full history (a 5-bar holdout was too noisy).
  Backtest, read-only cached bars, 22 symbols, 360-bar windows, 6251 origins; median |log error| ÷ naive's (above 1 = worse than naive):

  | Model | h=10 old | h=10 new | h=30 old | h=30 new |
  |---|---|---|---|---|
  | MC (published mean) | 0.9985 | 1.0048 | 1.020 | 0.979 |
  | ARIMA | 1.0084 | 1.0072 | 1.0275 | 1.0078 |
  | HW | 1.0089 | 1.0077 | 1.0180 | 1.0026 |

  Drift is set to exactly 0 in 67% of windows. MC's h=30 "beat" is mostly the lognormal-mean +0.5σ²h in a bull-heavy sample; ARIMA/HW are now unbiased but still have no skill over naive.
- **Honest counts (finding 12).** Skill-blend and F3-gate maturity count non-overlapping outcomes (`count_non_overlapping_outcomes`, one row per ET day, days ≥ BDay(h) apart), with the lookback widened to (min_obs+1)·h trading days (`effective_lookback_days`). Shared helper `skill_model_stats_from_rows` is also used by `pilots/observability.py`. Live ledger (2026-07-10..11-19): largest n_eff is 9 at h=10, 3 at h=30, 1 at h=60/90, so every symbol/horizon is equal-weighted; h=10 matures around 2027-09, and the F3 gate (min 60) admits nothing for years.
- **CNN-LSTM.** No leaking fallback split: when a purge is impossible, train with no validation data (20-epoch cap, EarlyStopping on training loss). Caches carry a `_meta.json` stamp (scaling version 2, walk-forward flag, lookback, horizons, features); missing/mismatched stamps or a close >20% of the range outside scaler_y force a refit. The worker's old `print()` corrupted its pickle reply channel; it is gone, and the pool treats a garbled reply as a broken worker.

## Still open
- `forecast_direction_arima_hw` validation was produced with the drifting models; it needs a re-run (see PR).
- `scripts/clean_forecast_ledger.py` / `scripts/backfill_naive_forecasts.py` "before/after weights" estimates still use raw `COUNT(*)`; they are offline reports, not the live path.
- Whether to lower `FORECAST_NAIVE_GATE_MIN_OBS` (60) now that it counts independent outcomes: operator's call.
