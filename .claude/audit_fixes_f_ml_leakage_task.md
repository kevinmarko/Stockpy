# Audit fixes F: ML validation leakage - task tracker

- [x] w011 lgbm_ranker registry CPCV + validation adapter purge on the 21-day label end (test_train_lgbm TestRegistryCpcvPurgesOverlappingLabels, test_refresh_validations TestLgbmRankerAdapterPurgeT1)
- [x] w010 meta-labeler CPCV on date-ordered events with barrier t1; trailing CUSUM threshold (test_train_meta_labelers, test_cusum_filter)
- [x] w295 backfill bridge registers the DSR-selected candidate refit on all data (test_forecast_backfill TestForecastBackfillStep7, test_train_meta_labelers TestComputeBackfillCpcvMetricsReal)
- [x] w137 synthetic-data runs never write the shared registry/model dir (TestSyntheticDataNeverWritesSharedState, TestSyntheticRunNeverWritesSharedState, test_retrain_models)
- [x] fail-on-old proof for every new test (origin/main checkout or mutation)
- [x] known-issue doc + README row, fix log, lgbm_ranker.md, ml-and-reports.md
- [x] targeted + importer tests green
- [x] `scripts/local_ci.py --profile quick` all 7 steps PASS (table in the PR)
