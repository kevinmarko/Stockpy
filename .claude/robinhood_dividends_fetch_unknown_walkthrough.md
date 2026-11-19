# Walkthrough: a failed Robinhood dividends read is unknown, not $0

## The bug
`_fetch_live_snapshot` read `r.get_dividends() or []`. In the installed
robin_stocks, `get_dividends()` is `filter_data(request_get(url, 'pagination'))`:
an HTTP error or a reply without `results` gives `[None]`, and
`filter_data([None])` gives `[]`, exactly what a dividend-free account gets.
A failed later page is only printed, and page 1 is returned. So a failed read
recorded $0 dividends, and a partly failed one an undercount.

## The fix
`_fetch_dividend_records()` walks the same endpoint with robin_stocks' own
authenticated session, page by page, and returns `None` for any failed,
malformed or truncated read (with a 30 s per-page timeout, which robin_stocks
never passed, and a 100-page cap). The aggregation turns `None` into an
unknown account total and unknown per-position dividends, and treats a paid
record it cannot parse as unknown instead of skipping it.

## Why decisions do not change
`engine/advisory.py` reads dividends for the cost-basis adjustment and the
dividend hold bias, and treats `None` like `0.0` in both. Only the truncated
case differs: an undercounted total that still crossed the hold-bias threshold
no longer does.

## Verification
- `tests/test_robinhood_dividends_fetch.py` (24) and the existing Robinhood /
  historical-store / data-API suites pass; settings artifacts unchanged.
- On the old code, robin_stocks' real failure value gives
  `total_dividends = 0.0`; on the new code, `None`.
- `make local-ci ARGS="--profile pr"`: see the PR.
