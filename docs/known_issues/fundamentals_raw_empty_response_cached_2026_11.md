# `get_fundamentals_raw` cached an empty provider response as fresh data (2026-11)

**Status:** Fixed (2026-11-25, branch `bug-sweep-data-layer`). Severity 2 (CONSTRAINT #4 / cache poisoning
in the data layer). Found by the T4 `data/` bug sweep (`.claude/bug_sweep_data_layer_2026_11_findings.md`, D-02).

## What was wrong

`data/historical_store.py::HistoricalStore.get_fundamentals_raw` upserted whatever the provider returned.
On a provider failure that is `{}` (`YahooFundamentalsProvider.get_fundamentals` returns `{}` on error).
The row was written for `(symbol, today)` with `raw_json="{}"` and every typed column NULL. Its sibling
`get_fundamentals()` already refused to cache an empty response; this method did not.

The next call within `max_age_days` parsed `"{}"`, saw a dict, and returned it as a cache hit, so no retry
happened until the TTL expired. The empty row was also now the newest one, so `get_fundamentals()` and the
stored-fundamentals readers (`portfolio_sync._stored_fundamentals_lookup`) saw an all-NaN row in front of
the last good one. The advisory callers (`pipeline/advisory_inputs.py`, `engine/advisory.py`) react to
`{}` with an uncached direct provider call, so they repeated one network fetch per symbol per cycle.

## Fix

- An empty provider response is returned without being upserted (same guard as `get_fundamentals()`).
- A fresh cached row whose `raw_json` decodes to an empty dict is treated as a miss, so rows already
  written by the old code stop being served.

## Regression tests

`tests/test_historical_store.py::TestGetFundamentalsRaw::test_empty_provider_response_is_not_cached` and
`::test_previously_cached_empty_row_is_a_miss` (both fail on the old code).
