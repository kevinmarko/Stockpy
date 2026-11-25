# Macro pending-observation retry: implementation plan

## Problem (found 2026-11-23)
The HMM regime model's `hmm_data_as_of` stayed on Thursday 2026-11-19 all of Monday 11-23.
- The 05:01 ET `get_macro()` top-up stored Friday 11-20 for every series, but `VIXCLS` and
  `BAMLH0A0HYM2` were still NULL: FRED posts those a business day late. `T10Y2Y` already had a value.
- With the live `MACRO_REFRESH_HOURS=24` the cache counted as fresh, so nothing re-fetched until the
  next morning. The HMM inner-joins its features, so its newest complete row stayed on Thursday.

## Fix
`data/historical_store.py::HistoricalStore.get_macro()`: inside the "fresh cache" branch, if the last
fetch is at least `_MACRO_PENDING_RETRY_HOURS` (1 h) old and the series is *pending* (newest row NULL,
last real value at most `_MACRO_PENDING_MAX_GAP_DAYS` (5) calendar days before it), top up anyway.
- Monthly series (UNRATE) and long-dead series never qualify: their last real value is weeks back.
- A failed hint read returns None, so the normal window applies (CONSTRAINT #6).
- The retry restamps `fetched_at`, so it runs at most hourly while the value is still missing.
- Module constants, not settings (no census change).

## Tests
`tests/test_historical_store_macro_pending_retry.py` (11 tests): the production week, the hour limit,
repeated retries, complete caches, already-posted series, monthly series, long gaps, a weekend+holiday
gap, all-NULL/missing series, a failing hint read.

## Docs
`docs/architecture/data-layer.md` (`get_macro` entry). No CLAUDE.md change.

## Default behavior change
Yes, small: the daemon now re-queries FRED about hourly while a daily series' newest value is unposted.
No trading rule changes; the HMM simply sees Friday's data the same day it is published.
