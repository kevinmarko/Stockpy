# Keep CNN-LSTM out of the published blend (2026-11): walkthrough

Full write-up: `docs/known_issues/cnn_lstm_unvalidated_in_published_blend_2026_11.md`.

## What changed
- **`forecasting_engine.py`**
  - `BLEND_REQUIRES_GATE_ADMISSION = {cnn_lstm}`. In `generate_forecast`, the F3 gate decision is now computed before the blend.
  - `blend_inputs` holds the guarded models minus any member of that set that the gate did not admit (trusted stats only).
  - The blend, `Is_Fallback` and the `blend` row all use `blend_inputs`. The gated forecast and the raw ledger rows are unchanged.
  - `_blend_with_skill_detail` returns `(price, composition)` with byte-identical arithmetic; `_blend_with_skill` wraps it.
  - `realized_daily_log_sigma(closes, min_returns=20, *, origin=None)` is the clamp's sigma when no GARCH σ exists. New guard stats: `sigma_realized_fallback` and `blend_excluded_cnn_lstm`.
- **`forecasting/forecast_tracker.py`**: the nullable `blend_models` column (DDL plus the additive migration), and a `blend_meta` kwarg on `record_forecasts`, written on insert and on upsert. Nothing else changed in the tracker.
- **`pipeline/production_steps.py`**: only the ForecastingStep guard-stats logging block, which is a different region from the dual-momentum consumer.
  - Why this file was touched at all: the existing guard line said "N symbols with no GARCH sigma (clamp skipped)". After this change, a missing GARCH σ usually no longer means the clamp was skipped, so that line would have been wrong.
  - The block now reports the realized-σ count separately and adds one line counting the CNN exclusions.

## Evidence
- **F2 root cause.** The GARCH σ was present: every cycle on 11-19 and 11-20 logged 0 symbols with no GARCH sigma, and recomputing on the stored bars gives PBF a 4.21% daily σ. The CNN's z-scores are at most 2.86 (PBF) and 3.44 (MPC), all below k = 4. k is unchanged; see the recommendation in the known-issue doc.
- **Why only PBF and DIV moved.** The live blend is the cold-start skill path, which only blends models that have completed ledger rows. PBF and DIV have August `cnn_lstm` rows at h ≤ 60. MPC, SHEL and XOM have none, so CNN-LSTM never reached their published blend, even MPC's 90-day $910.
- **Before/after.** Live DB read-only, the same bars, GARCH and CNN/Prophet outputs for both engines, persistence off. origin/main reproduces the 11-19 ledger `blend` rows to within MC sampling. Changes:
  - PBF: −5.3% / −8.5% / −26.6% / 0 at h = 10/30/60/90;
  - DIV: −1.3% / −1.3% / −1.9% / 0;
  - MPC, SHEL and XOM: no change.

  Full table in the known-issue doc and the PR body.
- **Trades.** No `main_pipeline` position was opened on 11-19 or 11-20. The only order was a PK sell on 11-19 at 14:48 UTC (`signal_risk_reduce`), which came before the first CNN-LSTM ledger row at 20:10 UTC.
- **Golden fixtures.** The advisory golden test (#1217, frozen GARCH, byte-for-byte) and the daemon-advisory equivalence tests pass unchanged. Those fixtures run with no TensorFlow output in the blend, so no golden value moved.

## Verification (this session)
- `tests/test_forecast_rebuild_f2.py`, `test_forecast_rebuild_f3.py`, `test_forecasting_lookahead.py`, `test_forecasting_engine.py` and `test_forecast_tracker.py`, each run with `-p no:xdist`. Results are in the PR.
- Earlier in the session, before the host memory limit: those files plus advisory, the advisory goldens, shadow equivalence, snapshot parity, F1, improvements, quantitative models and persistence, 704 passed in total.
- `make ci`, `make local-ci` and `make verify` were not run here because of the host RAM constraint; the coordinator runs the full gate.

## Known trade-offs / open
- `blend_excluded_cnn_lstm` also counts horizons where the skill weights would have left CNN-LSTM out anyway.
- The 2026-11-19..merge `blend` rows that included CNN-LSTM have `blend_models` NULL. F3 statistics should treat that window as a discontinuity.
- Prophet fails naive too and still enters h=30. Gating it the same way is the operator's call.
