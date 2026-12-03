# FMP PR 7: news batch refresh before the first per-symbol reader

## Problem
Live 13:08 ET cycle (2026-12-01): `news/stock` 108 requests / 330 KB = 7 batched + 101 single-symbol. The singles
ran 13:14:43 to 13:15:4x; the batch (13:15:46) logged `skipped {'recent': 101}`.

## Root cause
`signals/news_catalyst.py::NewsCatalystSignal.pre_compute` ran `_run_multi_source_ingestion` before
`_score_via_provider` (whose `_prefetch_company_headlines` is the batch). Ingestion ->
`CompositeSentimentSource.fetch_and_archive` -> `data/sentiment_sources.py::FMPNewsSource.fetch_range` ->
`FMPNewsStore.ensure_fresh`: one request per warm symbol, which made it "recent" (< 300 s) for the batch.

## Change (runtime, "everything else" tier: PR, quick gate)
1. `pre_compute`: call new `_prefetch_for_cycle(symbols)` before `_run_multi_source_ingestion`. It gates like the
   reader (`FMP_NEWS_ENABLED`, `FMP_API_KEY`), calls `_prefetch_company_headlines(symbols, NEWS_LOOKBACK_DAYS, now)`
   and sets `_headlines_prefetched`.
2. `_score_via_provider`: skip its prefetch when `_headlines_prefetched` (a direct call still prefetches).
3. No change to `FMPNewsStore`, scoring, sentiment, settings or defaults.

## Not changed / disclosed
- Sentiment logic and sources untouched (operator); no FMP sentiment added.
- No cycle deadline is passed to `refresh_batch` (PR 5 did not either); bounded by `FMP_NEWS_MAX_PAGES`.
- Synthetic-data gate: the news store is the real-vendor cache the existing prefetch already wrote; unchanged.
- Defaults changed: none.

## Tests
`tests/test_fmp_pr7_news_batch_first.py` (fake PR 5 merged stream, real `FMPNewsSource` as the ingestion reader).

## Documentation step
`docs/FMP_INTEGRATION.md` new section 20; `docs/architecture/testing.md` row. `CLAUDE.md`/`AGENTS.md` unchanged
(no rule, command or top-level fact changed).

## Verification
Targeted tests (new file, fmp_news_store, pr5, news_catalyst*, sentiment_sources, pilots_news_catalyst), then
`scripts/local_ci.py --profile quick`. After deploy: `fmp-usage-measure` on the first warm cycle.
