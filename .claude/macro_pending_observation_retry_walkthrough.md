# Macro pending-observation retry: walkthrough

## How the macro cache works
`macro_history` stores one row per (date, series). A top-up writes every date FRED returns for any
series, so a series that hasn't posted that date yet gets a NULL row. `_read_macro_series` drops NULLs,
so callers just see a shorter series. Refresh is decided per call by the age of `MAX(fetched_at)`.

## What went wrong
At 05:01 ET Monday, FRED had Friday's `T10Y2Y` but not Friday's `VIXCLS`/`BAMLH0A0HYM2`. The cache was
then "fresh" for 24 h, so the HMM (which inner-joins VIX, the curve and the HY spread) ended on Thursday.

## The change
`get_macro()` asks one cheap question when the cache is fresh but over an hour old:
"is this series' newest row NULL while it had a real value within the last 5 days?"
```sql
SELECT MAX(date), MAX(CASE WHEN value IS NOT NULL THEN date END)
FROM macro_history WHERE series_id = ?
```
If yes, it tops up. The gap limit is what keeps monthly series (one value a month, trailing NULLs every
day) from re-fetching hourly forever.

## Verification
- `pytest tests/test_historical_store_macro_pending_retry.py` (11 pass) and the historical-store,
  macro-engine and HMM suites.
- Mutations: disabling the retry or widening the gap each fail the expected tests.
- Live check after deploy: the log shows "retrying the top-up", and once FRED posts,
  `hmm_regime_calibration.json` shows `as_of` 2026-11-20.
