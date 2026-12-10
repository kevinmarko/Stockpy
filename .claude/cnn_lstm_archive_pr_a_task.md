# CNN-LSTM archive, PR A: task tracker

Plan: `.claude/cnn_lstm_archive_implementation_plan.md` (PR A only). Branch `cnn-lstm-archive-a`.

- [x] Verify the plan's line references against current code (call site at `forecasting_engine.py` ~2692; stale comments are at the persistence docstrings, the `BLEND_REQUIRES_GATE_ADMISSION` comment and two `forecast_tracker.py` comments).
- [x] Grep every consumer of `run_cnn_lstm_forecast`, `MODEL_CNN_LSTM`, `compute_naive_gate` (engine, `pilots/forecasts.py`, `scripts/backfill_naive_forecasts.py`, cycle-profile phase line).
- [x] Remove the `run_cnn_lstm_forecast` call; keep `lstm_multi` all zeros ("no forecast").
- [x] `forecast_tracker.py`: `RETIRED_MODEL_NAMES`, `GATE_REASON_RETIRED`, `compute_naive_gate` rejects retired models first.
- [x] Fix stale comments and the `FORECAST_MODEL_PERSISTENCE_ENABLED` description.
- [x] New `tests/test_cnn_lstm_archived_not_called.py`; adjust `test_forecast_rebuild_f3.py`, `test_forecast_model_persistence.py`.
- [x] Docs: `docs/known_issues/cnn_lstm_unvalidated_in_published_blend_2026_11.md` and its README row.
- [ ] Lead: `make local-ci ARGS="--profile quick"`, PR body `Defaults changed: CNN-LSTM no longer fitted or run; published forecasts unchanged` plus the ledger query, deploy and post-deploy checks (plan step 8).
- [ ] PR B after one clean live day (not part of this PR).
