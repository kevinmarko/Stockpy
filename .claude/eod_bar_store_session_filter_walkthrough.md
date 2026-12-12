# Walkthrough: eod-bar-store-session-filter

## What changed
- `data/eod_bar_store.py`: `_non_session_dates` (Sat/Sun plus full-day NYSE closures from `holidays.NYSE`;
  weekends only if `holidays` is missing) and `_drop_non_session`. `_parse_payload` drops those dates after the
  unparseable check and logs one WARNING (count, up to 5 dates). `EodBarStore._stored` and `read_wide` filter the
  same dates. No DB rows are deleted.
- New `tests/test_eod_bar_store_non_session_bars.py` (7 tests).
- Docs: `docs/known_issues/fmp_eod_phantom_weekend_bars_2026_12.md` + index line, `docs/FMP_INTEGRATION.md` s14,
  `docs/VALIDATION_STRATEGY_FIX_LOG.md` (note under 2026-12-12).

## Why
Phantom weekend bars in the store gave the union-dated validation frame a NaN SPY row on 2026-12-06, so seven
strategies' windows ended 2026-12-04.

## Test results
New file 7 passed. Targeted set: 331 passed, 2 failed (see below).
Two `tests/test_refresh_validations.py::TestFmpBackedDownloadFunctions` tests
(`test_download_closes_happy_path_multi_ticker`, `test_download_ohlcv_happy_path_column_shape`) use a
fixture whose `pd.bdate_range("2024-01-01")` puts the first bar on New Year's Day, a closed session. The filter
now drops it, so they see 2 bars, not 3. The fixture, not the code, needs a session start date.
