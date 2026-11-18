# Bar store: adjustment drift, frozen partial bars, federal calendar, silent staleness (2026-11)

**Status:** Fixed in code (2026-11-18, PR #1185). Needs a daemon restart. Rows already in `price_bars`
are repaired as each symbol's next top-up runs. A symbol whose stored history disagrees with the
vendor's on overlapping dates gets one full re-backfill.

## Symptoms (each reproduced against the real `HistoricalStore` with a scratch DB and a fake provider)
| Case | Before | After |
|---|---|---|
| 4:1 split after history was stored | A −75.3% one-day "return" stays in the cache | Drift detected, full re-backfill, no gap |
| Second cycle on the same trading day | Zero provider calls; today's bar frozen at the first intraday snapshot | The last bar is re-fetched until a post-close copy is stored |
| Veterans Day 2026-11-11 (NYSE open) | No fetch all day; the newest bar stays on 11-10 | Fetched |
| Vendor outage | 8-day-old bars returned with no flag; counted as a good fetch | Same rows, marked `attrs["stale_last_bar_date"]`; the cycle reports it, and an all-stale cycle writes nothing durable |
| Cold-start backfill | 504 bars stored, 361 read, while the fallback paths returned ~504 | Unchanged 361-row (calendar-day) window everywhere |
| `price_bars.source` | The fundamentals provider's name | The provider that served the bars |

## Root causes
- **Incremental top-up on adjusted prices.** Vendors rescale *all* earlier prices on a split or
  ex-dividend date. The store only upserted the last `max(Δdays+5, 7)` bars over history stored at
  fetch time, so old rows stayed on the old scale. Splits produced large false returns; each
  ex-dividend date produced a small permanent step of about D/P.
- **`max_date == today` meant "up to date".** That was true even when today's row was an in-progress
  bar stored at 9:3x ET.
- **`pandas.tseries.holiday.USFederalHolidayCalendar` is not the NYSE calendar.** It includes
  Columbus Day and Veterans Day, when the NYSE is open, and omits Good Friday, when it is closed.
  `execution/agentic_preflight.py` already noted this.
- **A failed top-up fell through to `_read_from_db`** with nothing marking the result as old.
- **Unit mismatch.** Providers treat `lookback_days` as a bar count (`.tail(n)`), while
  `_read_from_db` treats it as calendar days. Calendar days is the intended unit (#1183's
  scoring-parity work), so the fix aligns the stray paths to it rather than widening the window.
- **Provenance.** The rows were labelled with `CompositeProvider.source_name`, which names the
  fundamentals source.

## Fix
See the `data/historical_store.py` 2026-11-18 note in `docs/architecture/data-layer.md`. In short:
- **Drift.** A 5e-4 relative and $0.005 absolute mismatch on overlapping final rows triggers a full
  re-backfill in one transaction. A failed re-backfill keeps the old rows and marks them stale.
- **Partial bars.** A last bar stored on its own date before 16:30 ET is re-fetched. The clock seam
  is `_now_et()`. Readonly stores make no refresh call.
- **Calendar.** `holidays.NYSE()`.
- **Staleness.** `STALE_BARS_ATTR` is set when a top-up was due and a *completed* session is still
  missing after it: the provider failed, returned nothing, or (review round) answered with bars but
  none for that session, i.e. a lagging EOD feed, including after a re-backfill. It is set only when a
  *completed* session is missing, so an intraday
  outage does not flag correct data.
- **Window.** One calendar cutoff for every read path.
- **Provenance.** `bars.attrs["source"]`. The repair script now defaults to `--source fmp`; rows
  written before this fix carry their old label.
- **Tests.** `tests/test_historical_store_integrity_fixes.py` (53 tests, each fix mutation-checked).

## Cost and notes
- During market hours each write-mode cycle makes one extra 7-bar fetch per symbol while the last
  bar is partial (`CompositeProvider` has a 300 s in-process cache). Watch the FMP request budget.
- A readonly store whose cache is stale and whose live fetch fails now serves its stored rows,
  marked stale under the write-mode rule (review round). It used to return an empty frame while the
  DB held the history. Its only `get_bars` caller, `pilots/simulation.py`, uses the 252-day history,
  not a current price.
- `pd.concat` and similar operations may drop `attrs`. Read the stale marker before combining frames.

## Review round (2026-11-18, same PR)
Three independent reviewers re-read the diff. Fixed here: a lagging feed is now marked stale, and a
readonly outage serves stored rows (both above; `tests/test_historical_store_review_fixes_2026_11_18.py`,
7 of its 13 tests fail without the fix). Open, for the operator:
- **An intraday snapshot is served unmarked after its session ends** when its post-close refresh
  fails. The bar's date is today, so no completed session is missing and the stale rule does not
  fire, but its close is an intraday price. The existing test
  `test_failed_refresh_of_an_in_progress_bar_is_not_stale[17]` pins this as intended. It is no worse
  than before (that bar used to be frozen for good). Marking it stale would gate an after-close cycle
  whose refreshes all fail.
- **Splices stored before this fix are not repaired**: drift is only checked on the ~7-row top-up
  overlap. A one-time re-backfill (`scripts/repair_price_bars_adjustment.py`) repairs them.
- Unconfirmed: a transient DB read error in `latest_bar_date()` looks like a cold start, whose
  backfill is an upsert without the drift check.

