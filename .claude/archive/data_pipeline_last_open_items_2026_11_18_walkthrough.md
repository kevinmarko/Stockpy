# Walkthrough — last two open items from #1185 (2026-11-18)

## 1. A failed latest-date lookup read as a cold start (fixed here)
`HistoricalStore.latest_bar_date` returns `None` on any DB error, the same value as "no stored rows", and
`_get_bars_db_path` took that as a cold start. The agent reproduced it on a temp SQLite store: 754 stored
bars, the vendor re-adjusted for a 4:1 split, one injected `database is locked` on the `SELECT MAX(date)`.
Result before the fix: a 504-bar cold-start upsert with no drift check (stored history gained a -75%
one-day "return") and the PR #1187 scale check recorded as done, so the splice would never be repaired.

Fix: `_latest_bar_date_strict` (raises on error; `None` = no rows) used by `_get_bars_db_path`; a failure
raises into `get_bars`' existing DB-error fallback (WARNING + live fetch trimmed to the read window, not
persisted). `latest_bar_date` keeps its never-raise contract; it had no other production caller.
Lookup error + provider failure now returns the documented empty frame instead of stored rows with no
stale marker. Tests: `tests/test_bar_store_latest_bar_date_lookup_error.py` (10; the mutation of putting
the lenient lookup back fails 5).

## 2. Cached SAHMREALTIME never fetched (fixed in #1186; this branch's version dropped)
The agent confirmed `load_cached_macro_dto` returned None on every call (the cache's only writer never
fetched SAHMREALTIME) and fixed it with a fetch plus an age guard. While it worked, PR #1186 merged to main
with a fuller fix for the same bug (SAHMREALTIME cached and preferred, Sahm derived from cached UNRATE
otherwise, partial/stale caches fail closed, a reader/writer contract test). The merge conflicted in
`data_engine.py`, `execution/macro_snapshot.py`, `settings.py` and two docs; all were resolved to main's
version, and this branch's test file was dropped because it pinned the superseded design (no Sahm ->
None; 7/70-day limits vs main's 10/100). Main's 31 macro-snapshot tests pass.
