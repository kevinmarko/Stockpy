# CNN-LSTM archive, PR B: task tracker

Plan: `.claude/cnn_lstm_archive_implementation_plan.md` ("PR B"). Branch `cnn-lstm-archive-b`, based on origin/main fbcbff0a (PR A, #1700, merged).

- [x] Verify the plan's line references against current code (TF guard `forecasting_engine.py` 21-74, helpers 118-177, `_StaleCnnLstmCache` 474, pipeline 1402-2160; `main_orchestrator.py` and `pipeline/production_steps.py` guards at the top).
- [x] `git mv` `cnn_lstm_worker.py`, `cnn_lstm_process_pool.py`, `ml/models/sf_garch_lstm.py` to `legacy/`.
- [x] Move the CNN-LSTM pipeline and the TF guard to `legacy/forecasting/cnn_lstm_forecaster.py` (class `CnnLstmForecaster`, verbatim).
- [x] Delete the TF guards in `forecasting_engine.py`, `main_orchestrator.py`, `pipeline/production_steps.py`; `BLEND_REQUIRES_GATE_ADMISSION` (and the `blend_inputs` filter and `blend_excluded_*` stat it fed); the static `lstm_price` branch; `guard_anchors["cnn_lstm"]`; `lstm_multi`. Keep the `cnn_lstm=` phase-line field.
- [x] Remove the 5 settings from `settings.py`, `shared/env_io.py`, `api/pilots_api.py`, `pilots/settings_domains.py`, `.env.example`, `webapp/src/api/mock.ts`, `tests/test_settings_keysets.py` counts, `tests/test_pilots_api_tunables.py`, `tests/test_gui_env_io_new_keys.py`. No `settings_keysets.py`, `client.ts` or `types.ts` change was needed.
- [x] Leftover-key analysis (runtime-flags store, `.env`, real env, env_io readers/writers, preflight, settings editors) and a test: `tests/test_settings.py::TestCnnLstmSettingsRemovedAreHarmless`.
- [x] Drop TensorFlow from `requirements-optional.txt`; comments in `setup.sh`, `deploy/setup_vps.sh`, `.claude/hooks/cloud_bootstrap.sh`.
- [x] Tests: moved the CNN-LSTM/TF-only files and the CNN-LSTM halves of mixed files to `legacy/tests/`; reworked `test_cnn_lstm_archived_not_called.py`, `test_forecast_rebuild_f2/f3.py`, `test_forecasting_improvements.py`, `test_forecasting_engine.py`; slimmed `test_tensorflow_stub_scoping.py`; removed the CNN-LSTM caches from `tests/_process_global_caches.py`; `scripts/local_ci.py` ML watched path.
- [x] New: `tests/test_cnn_lstm_archive_import_smoke.py`, `tests/test_cnn_lstm_ledger_history_still_read.py`.
- [x] Docs: `legacy/README.md`, CLAUDE.md and AGENTS.md (mirror), `docs/architecture/{signal-engines,testing,data-layer,ml-and-reports}.md`, `docs/architecture.md`, `docs/HOW_TO_GUIDE.md`, `docs/RUNBOOK.md`, signal docs, known-issue docs and README rows, `docs/FEATURE_TIER_HISTORY.md`, incident-triage skills.
- [x] Verification (targeted tests, webapp typecheck and vitest, final grep): see the walkthrough.
- [ ] Lead: review, `make local-ci` (full: PR B touches `conftest.py`-adjacent test infrastructure `tests/_process_global_caches.py` and `requirements-optional.txt`), PR body `Defaults changed: 5 settings removed`, deploy, post-deploy checks.
