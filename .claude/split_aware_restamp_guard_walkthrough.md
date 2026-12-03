# Split-aware restamp guard: walkthrough (batch review 17 br009)

## What changed
- `data/fmp_client.py::splits_calendar(from, to)`: `/splits-calendar` through `_fmp_get` (shared throttle, ledger, plan latch).
- `data/split_calendar.py`: `splits_between(symbol, start, end, allow_fetch)` returns ex-dates or None (unknown). One fetch per ET
  date for `[today - W, today]`, `W = max(ceil(FUNDAMENTALS_STATIC_TTL_SECONDS / 86400), FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS) + 3`
  (7 days at the defaults). Memory plus disk, single-flight lock, 900 s failure memo, out-of-plan latch, 4000-row cap -> unknown.
- `data/split_basis.py::check_price_basis`: the one rule (no_price, move_too_far at 25%, split_in_window, splits_unknown_fall at 5%,
  restamped). Both module constants (`_RESTAMP_MAX_MOVE`, `_RATIOS_RESCALE_MAX_MOVE`) are gone; the 25% value moved here.
- Live path (`data/market_data.py`): ratios rows also carry `_stockpyQuoteAt`; `_ratios_basis_check` replaces
  `_ratios_stamp_moved_too_far` (allow_fetch=True); a suspect basis refetches, and if the refetch fails the price ratios and the
  per-share TTM fields (`netIncomePerShareTTM`, `bookValuePerShareTTM`, `dividendPerShareTTM`) are dropped.
- Fill path (`data/fundamentals_fallback.py`): `_prepare_info` uses the same rule with allow_fetch=False (never calls a vendor).
- `tests/_process_global_caches.py`: `data.split_calendar:_STATE` is RESETTABLE (the registry route, not conftest.py).

## Deviations from the plan, and why
- Disk path: `_fund_disk_dir().parent / "fmp_splits_calendar.json"`. In production this is exactly
  `LOCAL_DATA_ROOT/cache/fmp_splits_calendar.json`, but it follows the root conftest's per-test redirect of the fundamentals disk
  directory. `LOCAL_DATA_ROOT` itself is one session-wide temp dir, so a path read from it leaked a stored calendar between tests
  (seen as 8 failures before the change).
- `_refresh_cached_ratios(ratios, quote, check=None)`: `check` is optional; without it only the price-move bound applies
  (`split_basis.price_factor`), so the unit tests that call it directly keep working.
- `dividendPerShareTTM` is dropped when present, as the plan lists it, but `map_fundamentals` reads only `netIncomePerShareTTM` and
  `bookValuePerShareTTM` (verified); the third key is a harmless sibling.
- The settings names in the plan exist as written; no setting was added or changed.

## Verification
- Fail-before (the two source files restored from origin/main, new tests kept): 8 failed, 39 passed in the two existing files.
  Failing: `test_rescale_bound_unit` (new API), and the new behavior tests `test_br009_a_5_4_split_in_the_window_refetches_instead_of_rescaling`,
  `..._split_in_the_window_with_the_refetch_failing_drops_price_and_per_share_fields`, `..._unknown_calendar_refetches_on_a_ten_percent_fall`,
  `..._calendar_is_fetched_once_per_et_day_across_symbols_and_cycles`, and in the fill file `test_br009_5_4_split_since_the_copy_was_priced_is_dropped`,
  `test_br009_unknown_calendar_drops_a_fall_but_restamps_a_rise`, `test_br009_the_fill_never_fetches_the_calendar`.
  The cases that pass on main are the guards the plan marks as such: a known-empty calendar still rescales a 20% fall, an ex-date
  before the stamp is ignored, an unknown calendar rescales a rise. `tests/test_split_basis.py` and `tests/test_split_calendar.py`
  test modules that do not exist on main (they cannot import there).
- Targeted run and the local_ci tables are in the PR.

## Operator notes
- CBSH 21:20 stock dividend (ex 2026-12-01) is in the splits-calendar probe of 2026-12-03 (48 rows for 11-26..12-03).
- Deploy needs a daemon restart. After deploy, confirm the new call with the `fmp-usage-measure` skill (expect one
  `splits-calendar` request, about 5 KB, per ET day).
