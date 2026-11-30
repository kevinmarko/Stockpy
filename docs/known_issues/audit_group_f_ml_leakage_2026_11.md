# Audit group F: ML validation leakage (2026-11-30)

**Status: Fixed in code (2026-11-30), 4 of 4. No live model changes until the operator retrains;
registry `deployable` flags may change then.** Found by the API-wiring audit and confirmed by a second
verification pass. These gates matter before the L2 ML-ranker lab is built: its gate must not rest on
leaky folds.

No model was retrained and no validation was re-run for this fix (no network or real data in the
environment that made it). Every number in `ml/registry.yaml` and in the validation summaries was
computed the old way until the commands under "Retrain / re-validate" run.

## w011: `lgbm_ranker` CPCV dropped the 21-day label end

**Where.** `scripts/train_lgbm.py::compute_cpcv_metrics` (feeds `ml/registry.yaml`'s
`lgbm_ranker` row and its `deployable` flag) and `scripts/refresh_validations.py::_build_lgbm_ranker_adapter`
(feeds the `lgbm_ranker` validation summary).

**Root cause.** Each label is a 21-trading-day forward-return rank and dates are sampled every 5
trading days, so a training date up to about 4 sampled dates before a test block carries
test-period returns. With `LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED` at its default (off), the
registry path flattened the panel to a repeated-date index and passed `t1=None`. The splitter's
synthesized "next row" end then purged almost nothing (on a repeated-date index the next row is
usually the same date). The validation adapter returned a bare callable, so the harness also got
`t1=None` and purged one 5-day step instead of 21 days.

**Fix.**
- Registry path, both settings of the flag: the flatten path now passes the DATE-level label end
  (the latest `panel.t1` of any row on that date; over-purging only drops training rows), and the
  inner `ranker.train(...)` early-stopping sub-CV gets the same `t1`. The native path was already
  correct. A panel that is not date-sorted is sorted (stable) before flattening.
- Validation adapter: returns `(X_outer, y_outer, (strategy_fn, t1))`, where `t1` is each outer
  date's latest 21-trading-day window end on the panel's own price calendar.
  `_validate_single_strategy` now accepts a `(strategy_fn, t1)` pair for a flat-indexed adapter and
  passes `t1` to the harness.

**The flag.** `LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED` was neither removed nor flipped. It never
existed only to keep the leak: it chooses the index representation (MultiIndex vs flattened) for
the registry CPCV and for `LGBMCrossSectionalRanker.train()` callers that do not pass the kwarg. The
leak fix is unconditional and does not depend on it, so the correctness fix ships on (default-value
policy) with no default changed. With the fix, both settings purge on the real label end.

**Not changed.** The production fit (`ranker.train(panel.X, panel.y, panel.t1)`) already passed
`t1`. DSR's sample count (unique dates, effective `T*5/21`) and the horizon annualization are
unchanged.

## w010: meta-labeler CPCV on a symbol-stacked index with no `t1`

**Where.** `scripts/train_meta_labelers.py` (feeds `ml/registry.yaml`'s `meta_labeler_*` rows;
`ml/meta_bootstrap.py` registers only deployable rows, and the live `SignalAggregator` meta hard
gate trusts that; `META_LABELING_ENABLED` is on).

**Root cause.** `_assemble_training_set` stacked each symbol's CUSUM events one symbol after
another on a RangeIndex, and `compute_cpcv_metrics` called `run_cpcv_evaluation(t1=None)` on it. The
contiguous CPCV blocks therefore partitioned SYMBOLS, not time, and the overlapping 21-day barrier
windows were never purged or embargoed. Separately, the CUSUM threshold was 2x the median EWMA vol
of the WHOLE sample, so which dates became training events depended on future volatility.

**Fix.**
- `_events_features_labels_for_symbol` returns each event's triple-barrier touch time `t1`;
  `_assemble_training_set` returns `(X, y_primary, y_barrier, event_times)` with the events SORTED
  by date (stable) and `event_times` = `date`, `t1`.
- `compute_cpcv_metrics(..., event_dates=, t1=)` runs CPCV on the date-ordered events, indexed by
  event date, with the real `t1`. Without them it fails closed (honest `None` metrics, so
  non-deployable): an un-purged CPCV cannot back the gate. Same-date events now count as one DSR
  observation (`run_cpcv_evaluation`'s rule for a repeated-date index), which is more conservative
  than the old per-event count.
- The CUSUM threshold is now 2x the TRAILING (expanding) median EWMA vol, NaN for the first 63
  bars (`_trailing_cusum_threshold`). `ml/triple_barrier.py::cusum_filter` accepts a time-varying
  Series threshold for this (no event fires while it is missing; a scalar threshold behaves exactly
  as before).

**Expected effect at the next retrain.** Fewer, differently-dated events (warm-up, trailing
threshold); stricter purging; a smaller DSR sample count. All push DSR down and can raise PBO.

## w295: Forecast Backfill gate measured on different classifiers than the one registered

**Where.** `ml/forecast_backfill.py::step_7_register_live_meta_labelers` with
`ml/forecast_backfill_registry_bridge.py` (only runs when `META_LABELING_BACKFILL_BRIDGE_ENABLED`,
default off).

**Root cause.** `compute_backfill_cpcv_metrics` fits and selects among RandomForests with
`min_samples_leaf` 5/10/20, but step 7 registered `self.models[model_key]`, step 5's diagnostic
`clf_final`, built with sklearn's default `min_samples_leaf=1`, a configuration CPCV never evaluated.
The registry's DSR/PBO and `hyperparameters` described a different model.

**Fix (choice and why).** The registered model is now the DSR-selected candidate refit on all the
data (`fit_selected_backfill_model`), with its real constructor arguments recorded in
`hyperparameters` (`min_samples_leaf` included). This is the CPCV select-then-refit convention: DSR
deflates for the three candidates tried and PBO measures that selection, so the model the metrics
describe is the selected one. The alternative (adding `clf_final`'s config as a fourth candidate and
always registering it) would register a model that is usually not the selected one, so the DSR would
still describe another model. `run_cpcv_evaluation` now also returns `selected_params` (the params of
the trial every DSR input describes; additive key). If CPCV cannot name a candidate, the bridge
returns no metrics, and step 7 registers the diagnostic model with no metrics (non-deployable), never
with metrics from another configuration. Step 5's diagnostic pickle and inference columns are
unchanged.

## w137: `--offline` retrain wrote synthetic-data models into the shared registry

**Where.** `scripts/retrain_models.py::retrain_all`, `scripts/train_lgbm.py::run_training`,
`scripts/train_meta_labelers.py::train_signal`.

**Root cause.** `retrain_all` always passed `confirm_shared_write=True`, with `registry_path=None`
and `offline=offline`; `train_signal(force_synthetic=offline, update_registry=True)` saved into the
shared model dir and wrote `update_model_metrics(path=None)`. An `--offline` run therefore wrote
models trained on a random-walk panel into the machine-global registry (and, through the
dual-persist, the repo-tracked `ml/registry.yaml`), breaking CLAUDE.md's synthetic-data gate.

**Fix.**
- `run_training` refuses (ValueError) a synthetic run without explicit `save_path` AND
  `registry_path`, even with `confirm_shared_write=True`: `offline=True` (before any work), an
  injected `MockDataEngine` (`data_engine.is_synthetic_provider`), or the synthetic fallback when the
  live `DataEngine` is unavailable (once the fallback happens, before training).
- `train_signal` takes `models_dir`; with `force_synthetic` it refuses unless `models_dir` and (when
  `update_registry`) `registry_path` are given.
- `retrain_all` passes `confirm_shared_write=not offline`, and a new `save_dir` (`--save-dir`) for an
  isolated offline run. An `--offline` run without `--registry-path` and `--save-dir` now records
  both trainers as crashed with the refusal message and writes nothing.

Proof that the old path wrote shared state: running the new
`test_offline_with_only_save_path_refuses` against the old `scripts/train_lgbm.py` rewrote the
worktree's repo-tracked `ml/registry.yaml` `lgbm_ranker` row with synthetic metrics (restored with
`git checkout`).

**Not fixed (follow-up).** `_build_price_panel` in `scripts/train_meta_labelers.py` still swaps in a
synthetic series for any single symbol whose live fetch fails on a non-offline run, so a real
retrain can train on a partly synthetic panel and write it to the shared registry.

## Retrain / re-validate (operator's Mac, real data)

```bash
python scripts/train_lgbm.py                               # lgbm_ranker registry row
python scripts/train_meta_labelers.py                      # meta_labeler_timeseries_momentum / _cross_sectional_momentum
python -m scripts.refresh_validations --strategies lgbm_ranker --workers 1
```

`python -m scripts.retrain_models` runs the first two together. The backfill rows
(`meta_labeler_backfill_*`) re-register only through a Forecast Backfill job
(`POST /pilots/forecast_backfill/run`, the webapp's Forecast Backfill tab), and only when
`META_LABELING_BACKFILL_BRIDGE_ENABLED` is on (default off); `scripts/run_forecast_backfill.py`
stops at step 5 and never registers.

## Tests

- w011: `tests/test_train_lgbm.py::TestRegistryCpcvPurgesOverlappingLabels` (real
  `CombinatorialPurgedCV` on the inputs `compute_cpcv_metrics` builds leaves no training row whose
  label window overlaps a test row's, for both flag settings; the same split with `t1=None` leaks),
  `TestNativeMultiIndexT1Threading` (flag-off tests now pin the date-level `t1`),
  `tests/test_refresh_validations.py::TestLgbmRankerAdapterPurgeT1`.
- w010: `tests/test_train_meta_labelers.py` (`test_assembled_events_are_date_sorted_with_barrier_t1`,
  `test_train_signal_cpcv_gets_date_index_and_real_t1`,
  `test_cpcv_split_on_the_real_t1_leaves_no_overlapping_training_event`,
  `test_the_old_unpurged_split_did_leak`, `test_compute_cpcv_metrics_fails_closed_without_event_times`,
  `test_cusum_event_sampling_is_lookahead_free`), `tests/test_cusum_filter.py` (Series threshold,
  warm-up, perturbation).
- w295: `tests/test_forecast_backfill.py::TestForecastBackfillStep7`
  (`test_step_7_registers_the_dsr_selected_candidate_not_clf_final`,
  `test_step_7_without_a_selected_candidate_registers_no_metrics`),
  `tests/test_train_meta_labelers.py::TestComputeBackfillCpcvMetricsReal::test_selected_params_is_the_dsr_selected_candidate`.
- w137: `tests/test_train_lgbm.py::TestSyntheticDataNeverWritesSharedState`,
  `tests/test_train_meta_labelers.py::TestSyntheticRunNeverWritesSharedState`,
  `tests/test_retrain_models.py` (`test_offline_never_confirms_a_shared_write`,
  `test_save_dir_threads_isolated_paths_to_both_trainers`,
  `test_offline_with_real_trainers_and_no_paths_writes_nothing`).

Each new test was run against the pre-fix code (`git checkout origin/main -- <file>`, then restored)
or a mutation of the fix and failed there.
