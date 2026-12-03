# Split-aware restamp guard (batch review 17 br009)

Branch `split-aware-restamp-guard`. Lead-session reviewed 2026-12-03.

## Problem
`data/fundamentals_fallback.py:103` `_RESTAMP_MAX_MOVE` (in `_prepare_info` :170-173) and `data/market_data.py:892`
`_RATIOS_RESCALE_MAX_MOVE` (`_refresh_cached_ratios` :1357-1391, `_ratios_stamp_moved_too_far` :1394-1408, caller
`get_fundamentals` :1968-1979) rescale a cached/last-known-good payload's price fields to today's price unless the move
exceeds 25%. A 5:4 split (20%), 6:5, or a 5% stock dividend passes, so P/E, P/B, yield are restamped across a basis change.
Live evidence (FMP splits-calendar probe 2026-12-03, 11-26..12-03): 48 rows, incl. CBSH 21:20 stock-dividend on 12-01.

## Probe facts (FMP splits-calendar, via connector, 2026-12-03)
- `splits-calendar?from=YYYY-MM-DD&to=YYYY-MM-DD` returns a JSON list of
  `{"symbol","date":"YYYY-MM-DD","numerator":int,"denominator":int,"splitType":"stock-split"|"stock-dividend"}`.
- 7-day window: 48 rows (~100 B each, ~5 KB). Includes reverse splits (1:200) and stock dividends (21:20).
- Page cap not observed; treat a response of >= 4000 rows as possibly truncated -> unknown (constant `_ROW_CAP_SUSPECT`).

## Design
1. `data/fmp_client.py`: `splits_calendar(from_date, to_date)` next to `splits` (:1665), via `_fmp_get("splits-calendar", {"from","to"})`
   (shared throttle, ledger, cooldown, plan latch). Test path/params in `tests/test_fmp_client.py`.
2. New `data/split_calendar.py` (data layer, no `execution/` import):
   - `splits_between(symbol, start: date, end: date, *, allow_fetch: bool) -> Optional[list[date]]`: ex-dates (ratio != 1)
     for symbol in [start, end]; None = unknown (no data for the window, fetch refused/failed, or start before window).
   - Fetched once per ET date for [today - W, today], W = max(ceil(settings.FUNDAMENTALS_STATIC_TTL_SECONDS/86400),
     settings.FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS) + 3 (verify both settings names exist; use the real ones).
   - Memory + disk cache `LOCAL_DATA_ROOT/cache/fmp_splits_calendar.json` (et_date, from, to, fetched_at, rows), atomic write
     (temp + os.replace); a disk entry for today's ET date is reused after restart. Resolve the path via settings.LOCAL_DATA_ROOT.
   - Single-flight lock (threading) so concurrent fundamentals workers share one request.
   - Failure memo `_RETRY_SECONDS = 900`; out-of-plan latch -> unknown for the process.
   - Non-list, >= `_ROW_CAP_SUSPECT` rows -> unknown. Bad rows dropped individually (mirror `parse_splits`
     `execution/paper_corporate_actions.py:127`, never guessed).
   - `reset_cache()` called from the root `conftest.py` autouse reset fixture next to `reset_fmp_rate_limiter`
     (that makes this PR touch conftest.py -> FULL local-ci gate required, see Delivery). Alternatively register it in
     `tests/_process_global_caches.py` RESETTABLE if that is the established pattern for new caches (prefer that; check
     `docs/known_issues/module_global_cache_registry_followup_2026_11.md`). Also make the disk path land in the test temp
     LOCAL_DATA_ROOT (it does automatically if read via settings at call time, not import time).
3. New `data/split_basis.py::check_price_basis(symbol, as_of_utc, as_of_price, now_price, *, now_utc, allow_fetch) -> BasisCheck(factor, reason)`;
   the ONE rule both call sites use. `RESCALE_MAX_MOVE = 0.25` moves here (delete both module constants; keep the value).
   Order: no usable price -> `no_price` (factor None); |factor-1| > 0.25 -> `move_too_far`; known ex-date D with
   as_of_et_date < D <= today_et, or D == as_of_et_date when the copy's ET time is before 09:30 -> `split_in_window`;
   calendar unknown and factor < 1 - `UNKNOWN_SPLITS_MAX_FALL` (0.05) -> `splits_unknown_fall`; else `restamped` (factor).
   `as_of_utc is None` (legacy cache entry) -> check the whole window; if unknown, the fall rule applies.
4. Live path `data/market_data.py`: `_stamp_quote_price` also stamps `_stockpyQuoteAt` (epoch via the module's existing clock
   helper); replace `_ratios_stamp_moved_too_far` with `_ratios_basis_check(symbol, ratios, quote)` (allow_fetch=True); any
   reason other than `restamped`/`no_price` -> refetch (existing flow). `_refresh_cached_ratios` takes the check result.
   On a suspect basis whose refetch failed, also None the per-share TTM fields `netIncomePerShareTTM`,
   `bookValuePerShareTTM`, `dividendPerShareTTM` (verify the real key names in map_fundamentals). Pop `_stockpyQuoteAt`
   wherever `_stockpyQuotePrice` is popped (incl. fundamentals_fallback.py:166).
5. Fill path `data/fundamentals_fallback.py`: `_prepare_info(raw, today_close, *, symbol, as_of_utc, now_utc)` calls the helper
   with allow_fetch=False (the salvage path never calls a vendor); factor None -> "dropped" with the existing NaN and
   PER_SHARE_KEYS handling. `last_known_good_fills` passes sym/ts/now.

## Not changed
No setting added/changed. Fixed constants: UNKNOWN_SPLITS_MAX_FALL=0.05, _RETRY_SECONDS=900, _ROW_CAP_SUSPECT, 0.25 kept.
Paper corporate actions' per-symbol /splits untouched (separate task).

## Tests (each new behavior test must FAIL on origin/main; prove by restoring the source files and re-running)
`tests/test_fmp_pr4_ttm_static_cache.py`: 5:4 in window -> ratios refetched (count 2); refetch failing -> price + per-share
fields NaN/None; known-empty calendar + 20% fall -> rescaled (guard, passes on main too); unknown + 10% fall -> refetch,
unknown + 10% rise -> rescaled; ex-date before stamp -> rescaled; calendar fetched once per ET day across 3 symbols x 2 cycles;
update `test_rescale_bound_unit` (:177) to the new API.
`tests/test_fundamentals_first_cycle_fallback.py`: same four cases on `_fill` (:236); fill never fetches the calendar.
New `tests/test_split_calendar.py`: window derivation, disk cache reuse across a fresh module state, single-flight under
threads, failure memo + retry after 900 s (fake clock), out-of-plan -> unknown, malformed rows dropped, row-cap -> unknown.
New `tests/test_split_basis.py` unit tests for each reason incl. pre-09:30 same-day ex-date and reverse split (factor up big -> move_too_far).
Offline: no real network (the root guard enforces it).

## Docs
- `docs/known_issues/batch_review_17_fixes_2026_12.md`: br009 row -> Fixed (helper + calendar, PR), intro/follow-ups text,
  footer `<!-- batch-review: raised=9 fixed=7 open=0 -->`.
- `docs/architecture/data-layer.md` (~:274-283): calendar rule replaces "a move over 25%".
- `docs/FMP_INTEGRATION.md` (~:923): wording + a `splits-calendar` row (1 call per ET day, ~5 KB).
- `docs/FMP_API_USAGE_GUIDE.md` (~:528): now used by the fundamentals guard.
- `docs/architecture/testing.md`: index lines for the new test files.
- `.claude/split_aware_restamp_guard_{implementation_plan,task,walkthrough}.md`.

## Defaults changed
None. Paper behavior: stricter only. Fundamentals price fields are dropped/refetched across a known split or (calendar
unknown) a >5% fall; never a different rescaled number otherwise. FMP: +1 request (~5 KB) per ET day; refetches only on
real splits in the universe, or ~10-25/day while the calendar is unavailable.
