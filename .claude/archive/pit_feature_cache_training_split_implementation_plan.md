# PIT feature cache training split: plan

1. Give training panels their own cache folder (`PITFeatureStore.for_training()`, `ml_feature_cache_training/`).
2. Use one index name (`ticker`) in `write()`, and normalise older files in `read_range`.
3. Docs: a known-issues write-up plus its README row, `docs/architecture/ml-and-reports.md`, `docs/architecture/data-layer.md`.
4. Tests, then `make local-ci`.
