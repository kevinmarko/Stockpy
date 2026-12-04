# FMP quote pair workers: task tracker

- [x] `attributed_to` + `caller_label` override (`data/fmp_usage.py`)
- [x] Two-worker `_quotes_one_by_one` (`data/market_data.py`)
- [x] Tests (6 new), each behavior test fails on main
- [x] Targeted tests: 1882 passed
- [x] Docs: FMP_INTEGRATION.md §26
- [ ] `local_ci --profile quick`
- [ ] PR, merge pinned to the tested sha, deploy after a cycle ends
- [ ] Measure the next cycle's post phase (expect ~23 s vs 38.9 s) and ledger labels
