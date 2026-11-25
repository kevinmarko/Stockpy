# FMP quote validity (B7): walkthrough

## What the brief asked for
Data sweep P3 found that FMP quotes accepted a price that is `<= 0`, NaN or a string. Such a quote stopped the
yfinance fallback, and the composite cached it. The brief asked to reject those prices as `get_latest_trade` already does.

## What I found
#1410 had already fixed this on main. `_usable_fmp_price(raw)` returns `None` for `None` and booleans, for
values `float()` cannot convert, and for non-finite or `<= 0` floats. Both FMP quote paths treat `None` as "no price":
- `get_latest_quote` raises `MarketDataError`. `_get_quote_via_fmp_chain` catches it and tries yfinance, and
  `CompositeProvider.get_latest_quote` caches only the quote the chain returns.
- `get_quotes_batch` leaves the row out. `CompositeProvider.get_quotes_batch` retries the missing symbol through
  the same chain: FMP `/quote` first, because the batch partly succeeded, then yfinance.

So this PR adds tests only. It changes no production code.

## Tests added (`tests/test_market_data.py::TestFMPQuoteValidityB7`)
| Test | Cases | Before #1410 | Main |
|---|---|---|---|
| `test_non_numeric_price_raises` | `"abc"`, `""`, `"N/A"`, `None`, `True`, `[]`, `{}` | `True` failed (read as 1.0); the rest passed | pass |
| `test_valid_price_is_unchanged` | `187.25`, `42`, `"187.25"`, `1e-4` | pass | pass |
| `test_bad_quote_is_not_cached_and_fallback_is_consulted` | 0, 0.0, -1.5, nan, inf, -inf, "nan", "abc" | 7 failed ("abc" passed) | pass |
| `test_bad_quote_without_fallback_raises_and_caches_nothing` | NaN with `FMP_FALLBACK_ENABLED=False` | failed | pass |
| `test_composite_batch_bad_row_falls_back_and_is_not_cached` | 0, -3.0, nan, "abc" | 3 failed ("abc" passed) | pass |

Before #1410: 12 failed and 12 passed. On main: 24 passed. All FMP payloads are mocked (`data.fmp_client.quote`,
`batch_quote`, `is_endpoint_out_of_plan`), and yfinance is patched, so the tests make no network calls.

## Teaching note
A NaN slips through `price is None` and `price <= 0` checks because every comparison with NaN is False. That
is why the guard is `not math.isfinite(price) or price <= 0`. Booleans are rejected explicitly, because
`float(True) == 1.0` would turn a malformed payload into a believable $1 price.
