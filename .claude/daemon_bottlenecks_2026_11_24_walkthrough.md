# Daemon bottlenecks 2026-11-24: walkthrough

## Wave 1: sentiment ingest

Two agents worked in parallel on separate files. The orchestrating session reviewed both diffs,
registered the new caches and wrote the docs.

- **`data/sentiment_sources.py`**
  - `CompositeSentimentSource` looks up the high-water marks once per cycle, through
    `_get_high_water_marks` and `_since_for_source`.
  - `GDELTSource.fetch` walks windows newest-first.
  - `_gdelt_throttle` and `_gdelt_get` accept `deadline` and raise `GDELTDeadlineReached`.
  - New `_gdelt_request_timeout()`.
  - The breaker is on probation after a cooldown (`_gdelt_consecutive_successes`).
  - The sector-heat memo (`_sector_heat_cache`, `reset_sector_heat_cache`).
- **`data/historical_store.py`**: `get_sentiment_high_water_marks()` (one grouped
  `MAX(julianday(as_of))` query, because the stored isoformat offsets differ) and
  `get_finbert_scores(hashes)`.
- **`signals/news_catalyst.py`**: `_fetch_company_headlines_fmp` is incremental (`_HEADLINE_CACHE`,
  `reset_headline_cache`), and `score_headlines` uses the batched FinBERT read.
- **`data/attention_sources.py`**: the pytrends cooldown, and the Wikipedia 404 negative cache inside
  `reset_attention_caches()`.
- **`settings.py`**: five new settings, all on. The table is in
  `docs/known_issues/daemon_cycle_bottleneck_review_2026_11_24.md`.
- **Tests**: `tests/test_sentiment_ingest_bottlenecks_2026_11_24.py` (31 tests) and
  `tests/test_news_attention_bottlenecks_2026_11_24.py` (19 tests).
  - `test_attention_sources.py::test_failures_are_not_cached` now uses HTTP 500, because a 404 is
    cached on purpose.
  - The caches are registered in `tests/_process_global_caches.py`, and the conftest reset list adds
    `reset_headline_cache` and `reset_sector_heat_cache`.
