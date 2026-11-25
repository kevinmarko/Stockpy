# ML / sentiment / webapp efficiency fixes — task tracker

- [x] Sentiment audit: `doc_key` column + UNIQUE index + migration; `INSERT OR IGNORE`
- [x] `scripts/dedupe_sentiment_audit.py` (dry run verified read-only on the live DB:
      1,207,362 rows, 26,598 documents, 1,180,764 duplicates); `--apply` left to the operator
- [-] PIT store split: moved to the parallel session's branch
- [x] Training panel: vectorized price features, per-symbol fundamentals preload,
      vectorized labels/t1 (93 s → 6.7 s for 100 tickers × 3,000 bars)
- [x] PIT fundamentals write-date (`as_of`) guard
- [x] `train_lgbm`: one predict per slice
- [x] Webapp: in-flight GET dedupe; throttled offline-cache writes; evict-on-quota
- [x] Tests: `test_sentiment_audit_dedup.py`, `test_training_panel_vectorized.py`, additions to `test_train_lgbm.py`,
      `client.test.ts`, `offlineCache.test.ts`; fixtures that seeded identical docs fixed
- [x] Docs (known issues: sentiment duplicates, PIT fundamentals guard, architecture ×4, setting help, regenerated settings docs)
- [x] Browser check against the live backend (dedupe: 3 calls → 1 request)
- [x] `make local-ci` table in the PR (all 11 steps PASS)
- [ ] Operator: run `scripts/dedupe_sentiment_audit.py --apply` (daemon stopped, DB backed up)
