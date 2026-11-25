# LGBM ranker signal keyed its scores by row number, so every ticker scored neutral (2026-11)

**Status:** Fixed (2026-11-25). Found by the T4 `signals/` bug sweep
(`.claude/bug_sweep_signals_2026_11_findings.md`, finding F1). Severity 3 (MEDIUM), latent: the module's
`SIGNAL_WEIGHTS` entry is 0.0 and `ml/registry.yaml` marks the model non-deployable, so no live or paper
score moved. No setting changed.

## Symptom

`signals/lgbm_ranker.py::LGBMRankerSignal.pre_compute` built the feature matrix from `universe_df` as given
and stored `context.lgbm_scores = ranker.predict_score(feat_df).to_dict()`, i.e. keyed by `universe_df.index`.
`compute()` then looks each ticker up by its `Symbol` (`lgbm_scores.get(ticker, 0.5)`).

Both production callers pass a **RangeIndex** frame with a `Symbol` column:

- `pipeline/production_steps.py` (`global_registry.run_pre_compute(ctx.dashboard_df, ...)`):
  `processing_engine.compile_dashboard` builds `dashboard_df` from a list of row dicts and
  `_drop_benchmark_only_rows` `reset_index`es it;
- `pipeline/advisory_inputs.py` (`universe_df = pd.DataFrame(rows)`).

So the scores were keyed `0, 1, 2, ...`, every `compute()` lookup missed, and the module scored the neutral
0.5 rank (score 0.0) for every ticker even with a deployable model. `ml.feature_engineering.build_pit_feature_matrix`,
documented as taking a frame "indexed by ticker", also received integer row labels. The module's own tests
only used ticker-indexed frames, so nothing failed.

## Fix

`pre_compute` re-indexes the universe by `Symbol` (keeping the column) before the feature build when a
`Symbol` column is present. A ticker-indexed frame without `Symbol` (the existing tests, offline tools) is
unchanged.

Score change on valid inputs: with a deployable model ranking AAPL 0.9 and MSFT 0.1 on a RangeIndex universe,
`compute(AAPL)` was 0.0 (missed lookup) and is now +0.8; MSFT −0.8. While the weight stays 0.0 the final
score is unchanged.

## Test

`tests/test_lgbm_ranker_signal.py::test_pre_compute_keys_scores_by_symbol_on_a_range_indexed_universe`
fails before the fix (`feat_df.index == [0, 1]`) and passes after.
