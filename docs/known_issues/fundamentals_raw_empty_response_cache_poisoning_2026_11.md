# `get_fundamentals_raw` cached an empty provider response over real data (2026-11)

**Status:** Fixed (2026-11-25). Found by the T4 `data/` bug sweep
(`.claude/bug_sweep_data_layer_2026_11_findings.md`, finding F2). Severity 3 (MEDIUM; CONSTRAINT #4:
real fundamentals read back as unavailable). No setting or default changed.

## Symptom

When a symbol's newest `fundamentals_history` row was older than `max_age_days`,
`HistoricalStore.get_fundamentals_raw()` fetched live. If the provider answered `{}` (a common transient
Yahoo/FMP failure), the store upserted it as **today's** row: every typed column NULL, `raw_json='{}'`.
That row was now the newest, so for the next `max_age_days`:

- `get_fundamentals_raw()` parsed `'{}'` as a dict and returned `{}` as a fresh cache hit, never retrying;
- `get_fundamentals()` returned the all-NaN typed row as a fresh cache hit;
- the older real row (e.g. `pe_ratio=20.0`) was shadowed.

Reproduced on a temp DB: one empty response → rows `[('2026-11-25', None, '{}'), ('2026-11-20', 20.0, …)]`,
second call made no provider request, `get_fundamentals` returned `pe_ratio=NaN`.

Production callers: `pipeline/advisory_inputs.py` (fundamentals pre-fetch) and `engine/advisory.py`
both call it with `max_age_days=settings.FUNDAMENTALS_REFRESH_DAYS`. Both fall back to
`market.get_fundamentals()` when it returns `{}`, which softens the pipeline impact, but the poisoned
row stays in the store and every typed `get_fundamentals()` reader sees NaN.

## Root cause

`get_fundamentals()` already refused to upsert an empty response (its "cache poisoning" guard, with
`test_empty_provider_response_not_cached_as_fresh`). `get_fundamentals_raw()` shares the same write
path but never got the guard.

## Fix

`get_fundamentals_raw()` returns `{}` without upserting when the provider's response is empty, with the
same warning wording. A non-empty partial response is still cached as before.

## Regression test

`tests/test_historical_store.py::TestGetFundamentalsRaw::test_empty_provider_response_does_not_shadow_older_row`:
seeds a 5-day-old real row, has the provider return `{}`, and asserts no row is written and the next
call retries the provider. Failed before the fix (an extra all-NULL row dated today), passes after.

## Cleanup of rows already written

Not done. A live DB may hold such all-NULL rows with `raw_json='{}'`. They age out after
`FUNDAMENTALS_REFRESH_DAYS`, and the next non-empty fetch replaces them; nothing reads them as real
numbers (they are NULL, not 0). No backfill script was added.
