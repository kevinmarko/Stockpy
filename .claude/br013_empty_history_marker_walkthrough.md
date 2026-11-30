# br013 follow-up: empty-history marker (walkthrough)

## What changed

`cache/cache_store.py::Cache.get_history_incremental`, cold path only:

| Full fetch returns | Before (PR #1563, f0335) | Now |
|---|---|---|
| data | persisted in `history_cache` | unchanged |
| empty frame | returned, nothing stored: **re-downloads full history on every call** | returned; a marker `cache_entries[(f"{namespace}__empty_history", symbol)]` is stored for `min(CADENCE_TTL[cadence], EMPTY_RESULT_TTL)` (5 min for INTRADAY, 1 h otherwise); the frame is still never written to `history_cache` |
| `None` | returned an empty frame, nothing stored | unchanged (now logged as a failed fetch) |

Before a cold fetch, a live marker answers with an empty frame and no network call. `Cache.clear(namespace)`
also deletes the namespace's markers.

## Why the marker lives in `cache_entries`, not `history_cache`

f0335's failure was an empty frame stored in `history_cache` with `last_fetched_at = now`: the warm path then
served "no data" for the whole cadence window (20 h for DAILY, 90 days for QUARTERLY). The marker uses the
key/value table, whose rows carry their own `expires_at`, capped at `EMPTY_RESULT_TTL` (the same constant
`@cached` uses since PR #1581). A `history_cache` row therefore always holds real bars, and an empty answer
heals within the hour at most.

## Tests

`tests/test_cache_store.py::TestHistoryIncremental`: one updated test, four new ones (see the plan).

Run on the pre-fix `cache_store.py` (from `origin/main`): 4 of the 5 fail
(`..._not_persisted`, `..._ttl_is_capped`, `..._expiry_refetches`, `..._per_namespace_and_cleared`). The
fifth (`test_none_cold_history_fetch_is_not_marked`) is a guard that the old code already met (it stored
nothing at all). It fails on a mutant that also marks `None`, and `..._ttl_is_capped` fails on a mutant that
keeps the marker for the full cadence TTL (the f0335 failure mode).

With the fix: `tests/test_cache_store.py` 63 passed.

## Live effect

None today: no production code calls `get_history_incremental` (only the tests). No setting default changed.
