# Task: keep finished symbols when a data fetch times out

- [x] `PartialResults` sink
- [x] `sink` keyword on the four batch fetchers
- [x] Timeout salvage with a coverage floor in `fetch_all_data_async`
- [x] Settings `DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT` (default False) and `DATA_FETCH_PARTIAL_MIN_COVERAGE` (0.8), `.env.example`, census and liveness regenerated
- [x] Tests (14 new; the related suites pass)
- [x] Docs (architecture, testing index, known issue)
- [x] Review follow-ups: required symbols (benchmarks and held), partial-cycle marking, no freshness stamp
- [ ] `make local-ci`
