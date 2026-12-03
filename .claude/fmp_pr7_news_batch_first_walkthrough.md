# FMP PR 7 walkthrough: news batch refresh first

## What was wrong
In a cycle, `NewsCatalystSignal.pre_compute` ran the multi-source sentiment ingestion first. With `fmp_news` enabled
it reads the shared news store per symbol (`signals/news_catalyst.py` `_run_multi_source_ingestion` ->
`data/sentiment_sources.py` `FMPNewsSource.fetch_range` -> `FMPNewsStore.ensure_fresh`), so each warm symbol cost one
`/news/stock` request and became "recent". The batched refresh (`_prefetch_company_headlines`, inside
`_score_via_provider`) then skipped them: 101 singles + 7 batches in the 13:08 ET cycle.

## What changed
- `signals/news_catalyst.py`: new `NewsCatalystSignal._prefetch_for_cycle`, called in `pre_compute` before the
  ingestion; sets `_headlines_prefetched`; `_score_via_provider` skips its own prefetch when set.
- Same gates, same window (`NEWS_LOOKBACK_DAYS`), never raises. Articles scored and sentiment are unchanged.

## Expected effect
A warm cycle sends about `ceil(warm symbols / 25)` batched requests plus per-symbol requests only for
cold/gap/lagging symbols (not measured live yet; re-measure after deploy).

## Verification
See the PR body for the pytest counts and the `local_ci.py` table. New tests: 9; 3 fail on `origin/main` (order,
batch-only requests, batch-first on failure); the other 6 are controls (gates, no double fetch, scores, no raise).
