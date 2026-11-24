# Daemon bottlenecks 2026-11-24: task tracker

## Wave 1 (`sentiment-ingest-bottlenecks`)
- [x] Agent A: GDELT high-water mark, newest-first windows, deadline-aware retries, timeout, breaker probation, sector-heat cache
- [x] Agent B: incremental FMP headline cache, batched FinBERT read, pytrends cooldown, Wikipedia 404 negative cache
- [x] Register caches in `tests/_process_global_caches.py` and the root conftest reset list
- [x] Targeted tests (829 passed) and regenerated settings census/liveness
- [x] Docs: new known-issues doc, correction, data-layer.md
- [ ] `make local-ci`, then PR and merge
- [ ] Live check: two daemon cycles versus the 11-23 baseline

## Wave 2 (`daemon-api-bottlenecks`)
- [ ] C: forecasting timers, batched ledger commits, pass `bars=` to `update_actuals`
- [ ] D: fundamentals beta from stored bars, TTL jitter, static TTL
- [ ] E: API `to_thread` calls, retrospective prefetch, observability/snapshot caches
