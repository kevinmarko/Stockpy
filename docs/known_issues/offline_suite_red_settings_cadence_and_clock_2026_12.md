# Offline suite red on `main`: two clock-fragile bar tests (2026-12)

**Status: fixed (2026-12-02).** `make ci` was red on `origin/main` with four failures, none from an
open PR. Failures 1 and 2 were fixed first, independently, by #1625
(`nightly_2026_12_01_red_run.md`); this write-up records their causes for completeness, and the
fixes for 3 and 4, which #1625 did not touch. One product change (a one-function clock fix, no
behaviour change on an ET host); everything else is test.

| # | Test | Cause | Code or test? |
|---|---|---|---|
| 1 | `tests/test_gui_env_io.py::test_every_settings_field_is_classified` | #1613 and #1615 added four settings and never classified them in `shared/env_io.py` | classification (fixed in #1625) |
| 2 | `tests/test_bar_store_scale_check_backfill.py::TestCleanHistory::test_partial_bar_refresh_also_runs_the_deep_check` | #1613's 180-minute in-progress-bar refresh window | test, stale pin (fixed in #1625) |
| 3 | `tests/test_fundamentals_bottlenecks_2026_11_24.py::TestStoredBarBeta::test_stored_bar_beta_equals_network_beta_on_same_data` | stored and network beta windows counted back from two different dates | code (one function) |
| 4 | `tests/test_historical_store_integrity_fixes.py::TestLookbackWindowUnits::test_db_failure_fallback_is_trimmed_to_the_read_window` | fixture vendor served holidays and ended on the host's date, not ET's | test |

## 1. Four settings missing from `shared/env_io.py` (fixed in #1625)

`ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY` (#1615), `BARS_INTRADAY_REFRESH_MINUTES`,
`YAHOO_RSS_MIN_REFETCH_HOURS` and `YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE` (#1613). #1613's operator
notes said the three keys "are not in `ALLOWED_KEYS`; set them through `.env`", but
`test_every_settings_field_is_classified` requires every field in exactly one of `ALLOWED_KEYS`,
`SECRET_KEYS` or `EXCLUDED_FROM_GUI`, and `EXCLUDED_FROM_GUI` is reserved for filesystem paths.

All four are non-secret tunables, so all four belong in `ALLOWED_KEYS` (#1625 put them there). None is in
`DANGEROUS_KEYS`: the three cadence knobs only throttle downloads, and
`ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY` fails open to live quotes (`False` only means more of them;
a name nobody holds cannot become an order either way). The census and liveness files are not
regenerated in a PR: since 2026-11-25 the nightly job owns them.

## 2. `test_partial_bar_refresh_also_runs_the_deep_check`: the test, not the code (fixed in #1625)

The test seeds an in-progress bar at 11:00 ET and reads at 13:00 ET, 120 minutes later. #1613
serves an in-progress bar younger than `BARS_INTRADAY_REFRESH_MINUTES` (default 180) from the
DB, so no refresh was due, no fetch happened and `vendor.calls == []`. The test file was not
updated when `TestInProgressBarRefresh` was. #1625 sets the window to 0 in this test, as that
class does, so the test keeps pinning that a refresh carries the deep check.

## 3 and 4. Two clocks inside the bar store

The container is UTC. From 00:00 to 05:00 UTC the host's local date is a day ahead of
New York's. Two tests failed in that window and passed with `TZ=America/New_York`:

* **Test 3 (code).** `FMPProvider._fetch_daily_returns` windows from the ET date
  (`_et_today() - 806 d`). The stored leg reads through `HistoricalStore._read_from_db`, whose
  cutoff `_bars_lookback_cutoff` counted back from the host's naive local date. Its docstring
  promises "the SAME calendar window"; on a UTC host the stored window started a day later,
  dropped the first return and moved beta (-0.0180 against -0.0136 in the fixture).
  `_bar_count_for_calendar_window` already mixed the two (an ET end, a local-date start).
  `_bars_lookback_cutoff` now counts back from `_now_et().date()`, the store's clock seam.
  Identical on an ET host (the Mac). The two other naive `pd.Timestamp.now()` cutoffs in the
  file (`get_macro`, `get_news_sentiment_history`) are series reads, not bar windows, and are
  unchanged.
* **Test 4 (test).** The fixture vendor served every weekday, holidays included, and ended on
  the host's date. The request is sessions + 2 bars, so a vendor with holiday rows runs out of
  margin once the 100-day window holds three holidays, which was due even without any
  timezone problem. A scan of `_bar_count_for_calendar_window` against `pd.bdate_range` over the
  weekdays from 2026-11-02 to 2027-12-31 finds the weekday vendor short on 155 of 305, in two
  stretches (2027-01-01 to 2027-04-28 and 2027-06-18 to 2027-09-24), on an ET host. It passed in
  December 2026 only because the window held exactly two holidays (Labor Day, Thanksgiving). The vendor is now the
  NYSE-session `_SessionVendor` (moved to `tests/test_historical_store_integrity_fixes.py`,
  re-imported by the scale-check tests) ending on `_now_et().date()`.

`_FakeStore.read_stored_bars` in test 3 had its own copy of the naive cutoff, which is why the
mismatch survived: it now calls `hs._bars_lookback_cutoff`.

Regression test:
`TestLookbackWindowUnits::test_cutoff_is_measured_from_the_et_date_not_the_host_clock`
(pins `_now_et` at 20:16 ET, when the UTC date is already tomorrow; red before the fix).

## Verification

Tests 3 and 4 alone, then the touched files with `TZ=UTC` and `TZ=America/New_York`, then
`make ci` (see the PR for the result).
