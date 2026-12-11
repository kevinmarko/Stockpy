# CNN-LSTM reached the published forecast blend with no skill record (2026-11)

> **Archived context (2026-12).** The CNN-LSTM forecaster this write-up is about was archived: `generate_forecast` stopped calling it (PR A) and its code moved to `legacy/` (PR B: `legacy/forecasting/cnn_lstm_forecaster.py`, `legacy/cnn_lstm_worker.py`, `legacy/cnn_lstm_process_pool.py`). The settings, files and tests named below that no longer exist are listed in `legacy/README.md` ("CNN-LSTM forecaster archive"). Kept for the history of why it was archived and how the TensorFlow problems were handled.


**Status:** Fixed in code; merged to `main` on 2026-11-20 as #1219 (branch `forecast-cnn-blend-exclusion`). It takes effect after the next daemon restart. No new setting.

## What happened

PR #1210 (2026-11-19 forecast review) lowered CNN-LSTM's history floor, so the model trained on live symbols for the first time. That was intended. The side effect was not: its untested output went straight into the published blend, `Forecast_{h}`. `Forecast_30` drives the advisory ±3% cases and the sellRange take-profit.

CNN-LSTM is a MinMax-scaled **level** model. It has a linear head, a scaler over about 256 rows, and no bound on its output. From the first cycle that ran it (ledger `recorded_at` 2026-11-19 20:10 UTC), it produced, for example:

| Symbol | Last close | CNN 10d | CNN 30d | CNN 60d | CNN 90d |
|---|---|---|---|---|---|
| PBF | 61.58 | 76.03 | 98.83 | 156.26 | 152.69 |
| MPC | 367.93 | 479.53 | 540.42 | 733.17 | 910.18 |

## Why it reached the blend for some symbols and not others

The live blend is the skill path (`FORECAST_SKILL_WEIGHTING_ENABLED=true`). Every symbol and horizon is still in cold start (n_eff ≤ 9 against `min_obs` 30), so the blend gives equal weight to every model that has **completed ledger rows** in the window. `_blend_with_skill` then keeps only the models in both the weights and this cycle's outputs.

- **PBF and DIV** have completed `cnn_lstm` rows from August 2026 (an earlier CNN run) at h=10, 30 and 60. So CNN-LSTM got 1/4 to 1/5 of the weight there. PBF's published `Forecast_30` was 73.67 against a 61.58 close (+19.6%) and its `Forecast_60` was 86.94 (+41%).
- **MPC, SHEL and XOM** have no completed `cnn_lstm` rows, so CNN-LSTM had no skill weight and was left out. MPC's 90-day $910 never reached `Forecast_90`. It shows up in the ledger only as its raw `cnn_lstm` row, which is recorded on purpose.
- A symbol with no completed rows at all (new to the universe) takes the **static** fallback. That path gives CNN-LSTM a fixed 0.4 weight (sector preference MC), so it would have been exposed too.

## Why the F2 clamp did not stop it

The clamp did run. It was not skipped. Every cycle on 11-19 and 11-20 logged `0 symbols with no GARCH sigma (clamp skipped)`. Reproducing the clamp on the same stored bars (the daemon's 400-day window, GJR-GARCH term structure) gives:

| Symbol | GARCH daily σ | z at h=10 | h=30 | h=60 | h=90 |
|---|---|---|---|---|---|
| PBF | 4.21% | 1.59 | 2.05 | 2.86 | 2.28 |
| MPC | 2.70–2.77% | 3.10 | 2.58 | 3.24 | 3.44 |

Here z = |ln(p / last)| ÷ (σ·√h). The clamp drops a model only when z > k = 4, and none of these exceed 4. PBF is volatile enough that a 2.5× price at 60 days is "only" 2.9σ, so `k·σ·√h` with k = 4 is loose at long horizons for high-vol names. **k was not changed in this fix.** See the recommendation below.

## The fix

1. **CNN-LSTM is kept out of the published blend until the F3 naive gate admits it** for that symbol and horizon (`forecasting_engine.BLEND_REQUIRES_GATE_ADMISSION`).
   - This holds regardless of `FORECAST_NAIVE_GATE_ENABLED`. That flag still only decides whether the gated forecast *replaces* the blend.
   - The admission check reuses the gate decision `generate_forecast` already computes from the one `naive_gate_stats` read per symbol, so no new DB query is added.
   - No tracker, an untrusted stats read, or a rejection all count as "not admitted" (fail closed).
   - The skill path renormalizes over the remaining models.
   - The static path falls into its existing no-CNN branch (ARIMA 0.4 / MC 0.6). That is exactly what was published before #1210, when CNN-LSTM produced nothing for live symbols.
   - CNN-LSTM still trains, and its raw `cnn_lstm` rows are still recorded, so F3 keeps scoring it.
   - When the unadmitted CNN-LSTM is the only surviving model, the horizon is the disclosed fallback: `Forecast_{h}_Is_Fallback=True` and no `blend` row.
2. **The F2 clamp now has a realized-σ fallback, and it is always on** (no flag). When no GARCH sigma exists, the clamp no longer skips. It uses `realized_daily_log_sigma`: the sample std of daily log returns of the fit history, up to and including the origin.
   - The function takes an explicit `origin`, and bars after it are ignored. This is proven by perturbation in `tests/test_forecasting_lookahead.py`.
   - Non-finite and non-positive closes are dropped rather than disabling the clamp. A gap becomes one multi-day return.
   - The function returns `None` (clamp skipped, counted as `sigma_unavailable`) only with fewer than 20 valid returns or a degenerate std (< 1e-12).
   - This changes nothing on today's live cycles, which always have a GARCH sigma. It does cover `FORECAST_USE_GARCH_SIGMA=false`, short histories and failed fits, and it protects ARIMA and Holt-Winters as well as CNN-LSTM.
3. **Blend composition is recorded.** `forecast_errors.blend_models` is a new nullable TEXT column, added by the existing additive migration. It holds the sorted, comma-separated models that carried weight, and it is set on `blend` rows only.
   - Rows written before the column existed stay NULL and are never backfilled.
   - The 2026-11-19..20 `blend` rows that included CNN-LSTM (PBF and DIV at h ≤ 60) therefore stay NULL. F3 statistics should treat 2026-11-19 to the merge date as a discontinuity.
4. **Logging.** `ForecastingStep` reports the realized-σ fallback count in the guard line and adds one line counting symbol-horizons where CNN-LSTM was kept out. That count includes horizons where the skill weights would not have used it anyway.

## Before / after on the same stored bars

The comparison used the live DB read-only, the bars ending at the 2026-11-19 close, the same GARCH term structure, and the same CNN-LSTM and Prophet outputs (replayed from the cached models) for both engines. Persistence was off and the MC seed was fixed in-process. "Ledger" is the `blend` row the daemon recorded for 2026-11-19. origin/main matches it to within Monte Carlo sampling.

| Symbol | h | Close | CNN raw | Ledger | origin/main | branch | change |
|---|---|---|---|---|---|---|---|
| PBF | 10 | 61.58 | 76.03 | 65.57 | 65.57 | 62.09 | −5.32% |
| PBF | 30 | 61.58 | 98.83 | 73.68 | 73.67 | 67.38 | −8.54% |
| PBF | 60 | 61.58 | 156.26 | 86.97 | 86.94 | 63.84 | −26.58% |
| PBF | 90 | 61.58 | 152.69 | 64.98 | 64.93 | 64.93 | 0 |
| MPC | 10/30/60/90 | 367.93 | 479.53 / 540.42 / 733.17 / 910.18 | 368.69 / 401.66 / 382.95 / 392.35 | 368.76 / 401.87 / 383.57 / 393.35 | same | 0 |
| SHEL | 10/30/60/90 | 94.01 | 95.65 / 96.36 / 108.01 / 114.06 | 94.21 / 98.02 / 95.09 / 95.64 | 94.22 / 98.05 / 95.18 / 95.77 | same | 0 |
| XOM | 10/30/60/90 | 158.93 | 164.19 / 146.01 / 162.47 / 187.73 | 159.40 / 165.69 / 161.65 / 163.06 | 159.42 / 165.75 / 161.82 / 163.32 | same | 0 |
| DIV | 10 | 18.38 | 19.36 | 18.65 | 18.65 | 18.42 | −1.27% |
| DIV | 30 | 18.38 | 19.67 | 18.71 | 18.71 | 18.47 | −1.28% |
| DIV | 60 | 18.38 | 19.95 | 18.85 | 18.86 | 18.49 | −1.93% |
| DIV | 90 | 18.38 | 20.04 | 18.52 | 18.54 | 18.54 | 0 |

PBF's `Forecast_30` is still more than 3% above the close after the fix (+9.4%; it comes from Prophet and Monte Carlo), so its advisory case does not flip on this alone.

## Trades in the window

No `main_pipeline` paper position was opened on 2026-11-19 or 2026-11-20. The only `main_pipeline` order in that window was a PK sell (trade 28, opened 2026-09-30, `close_reason=signal_risk_reduce`), filled 2026-11-19 14:48 UTC. That was before the first CNN-LSTM ledger row (20:10 UTC), so CNN-LSTM did not feed it. Whether to list anything in `scripts/feature_freeze_status.py::EXCLUDED_TRADES` is the operator's call.

## Recommendation (not done here)

- **k = 4 is loose for high-vol names at h ≥ 30.** Options to consider:
  - a lower k (3 would have dropped MPC's CNN at 10/60/90 but not PBF's);
  - a per-model bound for level models (e.g. CNN-LSTM output within the training scaler range ± a margin);
  - a horizon-dependent k.
  
  Any of these needs its own before/after diff, because the clamp also drops ARIMA, Holt-Winters and Monte Carlo.
- Prophet also fails naive on the ledger (36% beat rate in the F1 audit) and still enters the h=30 blend. Treating it like CNN-LSTM would be a one-line change to `BLEND_REQUIRES_GATE_ADMISSION`, but it moves every `Forecast_30`, so it needs the operator's OK.

## Tests

- `tests/test_forecast_rebuild_f3.py`: `TestCnnLstmRetiredStaysOutOfTheBlend` (was `TestCnnLstmNeedsGateAdmission` before the 2026-12 archive), `TestRenormalizedBlendWeights`, `TestBlendCompositionColumn`.
- `tests/test_forecast_rebuild_f2.py`: `TestRealizedSigmaFallback`, `test_missing_garch_sigma_clamps_on_realized_sigma`, `test_unmeasurable_sigma_still_skips_clamp`.
- `tests/test_forecasting_lookahead.py`: `TestRealizedSigmaClampFallbackLookahead`, which passes the full series and perturbs only the bars after the origin.
- `tests/test_cnn_lstm_archived_not_called.py` (2026-12 archive): never called, no ledger row, parity with the no-TensorFlow path, gate says retired.

## Update 2026-12-10: CNN-LSTM archived (PR A: stopped being called)

Operator decision: archive the CNN-LSTM forecaster (plan: `.claude/cnn_lstm_archive_implementation_plan.md`; PR A walkthrough: `.claude/cnn_lstm_archive_pr_a_walkthrough.md`).

- **Why.** It never reached a published forecast after the gate fix, and cannot soon:
  - Live ledger, read-only, 2026-12-10: 0 `gated_blend` rows ever admitted `cnn_lstm`, and 0 `blend` rows ever included it.
  - Admission needs `FORECAST_NAIVE_GATE_MIN_OBS` (60) non-overlapping scored outcomes; the best symbol has 2 at h=10, 0 at h=30, none at h=60/90.
  - `scripts/forecast_skill_report.py --models cnn_lstm,naive --non-overlapping`: median |log error| at h=10 is 0.158 vs naive 0.029 (5.5x worse); at h=30 0.172 vs 0.066.
  - A live refit never gets a validation split (embargo 149 windows, about 105 exist), and it was the largest forecasting cost (12-10 09:06: 92 of 149 worker-seconds).
- **What PR A changed.** `generate_forecast` no longer calls `run_cnn_lstm_forecast`; `lstm_multi` stays the all-zero "no forecast" value, so no `cnn_lstm` model forecast exists and no `cnn_lstm` ledger row is written (never a fabricated 0.0). `forecast_tracker.RETIRED_MODEL_NAMES = {cnn_lstm}`; `compute_naive_gate` rejects it first with "retired (archived 2026-12)", so old stats can never admit it. No new setting.
- **Unchanged.** Published `Forecast_{h}`, `_Is_Fallback`, the ungated `blend`, ARIMA and Monte Carlo columns; old `cnn_lstm` ledger rows (pending rows are still scored, nothing deleted); skill views over history; `MODEL_CNN_LSTM` stays in `ALL_MODEL_NAMES`. The phase line still prints `cnn_lstm=0.00s`.
- **Left for PR B** (after one clean live day): move the worker, pool and pipeline to `legacy/`, remove the five CNN-LSTM settings and the TensorFlow guards, and drop the dead `BLEND_REQUIRES_GATE_ADMISSION`. Orphaned model files under `LOCAL_DATA_ROOT/ml_models/forecast_cache/cnn_lstm_*` stay on disk.
- **Rollback:** revert PR A.

## Update 2026-12-10: CNN-LSTM archived (PR B: moved to `legacy/`, settings removed)

PR B (`.claude/cnn_lstm_archive_pr_b_walkthrough.md`) removed the dead code PR A left in place: `cnn_lstm_worker.py`, `cnn_lstm_process_pool.py`, `ml/models/sf_garch_lstm.py` and the CNN-LSTM pipeline of `forecasting_engine.py` are under `legacy/`; the TensorFlow import guards, `BLEND_REQUIRES_GATE_ADMISSION`, the static-blend CNN-LSTM branch and `guard_anchors["cnn_lstm"]` are deleted (`forecast_tracker.RETIRED_MODEL_NAMES` is what keeps it out of any gate decision); the five `CNN_LSTM_*` / `FORECAST_CNN_LSTM_WALKFORWARD_SCALING` settings are gone (leftover `.env` and runtime-flags entries are ignored: `tests/test_settings.py::TestCnnLstmSettingsRemovedAreHarmless`). Tests: `tests/test_cnn_lstm_archive_import_smoke.py`, `tests/test_cnn_lstm_ledger_history_still_read.py`. The `Tests` list above names the tests as of PR A; `test_cnn_lstm_archived_not_called.py` was reworked in PR B (no `run_cnn_lstm_forecast` to patch any more). **Rollback after PR B:** revert PR B and then PR A.
