# Implementation plan: keep finished symbols when a data fetch times out

**Problem.** On 2026-11-16, the 13:29 ET daemon cycle's fundamentals and technical batch
fetches both hit `DATA_FETCH_TASK_TIMEOUT_SECONDS`. `fetch_all_data_async` discarded each
whole batch, so the empty price map tripped the `MockDataEngine` fallback and the whole
37-symbol cycle went synthetic.

**Approach (opt-in, default off per the default-value policy):**
1. `data/partial_results.py::PartialResults`, a thread-safe sink with `put` and a
   copy-on-`snapshot`.
2. Add an optional `sink` keyword to `DataEngine.fetch_fundamentals_raw`,
   `fetch_technical_raw`, `fetch_technical_raw_cached` and `HistoricalStore.get_bars_bulk`.
   Each records a symbol as it finishes. Return values are unchanged.
3. `fetch_all_data_async`: when `DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT` is on, pass sinks only
   to fetchers that accept them. On a `TimeoutError`, keep the snapshot:
   - technical bars only at or above `DATA_FETCH_PARTIAL_MIN_COVERAGE` (0.8);
   - fundamentals whenever any finished.
   A non-timeout exception never salvages.
4. Settings: two new fields plus `.env.example` entries; regenerate liveness and census.
5. Docs: `docs/architecture/orchestration-entrypoints.md`, `docs/architecture/testing.md`,
   a new `docs/known_issues/data_fetch_timeout_discarded_finished_symbols_2026_11_16.md`
   and its README index entry.
6. Tests: `tests/test_partial_fetch_on_timeout.py`.

**Feature freeze.** This is a bug fix to existing fetch resilience. The operator approved it
in session on 2026-11-16 ("lets fix those").
