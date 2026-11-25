# Training panels overwrote the daemon's daily PIT snapshots (2026-11)

**Status: Fixed (2026-11-22).** The fix stops future overwrites. The snapshots already lost can't be recovered from the cache.

## Symptom

`~/.stockpy_local/ml_feature_cache/features_<YYYYMMDD>.parquet` had two writers:

- the daemon's `StrategyEvalStep` (one real snapshot per day, full universe, with fundamentals)
- `ml/training_data.py::build_training_panel` (every `step_days`-th date of its window, the training universe, no fundamentals)

Training wrote over any daemon file with the same date. The 2026-11-21 14:41 `refresh_validations` run replaced the daemon's snapshots for 10-02, 10-09, 10-16, 10-23, 10-30, 11-06, 11-13 and 11-20. A 6-ticker run on 11-15 overwrote another set. About a fifth of the daemon's daily snapshots since August are gone.

The two writers also named the index differently: the daemon used `Symbol`, training used `ticker`. The cache held 1,653 `ticker` files and 36 `Symbol` files, and `PITFeatureStore.read_range` raised `KeyError` on any range that mixed them.

## Fix

- **Separate folders.** `build_training_panel` writes through `PITFeatureStore.for_training()`, which uses `ml_feature_cache_training/` (`ml.data.store.training_cache_dir()`, derived from `_CACHE_DIR` so test isolation covers it). The daemon keeps `ml_feature_cache/`.
- **One index name.** `PITFeatureStore.write` stores the index as `ticker`, and `read_range` normalises older `Symbol` or unnamed files before concatenating.

## Tests

- `tests/test_codebase_review_fixes_2026_11_22.py` (mixed index names; the training store never shares the live folder)
- `tests/test_training_panel.py::test_pit_cache_populated` (training writes its own folder, not the live one)
