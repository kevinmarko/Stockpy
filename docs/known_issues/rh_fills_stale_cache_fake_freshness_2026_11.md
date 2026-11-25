# A failed Robinhood order fetch was recorded as a fresh fills ingest (2026-11)

**Status:** Fixed (2026-11-25), operator-approved (it touches Robinhood read-side code). Found by the T4
`data/` bug sweep (`.claude/bug_sweep_data_layer_2026_11_findings.md`, finding O2). Severity 3 (MEDIUM;
CONSTRAINT #4: fabricated freshness). Read-side only: no login, order, queue or execution path changed. No
setting changed.

## Symptom

During a `refresh` login, `data/robinhood_login_worker.py::_ingest_orders_best_effort` called
`fetch_filled_orders(force=True)` and passed the result to `BrokerFillsStore.record_fills()`.
`fetch_filled_orders` swallowed every fetch error and returned the **stale JSON cache**
(`_read_cache(max_age_hours=inf)`), and `record_fills()` sets `last_seen_at = now` on every fill it sees. So
after a failed fetch:

- `BrokerFillsStore.last_ingested_at()` (shown on the trade-history screen via `pilots/trade_history.py`)
  reported an ingest at that moment, although none happened;
- the worker logged "Ingested 0 new fill(s) (N fetched, …)", not a failure.

The `ingest_filled_orders` docstring said a fetch failure "propagates". Reproduced offline with the real
fetch function: last ingest 2026-11-22 → reported as "now" after a failed fetch.

## Fix

`fetch_filled_orders(..., fall_back_to_cache=True)` keeps today's default for every other caller
(`pilots/realized.py`, `execution/receipts_store.py`, `realized_performance`). The ingest worker passes
`fall_back_to_cache=False`, so a failed fetch raises into its existing catch-all (`orders ingest failed:
<ExceptionName>`), nothing is recorded, and `last_ingested_at` stays the time of the last real ingest.

## Regression tests

`tests/test_robinhood_login_worker_orders_ingest.py`:

- `test_failed_fetch_does_not_refresh_last_ingested_at_from_stale_cache`: stale cache + a store whose last
  ingest is 3 days old; the real fetch fails (outside the login worker it refuses to log in). Before:
  `last_ingested_at` jumped to now. After: unchanged, and the worker logs a failure.
- `test_fetch_filled_orders_can_refuse_the_stale_cache`: default still serves the cache; the opt-out raises.
