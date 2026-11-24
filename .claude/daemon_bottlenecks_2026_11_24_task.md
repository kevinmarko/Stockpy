# Daemon bottlenecks 2026-11-24: task tracker

## Wave 1 (`sentiment-ingest-bottlenecks`, #1342)
- [x] Agent A: GDELT high-water mark, newest-first windows, deadline-aware retries, timeout, breaker probation, sector-heat cache
- [x] Agent B: incremental FMP headline cache, batched FinBERT read, pytrends cooldown, Wikipedia 404 negative cache
- [x] Register caches in `tests/_process_global_caches.py` and the root conftest reset list
- [x] Targeted tests (829 passed) and regenerated settings census/liveness
- [x] Docs: new known-issues doc, correction, data-layer.md
- [x] `make local-ci`, then PR and merge
- [x] Live check: two daemon cycles (run_pipeline 164 s → 157 s cold / 102 s warm)

## Wave 2 (`daemon-api-bottlenecks`)
- [x] C: forecasting phase timers, `cycle_bars` for `update_actuals` (ledger batch built, not wired after review)
- [x] D: fundamentals beta from stored bars, TTL jitter, static TTL
- [x] E: API `to_thread` calls, retrospective prefetch, API bar cache, observability/snapshot caches
- [x] Review round: 3 reviewers (bottlenecks, bugs/maths, wiring) over Wave 1 + Wave 2
- [x] Fixes: GDELT fetch-coverage table, headline cap + jitter, beta coverage/NaN, batch removed, explicit store-tagged `cycle_bars`, settings bounds/domains, partial-bar/invalidation/single-flight
- [x] Docs: known-issues Wave 2 + review sections, data-layer.md, signal-engines.md
- [x] Review follow-ups fixed: fmp_news coverage, observability cache entries + single-flight, parallel retrospective prefetch, off-loop sync writes
- [ ] `make local-ci`, PR, merge
- [ ] Live check after merge (phase line, step timings, `/observability/summary`, sentiment endpoint)
