# FMP PR 7 task tracker

Plan: `.claude/fmp_pr7_news_batch_first_implementation_plan.md`. Doc: `docs/FMP_INTEGRATION.md` section 20.

- [x] Trace the per-symbol `ensure_fresh` callers before the batch (`data/sentiment_sources.py` `FMPNewsSource.fetch_range`, reached from `NewsCatalystSignal._run_multi_source_ingestion`)
- [x] Prefetch once per cycle before the ingestion; later prefetch skipped when it ran
- [x] Tests `tests/test_fmp_pr7_news_batch_first.py`; fail-on-`origin/main` proof
- [x] Docs: `docs/FMP_INTEGRATION.md` section 20, `docs/architecture/testing.md`
- [x] Targeted tests, then `local_ci.py --profile quick`
- [x] Commit and push `fmp-pr7-news-batch-first` (no PR opened; the coordinator decides)
- [ ] After deploy: measure the first warm cycle with `fmp-usage-measure`
