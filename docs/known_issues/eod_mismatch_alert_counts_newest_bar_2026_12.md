# FMP EOD bar store: the mismatch alert counted expected newest-bar revisions (2026-12)

**Status:** fixed in code (2026-12-13, branch `eod-mismatch-alert-newest-only`). No stored data was wrong.

## Symptom

The nightly lab pass's bar jobs logged (from `scheduled_lab_scheduler.err`)

```
ERROR data.eod_bar_store: FMP bar mismatch rate high: job lab_sleeve_build:l7: 1795 of 2683 compared
symbol-variants mismatched (67% > 20%): FMP revises more than the newest bar (review rule 1, RUNBOOK).
```

with rates of 28-69% from 2026-12-05 to 2026-12-12: six hits, five from `lab_sleeve_build:l7` and one from
`lab_backtest:l2`. Taken at
face value it says FMP rewrites history for most symbols every night, which would make rule 1 (only the
newest bar may change) wrong and the stored histories a mix of adjustments.

## Root cause

A top-up re-fetches the last ~6 stored bars and compares them exactly. Each mismatch is classified
(`_pattern`): `newest_only` (only the newest stored bar changed: rule 1's expected late revision, upserted in
place), `every_bar` (a dividend or split rescaled every bar: full refetch) or `scattered` (full refetch).
`_alert_on_mismatch_rate` divided **all** mismatches by the compared count, so the expected `newest_only`
revisions alone crossed the 20% line.

Read-only count of `eod_mismatch_log` for 2026-12-06..12 (database opened `mode=ro&immutable=1` on a Sunday
with no job running; `immutable=1` ignores the WAL, so rows not yet checkpointed would be missing):

| Pattern / action | Count |
|---|---|
| `newest_only` / `upsert_newest` | 7,858 (~98.6%) |
| `every_bar` / `full_refetch` | 63 |
| `scattered` / `full_refetch` | 46 |

The cases rule 1 does not allow were already repaired by a full refetch, so the store's histories were
correct throughout; only the alarm was wrong. A constant false alarm hides a real one (a jump in
`scattered`), which is why it is fixed.

## Fix

`data/eod_bar_store.py`:

- `_JobContext.history_revised` counts mismatches whose action is not `upsert_newest`, i.e. every compare that
  ended in a full refetch (a revision beyond the newest bar, or a newest bar FMP no longer returns: pattern
  `newest_only` but action `full_refetch`). `_alert_on_mismatch_rate` alerts on `history_revised / compared >
  20%` and names the newest-bar revisions it left out.
- Rule 1's upserts are now measured instead of silently absorbed: each job logs one INFO line with the
  number of newest-bar upserts and the largest relative Close change among them (with its symbol), or "not
  measurable" when no finite pair of closes exists. It is not alerted on; a threshold can be set once a few
  weeks of these lines show what a normal late revision looks like.
- Review finding (pre-existing): with only one stored bar in the top-up overlap (a name with a gap longer than
  the 5-session overlap) a rescale of the whole history looks like a newest-bar-only change, and the upsert left
  the older bars on the old scale. A lone newest-bar mismatch is now a late revision only when at least two
  bars were compared or the symbol holds a single bar; otherwise it is a full refetch.
- `eod_compare_log` stays raw. `status` returns `mismatch_actions` next to `mismatch_patterns`, and the text
  output prints both 7-day counts (the actions are what the alert counts).

Tests: `tests/test_eod_bar_store.py` (the newest-only, history, dropped-newest-bar, boundary, one-bar-overlap
and revision-size tests; each fails on the old code).

## Note

`python -m data.eod_bar_store status` opens the database writable (WAL, schema DDL). For a look at the live
store without writing, open it with `sqlite3 'file:<LOCAL_DATA_ROOT>/fmp_eod_bars.db?mode=ro'`; on the Mac that
failed with "unable to open database file" (read-only mode needs the `-shm` file to exist), and
`mode=ro&immutable=1` works but ignores the WAL, so use it only while no bar job is running.
