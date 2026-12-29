# One stopped price series failed every validation run that ended today (2026-12)

**Status:** fixed in code. Not on the live Mac until it is updated.

## What happened

On 2026-12-28 at 20:03 ET the stored validations were re-run on the live Mac. All 37 strategies errored: 1 of 644
tickers, `ET`, had no bar for that day. FMP's daily bars for `ET` stop at 2026-11-11. The same run with
`--end 2026-12-24` passed the data step.

## Cause

`data/eod_bar_store.py::_covered_through` handles a late publish: when `end` is today's session and FMP's answer
has no bar for it, coverage stops at the previous session, so a later run asks again. It did this for every
symbol, including one with no bar for six weeks. Such a symbol never reaches `checked_through = end`, so the
manifest is incomplete and `refresh_validations` fails closed. A run ending on a past date already treated the
same symbol as complete, so the failure only appeared on runs ending today.

The cause was read from the code and reproduced in tests. The live Mac's log was not re-read for this note.

## Fix

- `stopped_updating(newest_bar, end)`: more than `STOPPED_AFTER_SESSIONS` (5) sessions have no bar. A series like
  that is complete through `end`. A series missing 5 sessions or fewer still waits, as before.
- The newest bar is the newest in FMP's answer or already stored, so an empty answer (a delisted name) counts too.
- The series is kept, not dropped: its history is used up to its last bar and nothing after. Dropping it would
  remove a real past holding from the backtest, which flatters results.
- `refresh_validations` names every stopped ticker in a WARNING.
- SPY is unchanged: it must have a bar on `end`.

## Side effect

`daemon_read` shares this rule. For a stopped series other than SPY it now returns the stored bars in the evening,
as it already did before 16:30 ET (when `end` is the previous session).

## Tests

`tests/test_eod_bar_store.py` (the "stopped" tests) and
`tests/test_refresh_validations.py::test_reading_bars_names_a_ticker_that_stopped_updating`.
