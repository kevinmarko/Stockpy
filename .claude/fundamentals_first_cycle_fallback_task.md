# Fundamentals first-cycle fallback — task tracker

Branch `fundamentals-first-cycle-fallback` (from `origin/main` 0fbb7c00). Plan:
`.claude/fundamentals_first_cycle_fallback_implementation_plan.md`.

- [x] Stale-OK disk reader `data/market_data.py::fund_disk_get_last_known_good`
- [x] Batched history reader `HistoricalStore.latest_live_fundamentals_raw` (skips edgar/audit rows)
- [x] `data/fundamentals_fallback.py`: age rule (ET days), price-key strip, restamp/NaN, tags
- [x] `main_orchestrator`: technical batch settled first; `_fundamentals_last_known_good`; `_salvage_partial(fills=)`
- [x] `AsyncDataFetchStep` disclosure (`data_fetch_fundamentals`, `universe_funnel["fundamentals_fetch"]`)
- [x] `FUNDAMENTALS_STATIC_TTL_SECONDS` 86400 -> 259200; new `FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS` = 4
      (env_io `ALLOWED_KEYS`, settings domain)
- [x] Tests: `tests/test_fundamentals_first_cycle_fallback.py`
- [x] Fail-before on origin/main sources, pass-after
- [x] Docs: known issue + README row, data-layer, orchestration-entrypoints, testing index, FMP_INTEGRATION
- [x] Targeted tests + `scripts/local_ci.py --profile quick`
- [x] Walkthrough
