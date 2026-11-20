# Bar store: adjustment drift, frozen partial bars, federal calendar, silent staleness (2026-11)

**Status:** Fixed and live (PR #1185, follow-ups #1187 and #1189, all merged 2026-11-18; running since the 2026-11-19 13:21 ET daemon restart). Rows already in `price_bars`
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
7 of its 13 tests fail without the fix). Two items it left open were closed in the follow-up PR #1187
(below); the third was confirmed and fixed in PR #1189 (see "Follow-up (PR #1189)" at the end).

## Follow-up (2026-11-18, PR #1187)
- **An after-close mid-session bar is disclosed, not hidden.** When the last bar a frame serves from the
  DB was stored before its session's 16:30 ET cutoff and the clock is now past that cutoff (its refresh
  failed, or a readonly store never refreshes), `get_bars` sets
  `df.attrs[PARTIAL_BAR_ATTR]` (`"partial_last_bar_date"`) and logs a WARNING. It is *not* stale, so an
  after-close cycle whose refreshes all fail still runs (the reason the review round pinned "not stale",
  `test_failed_refresh_of_an_in_progress_bar_is_not_stale[17]`, which still passes). `AsyncDataFetchStep`
  records such symbols in `universe_funnel["partial_last_bars"]` and `context_extras["data_fetch_partial_bars"]`,
  and does not stamp the data-freshness marker, so the next interval cycle re-pulls and the store can replace
  the snapshot with the final bar. Intraday the in-progress bar is expected and not marked.
  Tests: `tests/test_bar_store_partial_bar_disclosure.py`.
- **Old splices are repaired automatically, once per symbol.** A new table,
  `price_bars_scale_check(symbol, version, checked_at)`, records which symbols' whole stored history has been
  compared with the vendor's current scale (`_SCALE_CHECK_VERSION = 1`). The first write-mode top-up of an
  unrecorded symbol makes its one provider call cover the whole stored span (`_scale_check_bars`: the NYSE
  sessions since its first stored bar plus 5, at least `BARS_BACKFILL_DAYS`), runs the same drift comparison
  over all of it, and on a breach replaces the symbol's rows with that frame (no second fetch). A failed fetch
  or write keeps the rows and records nothing, so it retries next time; readonly stores never check; a cold
  start records the check. Bump `_SCALE_CHECK_VERSION` to re-check every symbol after a future convention
  change. `scripts/repair_price_bars_adjustment.py` stays for forcing a repair immediately.
  Tests: `tests/test_bar_store_scale_check_backfill.py`.
- **A drift re-backfill keeps long histories.** It replaces all of a symbol's rows, and it used to fetch one
  `BARS_BACKFILL_DAYS` window, so a new split cut a history that had grown past ~504 bars back to that
  window (several readers use 750+ calendar days). It is now sized with `_scale_check_bars` too.

**On the first cycles after the daemon restarts:** every existing symbol makes one larger bars fetch on its
next top-up (one call per symbol, as before). Histories stored before the #1185 drift check never picked up
dividend re-adjustments, so many dividend payers log the one-time "deep scale check found a pre-existing
splice" WARNING and are re-written on the vendor's current scale; their indicators and scores move to the
correct values.

## Follow-up (2026-11-18, PR #1189): a failed latest-date lookup read as a cold start
**Confirmed.** `HistoricalStore.latest_bar_date` swallows any DB error and returns `None`, the same `None`
as "no stored rows", and `_get_bars_db_path` used it to choose the cold-start branch. A single transient
error (`sqlite3.OperationalError: database is locked`, injected on the `SELECT MAX(date)` only) therefore:
upserted `BARS_BACKFILL_DAYS` bars over the symbol's existing history with no drift check, so after a
vendor re-adjustment (a 4:1 split in the reproduction) the stored history carried a -75% one-day "return";
and recorded the one-time deep scale check (PR #1187) as done, so that splice would never be repaired.

**Fix.** `_latest_bar_date_strict` runs the same query but raises on a DB error; `None` means only "no
rows". `_get_bars_db_path` uses it, and a failed lookup raises into `get_bars`' existing DB-error fallback:
a WARNING and a live fetch trimmed to the read window, never written. Nothing is upserted and no
scale-check row is recorded; the next call after the error clears runs normally (the deep check repairs
anything pending). `latest_bar_date` keeps its never-raises contract (its only production caller was this
one). A genuine cold start is unchanged.

**Behavior change:** if the lookup fails AND the provider fails, the caller gets the documented
total-failure result (an empty frame) instead of stored rows that carried no stale marker although
sessions could be missing (the latest date could not be read, so staleness could not be judged).

Tests: `tests/test_bar_store_latest_bar_date_lookup_error.py` (10; 5 fail without the fix).

