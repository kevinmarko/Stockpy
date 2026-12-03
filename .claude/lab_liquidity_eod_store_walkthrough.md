# Walkthrough: lab liquidity reads the EOD bar store

## What changed
- `execution/paper_liquidity.py`: `_fetch_daily_bars` now tries `price_bars`, then the FMP EOD bar store, then the
  provider. The store tier (`_eod_store_daily_bars`) reads through the store's public offline reader
  (`EodBarStore.read`, `allow_fetch=False`), never `historical_eod_full_range`. It applies only while
  `EOD_BAR_STORE_ENABLED` and `FMP_BARS_ADJUSTMENT == "dividend-adjusted"`, only when the store file already exists
  (opening a store creates it), and only for an `ok` symbol. It reads through `min(end, checked_through)` and both
  stored tiers then share `_servable_window` (>= 11 bars, last bar within 5 calendar days of `end`).
- `data/fmp_client.py`: the empty-follow-up "exhausted history" log is DEBUG when the first row is within 3 business
  days of `from_date`, else WARNING. Requests and returned rows are unchanged.

## How it was verified
- New tests are listed in `docs/architecture/testing.md`. The required case (a lab symbol absent from `price_bars`,
  present in the store, no provider call) and the lookahead perturbation (with a deliberately leaky tier that must
  fail) are in `tests/test_paper_liquidity_eod_store.py`.
- A first draft of the mutation check passed for the wrong reason (it patched the shared window rule, so an empty
  `price_bars` frame counted as a hit and the leaky tier was never reached). It now asserts a tier answered both runs.
- Targeted set (808 tests) includes the single-store AST guard, the offline-network pin, `test_no_missing_call_timeouts`
  and the lab-sleeve tests.

## Findings that change the brief (details: `docs/known_issues/lab_sleeve_fill_day_duration_2026_12.md`)
- The ~1 s/order is `RateWindowPacer(60)` (59 per 61 s): 975 orders ~ 1008 s, measured ~ 1020 s. The liquidity fix saves
  FMP requests, not wall time, until the cap is raised.
- The pre-order 3.5 min is the serial quote loop (~500 calls, 0.25 s throttle floor), by code reading, not profiling.
- 2027-01-04 is estimated at 1,500-1,700 orders: it hits the 1440 s in-step deadline (defers 15-30% an hour), never the
  1800 s timeout. The counts are estimates: live lab state is on the Mac.
