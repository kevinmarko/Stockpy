# CNN-LSTM archive, PR A: walkthrough

Stops calling the CNN-LSTM forecaster. Nothing is moved or deleted (that is PR B).

## Runtime change
- `forecasting_engine.py::generate_forecast`: the `run_cnn_lstm_forecast` call and its `cnn_lstm` phase timer are gone. `lstm_multi` stays `{h: 0.0}`, the same "no forecast" value a host without TensorFlow already produced, so `lstm_res > 0` is False: no `cnn_lstm` entry in `model_forecasts`, nothing for the blend, the guards or the gated blend to see, and no `cnn_lstm` ledger row (no fabricated 0.0). The phase line still prints `cnn_lstm=0.00s` (`sec.get("cnn_lstm", 0.0)`), the post-deploy probe.
- `forecasting/forecast_tracker.py`: `RETIRED_MODEL_NAMES = frozenset({MODEL_CNN_LSTM})`, `GATE_REASON_RETIRED = "retired (archived 2026-12)"`. `compute_naive_gate` rejects a retired model before reading its stats, whether or not it is a candidate, so old stats can never admit it. `MODEL_CNN_LSTM` stays in `ALL_MODEL_NAMES`, so history is still read and scored.
- No new setting. Worker, pool, five settings, TF guards and `BLEND_REQUIRES_GATE_ADMISSION` stay (dead; PR B removes them).

## Consumers checked
- `pilots/forecasts.py` (Forecasts screen gate list): passes the `rejected` map through as free text, so the screen shows "retired (archived 2026-12)". Nothing parses reason strings.
- `scripts/backfill_naive_forecasts.py`: uses only `admitted`; cnn_lstm is now never in it.
- `forecasting_engine._naive_gated_forecast`: unchanged; candidates never include cnn_lstm.
- `pipeline/production_steps.py` phase log and the `blend_excluded_cnn_lstm` guard stat: the stat now stays 0 and its warning never fires.

## Comments and descriptions fixed
Persistence docstrings ("opt-in" became on by default since 2026-11-21), the `BLEND_REQUIRES_GATE_ADMISSION` comment ("still trains and is recorded"), the module docstring, two `forecast_tracker.py` comments, and the `FORECAST_MODEL_PERSISTENCE_ENABLED` description that said "When False (the default)".

## Tests
- New `tests/test_cnn_lstm_archived_not_called.py`: never called with TF "available" and the entry point raising; no `cnn_lstm` ledger row; phase 0; parity of every published column and ledger row with the no-TensorFlow engine (also with seeded stats that once admitted cnn_lstm); gate rejects as retired, other weights sum to 1.
- `tests/test_forecast_rebuild_f3.py`: `TestCnnLstmNeedsGateAdmission` became `TestCnnLstmRetiredStaysOutOfTheBlend` (no cnn row, identical forecasts).
- `tests/test_forecast_model_persistence.py`: the two ticker-threading tests now assert the CNN-LSTM entry point is not called.

## Docs
`docs/known_issues/cnn_lstm_unvalidated_in_published_blend_2026_11.md` (decision, numbers, ledger-query result) and its README row.

## Rollback
Revert this PR; model artifacts on disk are untouched.
