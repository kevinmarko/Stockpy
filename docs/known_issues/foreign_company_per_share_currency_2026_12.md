# Foreign companies: EPS and book value were in the home currency (2026-12)

**Status:** fixed in code. Live after the next daemon restart.

## What was wrong

A foreign company listed in the US reports EPS and book value per share in its home
currency. Its price is in US dollars. Both fundamentals mappers passed the raw numbers
through. So the Graham number compared Taiwan dollars with US dollars.

TSM on FMP (price 348.11, P/E 21.5754, P/B 7.854):

| Field | Before | After |
|---|---|---|
| `trailingEps` | 491.33 | 16.13 |
| `bookValue` | 1358.22 | 44.32 |
| Graham number | 3875 | 126.9 |
| `graham_value` | undervalued (+15) | overvalued (-10) |

## Fix

One helper, `data/per_share_currency.py`. No exchange rate is used.

**FMP** (`data/fmp_fundamentals.py`). The `ratios-ttm` and `key-metrics-ttm` rows carry no
reporting currency. The `income-statement` row that does is not requested.

- `/profile` says `country == "US"` and not `isAdr`: the raw values are kept, byte for byte.
  A price move since FMP computed its ratios cannot change them.
- Anything else: `price / P/E` and `price / P/B` are computed. FMP's ratios use one currency
  (TSM: P/E × EPS = 10601, about 30.5 × the dollar price). The raw value is kept if it is
  within 5% of the derived one. Otherwise the derived one is used.
- In that case a missing or non-positive P/E or P/B gives NaN. So does a missing live quote: the cached profile
  price can be days old and would misprice both values.

**Yahoo** (`data/yahoo_fundamentals.py`). `.info` gives `currency` and `financialCurrency`.

- Equal: unchanged.
- Different, or either one missing: EPS, book value, P/E and P/B are NaN.
- Nothing is derived. This module builds P/E and P/B from the same statements, so they carry
  the same mix. yfinance's own `trailingPE` and `priceToBook` could not be shown to be
  consistent from the code or fixtures here.
- "Missing" is NaN too: a failed `.info` call cannot rule out a currency gap.
- The last-resort `.info` path (`YFinanceProvider.get_fundamentals`) follows the same rule, except for funds,
  which report no statement currency.

NaN means "not reported". `graham_value` then scores 0.

## Limits

- `country` and `isAdr` were checked on FMP on 2026-12-28: AAPL `US`/false, TSM `TW`/true, NIO `CN`/true. If they are absent, US names use the 5% test, and a
  large price move can swap the raw value for `price / ratio`.
- A foreign company that reports in dollars uses the 5% test as well, so after a larger price move its EPS and
  book value move with the price.
- A currency within 5% of the dollar is not detected.
- A US-domiciled company that reports in another currency is not detected.
- A foreign loss-maker (negative P/E) is now "not reported" instead of scoring -5.
- On Yahoo, a currency gap or a failed `.info` call loses EPS and book value.
- On Yahoo, an ADR's share count may be in ordinary shares, not ADRs. That would distort
  `bookValue` and `marketCap` even with one currency. Not checked here.
- FMP's `dividendYieldTTM` and the `freeCashFlowYieldTTM` overlay are vendor ratios. Their
  currency basis for ADRs is not verified.
- Values already saved in the fundamentals disk cache or `fundamentals_history` keep the old
  numbers until they are fetched again.

Tests: `tests/test_maths_review_foreign_currency_2026_12.py`.
