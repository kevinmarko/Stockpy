# Archive the CNN-LSTM forecaster — implementation plan

Status: DRAFT for operator review (2026-12-10). Tier: "Everything else" (forecasting engine), so two PRs.
Operator decision (2026-12-10): archive it. Design advice from a Fable advisor review (read-only), checked by the lead
session where noted.

## Why

- **It does not affect published forecasts today, and cannot soon.**
  - The naive gate (`forecasting_engine.py::_naive_gated_forecast`, `BLEND_REQUIRES_GATE_ADMISSION` ~line 297)
    keeps CNN-LSTM out unless admitted.
  - Live ledger, read-only, 2026-12-10: 0 `gated_blend` rows ever admitted `cnn_lstm`, and 0 `blend` rows ever
    included it.
  - Admission needs ≥60 non-overlapping scored outcomes (`FORECAST_NAIVE_GATE_MIN_OBS`). The best symbol has 2 at
    h=10, 0 at h=30, and none at h=60/90.
- **It is much worse than naive.** `scripts/forecast_skill_report.py --models cnn_lstm,naive --non-overlapping`: median
  |log error| at h=10 is 0.158 vs naive 0.029 (5.5× worse); at h=30 it is 0.172 vs 0.066.
- **It cannot be fixed by a validation split.** Live refits never get one: the embargo is 149 windows and only about
  105 exist (`purged_train_val_split`).
- **It is the largest cost in forecasting.** 12-10 09:06: 92 of 149 worker-seconds. 10:06: 149 of 266.

## Consumers (Fable's map; the full table is in the advisor report summarized here)

| Consumer | When CNN-LSTM stops |
|---|---|
| Published `Forecast_{h}`, `_Is_Fallback`, `forecast_alignment` signal | Unchanged (it was never admitted; the ledger query above confirms) |
| Ungated `blend` row, primary ARIMA/MC columns | Unchanged |
| Forecast ledger `model_name='cnn_lstm'` | No new rows. Pending rows are still scored for up to 90 business days. Nothing is deleted |
| Skill weights, skill views, reliability curves, skill report | Keep working on history; n stops growing |
| Forecasts screen gate list | Would keep saying "too few scored pairs" → A3 makes it say "retired" |
| Phase timing `cnn_lstm=` (cycle-profile) | Prints 0.00 s. Keep it as the post-deploy probe |
| Model files under `LOCAL_DATA_ROOT/ml_models/forecast_cache/cnn_lstm_*` | Orphaned, left on disk (operator may delete) |
| `ml/models/sf_garch_lstm.py` (shares the worker/pool) | No production caller (`api/metrics_api.py`). Archived with the worker in B, so it never silently degrades |
| lgbm ranker, advisory, MCP, catalog, help text | Comments/docstrings only |
| Pilots API tunables (4 keys), webapp `mock.ts` | Inert after A; removed in B |

No lab group, rule study, pilot or MCP tool depends on it: the grep of `execution/`, `validation/`, `signals/`,
`sizing/`, `scripts/lab_*` is empty.

## PR A — stop calling it (small runtime change, one-commit revert)

1. `forecasting_engine.py::generate_forecast` (~2692-2700): remove the `run_cnn_lstm_forecast` call. Keep
   `lstm_multi = {h: 0.0 ...}`. This is the path every host without TensorFlow already runs.
2. Leave the worker, the pool, the settings and `BLEND_REQUIRES_GATE_ADMISSION` in place (dead, removed in B).
3. `forecasting/forecast_tracker.py`:
   - Add `RETIRED_MODEL_NAMES = frozenset({MODEL_CNN_LSTM})` and a reason `"retired (archived 2026-12)"`.
   - `compute_naive_gate` rejects a retired model first. It can never be admitted from old stats, and the Forecasts
     screen says why.
   - Keep `MODEL_CNN_LSTM` in `ALL_MODEL_NAMES` so readers of historical rows work.
4. No new setting. A default-off `CNN_LSTM_ENABLED` would break the default-value policy; this is a removal.
5. Tests:
   - New `tests/test_cnn_lstm_archived_not_called.py`:
     - `run_cnn_lstm_forecast` patched to raise and TF patched available: `generate_forecast` still succeeds, records
       no `cnn_lstm`, and the phase time is 0.
     - A pinned parity test: `Forecast_{10,30,60,90}`, `_Is_Fallback`, bands, ARIMA and MC are identical to the
       pre-change output.
     - A gate test: stats that would admit cnn_lstm give "retired", and the other weights sum to 1.
   - Adjust tests that expect `generate_forecast` to produce cnn_lstm (`test_forecast_rebuild_f2/f3`,
     `test_forecasting_engine`, `test_cnn_lstm_isolation_dispatch`, `test_forecast_model_persistence`).
6. Docs:
   - Append the decision, skill numbers and ledger-query result to
     `docs/known_issues/cnn_lstm_unvalidated_in_published_blend_2026_11.md` and update its README row.
   - Fix the stale comments the earlier review found: `forecasting_engine.py` ~1976-1983 / ~2032 and
     `forecast_tracker.py` ~348.
   - Fix the `settings.py` description that says `FORECAST_MODEL_PERSISTENCE_ENABLED` defaults to False.
7. Gate:
   - Targeted tests plus `tests/test_forecasting_lookahead.py`, `tests/test_synthetic_data_gate_inner_writers.py`,
     `tests/test_production_steps_coverage_wave2.py`.
   - `make local-ci ARGS="--profile quick"`.
   - PR body: `Defaults changed: CNN-LSTM no longer fitted or run; published forecasts unchanged` with the query
     output.
8. Deploy (operator OK), then check:
   - Cycle-profile `cnn_lstm=0.00s`, and forecasting worker-seconds drop by the old CNN-LSTM share.
   - No "CNN-LSTM cache ... Refitting" lines.
   - `MAX(forecast_day)` for `cnn_lstm` stays at the deploy day.
   - The `gated_blend` admitted/fallback split matches the day before.
   - The four closed-trade counts agree.

## PR B — move to `legacy/` and remove settings (after A has run one clean live day)

1. `git mv` to `legacy/`: `cnn_lstm_worker.py`, `cnn_lstm_process_pool.py`, `ml/models/sf_garch_lstm.py`. Move the
   CNN-LSTM pipeline out of `forecasting_engine.py` (~1402-2160) to `legacy/forecasting/cnn_lstm_forecaster.py`.
   Delete the TF import guards (`forecasting_engine.py` 22-119, `main_orchestrator.py` 27-55,
   `pipeline/production_steps.py` 4-32), `BLEND_REQUIRES_GATE_ADMISSION` (the retired set now guarantees it), the
   static `lstm_price` branch and `guard_anchors["cnn_lstm"]`.
2. Remove the 5 settings: `FORECAST_CNN_LSTM_WALKFORWARD_SCALING`, `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED`,
   `CNN_LSTM_PROCESS_POOL_WORKERS`, `CNN_LSTM_MODEL_CACHE_MAX_MODELS`, `CNN_LSTM_SUBPROCESS_TIMEOUT_SECONDS`.
   - `.env` leftovers are ignored (`Settings` has `extra="ignore"`).
   - **To check before B:** how `runtime_flags.apply_overrides` treats a stored key that is no longer a field. Add a
     test.
   - Also remove them from `shared/env_io.py`, `api/pilots_api.py` tunables, `.env.example`, `webapp/src/api/mock.ts`
     and the keyset tests.
3. Dependencies: drop the TensorFlow block from `requirements-optional.txt`, `setup.sh` and `deploy/setup_vps.sh`.
   TF stays installed on the Mac, unused.
4. Tests: move the CNN-LSTM/TF-only tests to `legacy/tests/` and split the mixed ones (Fable's list).
   - New `tests/test_cnn_lstm_archive_import_smoke.py`, modeled on `test_forecasting_f4_archive_import_smoke.py`. It
     blocks `tensorflow` and the archived modules and proves every entry point imports.
   - A ledger-reader regression test: historical `cnn_lstm` rows are still scored and read, and blends over the
     remaining models sum to 1.
5. Docs:
   - `legacy/README.md` section.
   - CLAUDE.md/AGENTS.md "Archived subsystems" bullet, and rewrite the test-isolation bullet that cites
     `tests/_tensorflow_stub.py` (only if the stub moves).
   - `docs/architecture/signal-engines.md`, `testing.md`, `HOW_TO_GUIDE.md`, `RUNBOOK.md`, signal docs, help content.
   - Mark the three CNN-LSTM known-issue docs as archived context.
6. Keep `cnn_lstm=0.00s` in the phase line, so the cycle-profile parser and its test need no change.
7. Gate: `make local-ci` **full**, because B touches dependencies and test infrastructure (`conftest.py`,
   `tests/_process_global_caches.py`), plus the webapp typecheck and vitest. PR body: `Defaults changed: 5 settings
   removed`.

## What the operator loses
The CNN-LSTM skill series stops growing (history kept); four Forecasting tunables in the PWA; the walk-forward
scaling option and the TF deadlock isolation (in `legacy/`); `SFGarchLSTMModel` (no production caller). Rollback:
revert A (artifacts on disk are untouched); after B, revert both.

## Subagents
- PR A builder: **Sonnet** (small, fully specified). Reviewer: **Opus** (forecast parity and gate logic).
- PR B builder: **Sonnet** (mechanical moves, many files). Reviewer: **Opus** (the import-smoke coverage, settings
  removal and test-infrastructure edits).
- Fable is consulted only if a review disagrees about the gate or the parity test.
