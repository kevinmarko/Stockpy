# FMP ledger `elapsed_ms`: task tracker

- [x] schema + REAL migration + `record(elapsed_ms=)` with NULL for unmeasured
- [x] stopwatch in `_fmp_get` (response and transport error), import-bound
- [x] report section in `cycle_usage.py` + smoke run on a scratch HOME
- [x] tests: 9 new ledger tests fail on main, pass here; 3 report tests
- [x] FMP/market-data/ledger families: 2503 passed
- [x] docs: FMP_INTEGRATION.md, fmp-usage-measure SKILL.md
- [ ] `local_ci --profile quick`, PR, merge, deploy
- [ ] first measured cycle: read `/quote` p50/p90 for the pricing pass
