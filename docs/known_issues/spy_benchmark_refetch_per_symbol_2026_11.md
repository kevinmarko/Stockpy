# SPY benchmark leg re-fetched per symbol after a failure or on a cold start (2026-11)

**Status:** Fixed (2026-11-25, branch `bug-sweep-data-layer`). Severity 3 (performance: per-symbol loop doing
per-cycle work). Found by the T4 `data/` bug sweep (`.claude/bug_sweep_data_layer_2026_11_findings.md`, D-04).

## What was wrong

`YahooFundamentalsProvider._spy_returns` and `FMPProvider._spy_returns` (`data/market_data.py`) cache the SPY
return series for beta for 6 h. Two gaps:

1. **Failure:** when the fetch failed and no earlier series existed, nothing was recorded, so the next
   symbol's beta fetched SPY again. One Yahoo or FMP outage meant one SPY download (up to ~806 calendar
   days of bars) for every symbol in the fundamentals pass, each paying the request timeout.
2. **Cold start:** the check-then-fetch was unlocked, so the 8-thread fundamentals pool's first callers each
   downloaded SPY.

Both are the §4.E "Hoist Symbol-Independent Work" case: the result is the same for every symbol.

## Fix

A module-level `_SPY_FETCH_LOCK` serializes the fetch (double-checked: callers that waited read the cache).
A failed fetch stamps `_spy_failed_at`, and the benchmark is not retried for
`_SPY_RETRY_AFTER_FAILURE_SECONDS` (300 s). Beta is still NaN while SPY is unavailable (no fabricated value).
Any earlier good series is still served, and `clear_spy_cache()` clears the failure stamp.

## Regression tests

- `tests/test_market_data.py::TestYahooFundamentalsProvider::test_failed_spy_fetch_is_not_repeated_per_symbol`
- `tests/test_market_data.py::TestYahooFundamentalsProvider::test_concurrent_cold_spy_fetch_happens_once`
- `tests/test_fmp_provider.py::TestGetFundamentals::test_failed_spy_fetch_is_not_repeated_per_symbol`

All three fail on the old code.
