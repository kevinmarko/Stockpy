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

## Wave 2: forecasting, fundamentals, API servers

Three agents on disjoint files (C forecasting, D fundamentals, E APIs), then one review round with three
read-only reviewers (bottlenecks; bugs and maths; end-to-end wiring) over the merged Wave 1 commit and
the Wave 2 diff, then fixes by two agents plus the orchestrating session.

- **`forecasting_engine.py`**: phase timers (`_phase`, `pop_phase_timings`), `generate_forecast(cycle_bars=)`
  keyword (default None), `ledger_batch()`.
- **`forecasting/forecast_tracker.py`**: `_TimedRLock`, `_write_txn` (rollback under the lock),
  `batch()` (savepoints), `pop_timings()`, `cycle_bars=` on `plan_actuals`/`update_actuals`,
  `_cycle_bars_for_window` (requires `CYCLE_BARS_FROM_STORE_ATTR`).
- **`data_engine.py`**: tags store-served frames with `CYCLE_BARS_FROM_STORE_ATTR`.
- **`pipeline/production_steps.py`**: ForecastingStep passes `cycle_bars=history_df`, logs one
  `Forecasting phases` line; no ledger batch (review finding: lock held through compute, rollback of
  scored actuals).
- **`data/market_data.py`**: stored-bar beta with coverage/staleness/gap checks, `pct_change(fill_method=None)`,
  TTL jitter (0.5, 1.0], `_static_payload` + disk cache, `clear_static_cache`.
- **`shared/api_bar_cache.py`** (new), **`api/metrics_api.py`**, **`api/data_api.py`**,
  **`pilots/retrospective_composer.py`**, **`pilots/observability.py`**, **`pilots/scoring.py`**: see the
  known-issues doc.
- **`data/sentiment_sources.py`** + **`data/historical_store.py`**: `fetch_range` coverage,
  `sentiment_fetch_coverage` table, `_fetch_with_coverage` (review fix for the HWM gaps).
- **`signals/news_catalyst.py`**: headline cap and per-symbol refresh jitter (review fixes).
- **Settings**: `FUNDAMENTALS_STATIC_TTL_SECONDS` (86400, ge=0), `API_BAR_CACHE_TTL_SECONDS` (900).
- **Caches registered**: `shared.api_bar_cache:{_cache,_inflight,_generation}`,
  `pilots.observability:_summary_cache`, `pilots.scoring:_snapshot_cache`.
- **Tests**: `tests/test_forecasting_step_bottlenecks_2026_11_24.py`,
  `tests/test_fundamentals_bottlenecks_2026_11_24.py`, `tests/test_api_bottlenecks_2026_11_24.py`, plus
  extensions to the two Wave 1 files.
