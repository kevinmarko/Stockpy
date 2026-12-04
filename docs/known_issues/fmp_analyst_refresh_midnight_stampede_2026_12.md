# FMP analyst refresh: every symbol turned stale at 00:00 UTC (2026-12-04)

**Status: fixed (2026-12-04, branch `fmp-analyst-refresh-spread`).**

## Symptom

"FMP analyst feed: cycle time budget (120s) reached" fired on the overnight and early-morning
cycles, and each of those cycles spent its whole analyst share (about 40 s) in the analyst feed.

## Live evidence (read from the live `analyst_history`, 2026-12-04)

- `as_of` 2026-12-04: 95 rows, `fetched_at` 00:12 to 09:25 UTC.
- `as_of` 2026-12-03: 276 rows, `fetched_at` 11:24 to 16:13 UTC.

## Root cause

`pipeline/production_steps.py::_apply_fmp_analyst` judged freshness by the hours since MIDNIGHT UTC of
the stored `as_of` DATE against `FMP_ANALYST_REFRESH_HOURS` (24). A row fetched at 16:00 UTC on day D
was "stale" from 00:00 UTC on day D+1, only 8 h old, and so was every other row of that date: the whole
universe turned stale at the same instant (19:00 ET in winter). The refresh fetches two FMP calls per
symbol, serially, in alphabetical order, inside the analyst's one-third share (about 40 s) of the shared
120 s FMP feed budget (`_fmp_next_feed_deadline`), so about 30 symbols refreshed per cycle. With no
cycles overnight the roughly 260-name backlog drained over about 9 cycles (19:00, 04:00, 05:00 ... 10:00 ET),
and the next day's rows again all carried the same date. The warning printed the total budget (120 s),
not the analyst's share, which misled.

## Fix

1. Freshness is the real age of the newest row's `fetched_at`
   (`HistoricalStore.analyst_latest_status`, one batched read for the universe). A row with a missing or
   unparseable `fetched_at` falls back to the old as_of-date rule. Because fetches already happened at
   different hours, the refresh now spreads itself across the day. The dashboard columns are filled from
   one batched read of every symbol's newest row (`analyst_latest_snapshots`, taken after the cycle's
   upserts) instead of one locked query per symbol (batch review 22 br006).
2. Archive shape is unchanged: one row per symbol per UTC `as_of` date (`PRIMARY KEY (symbol, as_of)`,
   `INSERT OR REPLACE`). A row is only refetched once it is `FMP_ANALYST_REFRESH_HOURS` old, so with the
   default 24 h the refetch always lands on a new date. A symbol the budget did not reach is served from
   the archive exactly as before; NaN only where the archive has no usable row.
3. Due symbols are fetched stalest-first (never-fetched first, then oldest `fetched_at`), so a backlog
   drains fairly instead of alphabetically.
4. Empty fetches: confirmed that a symbol with a real archived row and an empty FMP answer wrote no sentinel
   (by design, so it does not shadow the consensus), so it was retried every cycle at 2 calls each. It now
   backs off in-process (`_ANALYST_EMPTY_RETRY_AT`, `FMP_ANALYST_REFRESH_HOURS / 4` = 6 h by default; reset
   on a successful fetch; a restart retries once). The archived value keeps being served.
5. The deadline warning names the share: "analyst share 40s of the 120s FMP budget reached; N of M due
   symbols deferred".

Unchanged: the budget, endpoints, columns, NaN semantics and every other feed.

Defaults changed: none.

## Tests

`tests/test_fmp_analyst_refresh_spread_2026_12.py` (real temp-file store, fake call-counted fetch). The
suite was run against the old function: the 23:50-UTC-not-refetched, stalest-first, mid-loop deadline,
warning-text, one-row-per-date and back-off tests fail there. `tests/test_fmp_pr6_analyst_grade_counts.py`'s
"stale row" case now ages `fetched_at` (its premise was the date rule).
