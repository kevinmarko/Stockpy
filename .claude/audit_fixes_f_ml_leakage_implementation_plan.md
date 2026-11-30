# Audit fixes F: ML validation leakage - implementation plan

Scope: four confirmed leaks in how ML deployability gates are measured (w011, w010, w295, w137).
No retraining, no network; the operator re-trains / re-validates on the Mac.

1. **w011 lgbm_ranker CPCV t1** - `scripts/train_lgbm.py::compute_cpcv_metrics`: pass the
   date-level label end (`_date_level_t1`) on the flatten path, and to each fold's inner
   `ranker.train`. Keep `LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED` (it now only picks the index
   representation; the fix is unconditional, so no default changes). `refresh_validations`:
   `_build_lgbm_ranker_adapter` returns `(strategy_fn, t1)`; `_validate_single_strategy` threads a
   flat adapter's tuple `t1` to the harness (hunk confined to the lgbm adapter + its dispatch).
2. **w010 meta-labeler CPCV** - `scripts/train_meta_labelers.py`: keep each event's barrier `t1`,
   sort events by date, run CPCV on a date index with the real `t1`, fail closed without it; trailing
   CUSUM threshold (expanding median vol) via a Series threshold in `ml/triple_barrier.py::cusum_filter`.
3. **w295 backfill bridge** - register the DSR-selected candidate refit on all data
   (`fit_selected_backfill_model`), with its hyperparameters; `run_cpcv_evaluation` reports
   `selected_params`. Rejected: adding `clf_final` as a candidate (the registered model would usually
   not be the selected one).
4. **w137 synthetic writes** - `run_training` and `train_signal` refuse shared paths on synthetic
   data; `retrain_all` passes `confirm_shared_write=not offline` and `--save-dir`.

Tests: regression tests per finding in the modules' existing test files, each shown to fail on the
pre-fix code (checkout of origin/main or mutation). Gate: targeted + importer tests, then
`scripts/local_ci.py --profile quick` (ml-audit and ml-lookahead run).

Docs: `docs/known_issues/audit_group_f_ml_leakage_2026_11.md` + README row,
`docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-30 entry), `docs/signals/lgbm_ranker.md` Backtest
Validation note, `docs/architecture/ml-and-reports.md`. CLAUDE.md unchanged (no rule or command
changed).
