# Walkthrough: FMP PR 1b, `price_bars` stores primary-source frames only

Plan: `.claude/fmp_bar_store_usage_ledger_implementation_plan.md` (revision 3 plus binding revision 3a), §1 and B1/B2.
Detail and operator steps: `docs/known_issues/price_bars_unmarked_fallback_frames_2026_12.md`.

## What changed

1. **The chain records which vendor served each bar frame.**
   - `CompositeProvider`'s FMP bars chain stamps every frame with `attrs["bars_primary"]` (`"fmp"`).
   - A frame a fallback served also gets `attrs["primary_skip"]`, which says why FMP was passed over:
     - `no_data`: FMP answered a literal `[]`; it is raised as the new `EmptyBarsPayload`.
     - `value_refused`: the request hit a latched `dead_param_value` skip.
     - `outage`, `frozen` or `error`.
2. **`HistoricalStore` stores a non-primary frame only for `no_data` or `value_refused`.** In both cases FMP has nothing for the symbol, so there is no FMP history for the fallback rows to be mixed into.
   - Any other non-primary frame is served for that call and never written, just like a substituted frame.
   - The check runs before the drift check.
   - `_rebackfill_bars` refuses such frames, and `_write_bars` raises on them as a backstop.
3. **An unstored fallback frame is re-served from an in-process 55-minute cache per `(symbol, lookback_days)`.** During an outage, each symbol then costs one Yahoo window per hourly cycle. The cache is registered as RESETTABLE for tests.
4. **`scripts/reset_price_bars_scale_check_after_fmp_outage.py`** (dry run by default) clears `price_bars_scale_check` rows, never bars, for symbols written since the outage start.
   - Default start: `2026-11-30T12:45Z`. The first FMP HTTP 429 in the Mac's `investyo.log` is at 07:45:14 ET.
   - Each symbol's next top-up then re-runs the whole-span comparison against FMP, which repairs rows the outage filled from yfinance.
   - The script prints the count and the byte cost, and refuses `--apply` over the 500 MB/day cap unless `--allow-over-cap` is given.

## Coordinator review notes (2026-12-01)

- Checked the skip classification against B2(1). A first, not-yet-latched value refusal counts as `error`, not storable, which is the conservative choice.
- The agent left the outage start at the plan's 19:00Z because it had no log. The Mac log shows the first 429 at 12:45Z, so the default now uses that time. An earlier start only selects more symbols.

## Defaults changed

- Non-primary bar frames are served but never stored, unless FMP has no data for the symbol.
- Unstored fallback frames are cached for 55 minutes.
- No settings added.
