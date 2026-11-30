# Audit fixes F: ML validation leakage - walkthrough

- **w011.** `compute_cpcv_metrics`'s flatten path now builds `t1_for_cv = _date_level_t1(panel.t1, date_index)`
  and the inner `ranker.train` gets the matching per-row date-level `t1` with the path's own
  `use_native_multiindex_cv`. The lgbm validation adapter returns `(strategy_fn, t1)`;
  `_validate_single_strategy` unpacks a `(callable, t1)` pair on the flat branch. The new test runs
  the real `CombinatorialPurgedCV` on exactly what `compute_cpcv_metrics` hands it and counts
  training rows whose true 21-business-day label window overlaps a test row's: 0 on both flag
  settings, > 0 with `t1=None`.
- **w010.** Events carry the barrier touch time; `_assemble_training_set` sorts by date and returns
  `event_times`; `compute_cpcv_metrics` needs `event_dates`/`t1` and indexes the CPCV frame by event
  date (each fold resets to a positional index before `MetaLabeler.fit`, which aligns by label).
  `_trailing_cusum_threshold` = 2x expanding median vol, 63-bar warm-up; `cusum_filter` accepts it as
  a Series (scalar path unchanged). Perturbation test: a vol burst after a cut leaves earlier events
  and features identical (fails when the full-sample median is restored).
- **w295.** `run_cpcv_evaluation` returns `selected_params` (params of `best_overall_idx`). The bridge
  maps it back to a `_CANDIDATE_PARAMS` dict; step 7 refits that candidate on all data and records its
  hyperparameters; no candidate -> no metrics.
- **w137.** `_SYNTHETIC_SHARED_WRITE_REFUSAL` in `run_training` (offline, MockDataEngine, live fallback);
  `train_signal(models_dir=...)` guard; `retrain_all(save_dir=...)`, `confirm_shared_write=not offline`.
  Running the new lgbm guard test against the old code rewrote the worktree's `ml/registry.yaml`
  (restored), which is the bug itself.
- Judgment calls: flag kept, not flipped (index choice only now); meta DSR T now counts unique event
  dates (conservative, the existing repeated-date convention); the meta-labeler's per-symbol
  synthetic fallback on live runs is left as a follow-up.
