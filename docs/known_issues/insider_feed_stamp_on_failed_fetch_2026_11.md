# A failed FMP insider fetch was stamped "fetched" and suppressed retries for a week (2026-11)

**Status:** Fixed (2026-11-25). Found by the T4 `pipeline/` bug sweep
(`.claude/bug_sweep_pipeline_2026_11_findings.md`, finding P5; backlog item B4). Severity 4 (LOW).
Reachable on any cycle where an FMP insider request fails, since `FMP_INSIDER_ENABLED` defaults on.
No setting changed.

## Symptom

`pipeline/production_steps.py::_apply_fmp_insider` refetches a symbol's insider statistics once its newest
`insider_stats.fetched_at` is `FMP_INSIDER_REFRESH_DAYS` (7) old. When
`data/fmp_feeds_market.py::fetch_insider_stats` returned `[]`, the step called
`HistoricalStore.mark_insider_fetched`, a `(symbol, 0, 0)` sentinel meant for symbols FMP has no insider data for.

`fetch_insider_stats` also returned `[]` on every failure: an FMP outage, a 429, a rejected key, a
latched/skipped endpoint, or an unreadable payload. One failed request therefore stamped the symbol as
checked, and it was not retried for 7 days.

Unlike the analyst case (#1406), the stamp hides no data: the step reads back the full archive, so the last
real quarters are still served. The cost is a refresh up to a week late, plus a "checked" record that was
never true.

## Fix

Same contract as the earnings feed's `fetch_earnings_rows(strict=True)`:

- `fetch_insider_stats(symbol, *, strict=False)`. With `strict=True` it returns `None` on any failure and `[]`
  only when FMP answered with an empty list/object. A payload of the wrong type, or one whose items are all
  unusable (no `year`/`quarter`), also counts as a failure in strict mode. The default stays `[]`, so other
  callers are unchanged (there are none in production today).
- `_apply_fmp_insider` calls it with `strict=True` and stamps only on `[]`. On `None` it writes nothing,
  logs at INFO, still serves archived rows, and retries next cycle.

### The #1406 trade-off, and how it is avoided here

#1406 has to retry a truly uncovered symbol, because its fetcher cannot tell "no coverage" from a failure. Here
the strict fetcher can: a symbol FMP answers with `[]` is still stamped and is not refetched for 7 days. Only a
failed request is retried each cycle, which is bounded by the shared FMP wall-clock budget
(`FMP_MAX_SECONDS_PER_CYCLE`) and the FMP client's breaker.

An HTTP 404 (`FMPNotFound`) is treated as a failure, as in the earnings feed: FMP uses it for a bad symbol and
also for a wrong path, so it is not proof of "no insider data". A symbol FMP answers with 404 every time is
therefore retried each cycle (one request, inside the budget).

## Regression test

`tests/test_production_steps_insider_failure_stamp.py`:

- a transport failure leaves `latest_insider_fetched_at` at `None`, and the next cycle fetches again and
  serves the new ratio. Before the fix the stamp was written (`'2026-11-25T21:02:48…' is not None`);
- an answered-empty symbol is stamped and is not refetched next cycle;
- `fetch_insider_stats(strict=True)` returns `None` for a transport error, an HTTP 429, an all-unusable payload
  and a missing API key, and `[]` for an empty answer. The default mode still returns `[]`.

`tests/test_fmp_feeds_market.py` now expects the step to call `fetch_insider_stats("AAPL", strict=True)`.
