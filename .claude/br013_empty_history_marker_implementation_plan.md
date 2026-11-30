# br013 follow-up: empty-history marker in `Cache.get_history_incremental` (implementation plan)

Follow-up to batch review 13 finding br013 (PR #1581,
`docs/known_issues/batch_review_13_fixes_2026_11.md`).

## Problem

`cache/cache_store.py::Cache.get_history_incremental`'s cold path stopped persisting an empty
full-history fetch in PR #1563 (f0335, `docs/known_issues/opus_api_audit_security_data_2026_11.md`),
which was right: an empty frame written into `history_cache` was served as a hit for the whole
cadence window. But with nothing stored at all, a symbol whose full history is genuinely empty
(delisted) re-downloads its full history on every call. PR #1581 fixed the same gap for `@cached`
with `EMPTY_RESULT_TTL` (1 hour) and left this method alone because group E PR #1578 was changing it.

## Change

1. Cold path, before the fetch: if a live marker exists in `cache_entries` at
   `(f"{namespace}__empty_history", symbol)`, return an empty frame with no network call.
2. Cold path, after the fetch:
   - `None` (failed fetch): return an empty frame, cache nothing (the next call retries).
   - empty frame: store the marker with `expires_at = now + min(CADENCE_TTL[cadence], EMPTY_RESULT_TTL)`;
     never write the frame to `history_cache` (f0335 kept).
   - data: persist as before.
3. `Cache.clear(namespace)` also deletes that namespace's markers.
4. Helper `_empty_history_namespace(namespace)`.

The warm/delta path is unchanged.

## Tests (`tests/test_cache_store.py::TestHistoryIncremental`)

- `test_empty_cold_history_fetch_is_not_persisted` (updated): second call within TTL is served by the
  marker (1 fetch), `history_cache` stays empty.
- `test_empty_history_marker_ttl_is_capped`: marker TTL is `min(cadence TTL, EMPTY_RESULT_TTL)` for
  INTRADAY/DAILY/QUARTERLY.
- `test_empty_history_marker_expiry_refetches`: after expiry the full fetch runs again and real data persists.
- `test_none_cold_history_fetch_is_not_marked`: None leaves no marker and no history row; the next call retries.
- `test_empty_history_marker_is_per_namespace_and_cleared`: scoped per namespace, dropped by `clear(namespace)`.

Each new test must fail on the pre-fix code (or, for the None guard, on a mutant that marks None).

## Documentation

- `docs/known_issues/batch_review_13_fixes_2026_11.md` (br013 row): follow-up done.
- `docs/architecture/data-layer.md` (`get_history_incremental` entry): describe the marker.
- No CLAUDE.md/AGENTS.md change (no rule or command changed).

## Risk / defaults

No setting default changed; `EMPTY_RESULT_TTL` is an existing module constant. No production code
calls `get_history_incremental` today, so there is no live effect.

## Verification

Targeted `tests/test_cache_store.py` + `scripts/local_ci.py --profile quick` (runtime code tier).
