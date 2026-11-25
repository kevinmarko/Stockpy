# Review perf + bug fixes (2026-11-23) — walkthrough

Source: a high-effort review of the live daemon, run against the operator's 2026-11-23 05:00 ET
cycle log (6 min 21 s for 36 symbols on a cold process: data 124 s, strategy 182 s, execution
15 s). The nine findings and what changed for each:

1. `data/fmp_client.py::grades_summary` → `grades-consensus` (probed live; `grades-summary` 404s).
   Doc and log wording updated in `data/fmp_feeds_company.py` and `data/analyst_revisions.py`.
   Test: `tests/test_fmp_feeds_company.py::test_grades_summary_calls_the_grades_consensus_endpoint`.
2. `data/historical_store.py`: today counts as an elapsed session only from 09:30 ET.
   Test: `tests/test_historical_store.py::...::test_pre_open_monday_does_not_refetch_fridays_bars`.
   Two tests that pinned "top-up due all day" now expect no attempt before the open.
3. `data/sentiment_sources.py`: FMPNewsSource `from` is clamped to `NEWS_LOOKBACK_DAYS`; GDELT
   windows start no earlier than 90 days back. Tests in `test_fmp_news.py` and
   `test_sentiment_sources.py`.
4. `data/market_data.py`: on-disk JSON fundamentals cache under
   `LOCAL_DATA_ROOT/cache/fundamentals`, same TTL, positive results only; cleared by
   `clear_fundamentals_cache()`. Test: `tests/test_market_data_fundamentals_disk_cache.py`.
   Root `conftest.py` redirects the directory per test.
5. `signals/news_catalyst.py`: multi-source ingestion on up to 4 threads; FinBERT load and
   inference under `_FINBERT_LOCK`; composite counters under `_state_lock`.
6. `desktop/daemon_runtime.py::_start_finbert_preload` plus a local-snapshot FinBERT load.
7. `data/attention_sources.py`: no inline 429 retries; the first 429 opens the cooldown.
8. `HistoricalStore`: schema ensured once per process per DB file; engine shared per URL;
   `reset_schema_ensure_cache()` (root conftest calls it per test).
9. Unknown `SENTIMENT_SOURCES` names warn once per process and list the valid ones.

Defaults changed (paper/data behavior, no real-money switch): grades now populate `grade_score`;
pre-open cycles skip bar top-ups; FMP news ingestion uses the 60-day window; Wikimedia 429s skip
instead of sleeping; fundamentals survive a restart from disk.

Operator-only follow-ups (`.env`, agents can't write it): lower
`SENTIMENT_INGESTION_LOOKBACK_DAYS` from 400, and remove `reddit` from `SENTIMENT_SOURCES`.
