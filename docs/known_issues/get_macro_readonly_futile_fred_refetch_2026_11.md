# Read-only `get_macro` re-fetched all of FRED per request and discarded it (2026-11)

**Status:** Fixed (2026-11-25). Found by the T4 `data/` bug sweep
(`.claude/bug_sweep_data_layer_2026_11_findings.md`, finding F3). Severity 3 (MEDIUM: performance;
`docs/BUG_HUNTING_PROCESS.md` §4.E "No Per-Call Rebuild" / "Every Wait Is Bounded"). No setting or
default changed, and no returned value changes.

## Symptom

`GET /data/macro/history?series=<X>` (`api/data_api.py`) reads through
`HistoricalStore(readonly=True).get_macro(X)`. When `X`'s cache was older than `MACRO_REFRESH_HOURS`,
**or had no rows at all** (any unknown or misspelled `series`), `get_macro` built a `DataEngine` and ran
`fetch_macro_history()`, which downloads every configured FRED series' full history (each bounded by
`FRED_REQUEST_TIMEOUT_SECONDS`). The upsert then failed with `attempt to write a readonly database`
(caught, logged as a WARNING), and the re-read returned the same cache. So every such request paid a
full FRED download, threw it away, and logged a warning. For an unknown series this happened on every
request, forever. Reproduced: 3 calls for an unknown series plus 1 for a stale one meant 4 full fetches.

## Root cause

`get_bars()` and `get_fundamentals()` / `get_fundamentals_raw()` each skip their write-back on a
read-only store; `get_macro()` had no `self._readonly` check before its top-up.

## Fix

A read-only store never tops up: `get_macro()` serves the cache as-is (debug log). Freshness on the API
side comes from the daemon's write-mode store, which keeps `macro_history` current every cycle. Because a
read-only top-up could never persist, the data served is byte-identical to before. The endpoint's
docstring, which claimed it "refreshes from FRED if stale", is corrected.

## Regression test

`tests/test_historical_store.py::TestMacroHistory::test_readonly_store_never_tops_up`: seeds and ages the
cache, then calls a read-only store for an unknown series three times and a stale real series once.
Before: `fetch_macro_history` called 4 times. After: never, and the cached VIXCLS values are returned.

## Not changed

A **write-mode** store asked for a series that FRED never returns (unknown id, or an optional series that
keeps failing) still re-fetches on every call, because nothing records "fetched, nothing for this id".
Callers pass fixed, real series ids (`scripts/refresh_validations.py`, the daemon's macro step), so no
production trigger was found; it is listed as PLAUSIBLE in the findings file.
