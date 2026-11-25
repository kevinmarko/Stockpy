# Data-layer sweep: unusable FMP prices, yfinance quote time, partial grades, liabilities-as-debt, degenerate beta, unbounded econ cache (2026-11)

**Status:** Fixed (2026-11-25). Items P3, P13, P15a, P15b, P16 and O1 of the T4 `data/` bug sweep
(`.claude/bug_sweep_data_layer_2026_11_findings.md`). All CONSTRAINT #4 (never fabricate) or bounded-cache
hygiene. No setting added or changed; no default changed.

## P3: FMP quotes accepted 0 / negative / NaN / inf prices

**Symptom.** `data/market_data.py::FMPProvider.get_latest_quote` and `get_quotes_batch` rejected only
`price is None`, then `float(price)`. A `0`, negative, NaN or inf FMP price became a `Quote`, so
`CompositeProvider._get_quote_via_fmp_chain` never fell back to yfinance and the composite cached the bad
quote for its TTL. Callers read `quote.price` raw (`engine/advisory.py`, `data/portfolio_sync.py`,
`api/metrics_api.py`).

**Fix.** New `_usable_fmp_price()` returns `None` for a missing, non-numeric, non-finite or `<= 0` price (the
rule `YFinanceProvider.get_latest_trade` already used). Both FMP paths take the "no price" path on `None`:
the single quote raises `MarketDataError` (the chain falls back, nothing is cached) and a batch row is left out
(the composite resolves it via yfinance). `bid`/`ask` stay NaN.

**Tests.** `tests/test_market_data.py::TestFMPQuoteRejectsUnusablePrice` (single, batch, composite fallback).
Before: 15 failed (`DID NOT RAISE MarketDataError`; `assert 'AAPL' not in {'AAPL': Quote(... price=0.0 ...)}`;
the composite returned the FMP `price=0.0` quote instead of the yfinance one). After: 15 passed.

**B7 follow-up (2026-11-25, test-only).** Backlog item B7 (`.claude/improvement_backlog_2026_11.md`) asked
for this same fix; it re-checked the current code and found nothing left to change in `data/market_data.py`.
`tests/test_market_data.py::TestFMPQuoteValidityB7` (24 cases) pins the cases the tests above did not:
non-numeric prices (`"abc"`, `""`, `"N/A"`, `None`, `True`, `[]`, `{}`); valid and numeric-string prices
(`"187.25"`) passing through unchanged as a `float`; the composite cache holding the yfinance quote, never the
bad FMP one, with yfinance called exactly once; with `FMP_FALLBACK_ENABLED=False`, a bad quote raising and
caching nothing, so the next call asks FMP again; and the composite **batch** path sending a bad `/batch-quote`
row through the fallback chain to yfinance while the good rows stay FMP. Against the pre-#1410
`data/market_data.py`: 12 failed and 12 passed. The 12 that passed were the valid-price cases and the
non-numeric strings and containers, which `float()` already rejected. `True` failed, because it was read as a $1.00 price. Against current main: 24 passed.

## O1: yfinance quotes were stamped with the fetch time

**Symptom.** `YFinanceProvider.get_latest_quote` set `timestamp=datetime.now(timezone.utc)` on every quote,
including a `previous_close` fallback price. That broke the `Quote.timestamp` contract ("never replaced by the
fetch time") and let `pilots/price_provider._quote_staleness`, `data/frozen_quote_detector` and
`market_data_latency` treat an old or fallback price as current.

**Fix.** The quote is stamped with the start time (UTC) of yfinance's newest 1-minute bar
(`history(period="1d", interval="1m")`, the most recent session: before the open that is the previous
session's last bar, so the age is real). The bar lookup is now one shared helper,
`YFinanceProvider._newest_minute_bar`, used by both `get_latest_quote` and `get_latest_trade` (which keeps its
"must be today" rule). When no bar time is available (fetch error, empty frame) the timestamp is `None` with a
`timestamp_unavailable_reason`. A `previous_close` fallback price is dated by the bar only when the bar's close
equals that price (relative tolerance 1e-4); otherwise `None` with a reason. A NaN price gets `None` too.
`is_stale=True` is unchanged.

**Cost.** One extra small yfinance call (`history`, 1-minute bars for one session) per yfinance quote, on the
same `Ticker` object. yfinance quotes are the fallback path (FMP is primary), so this is not a hot path.

**Tests.** `tests/test_market_data.py::TestYFinanceQuoteTimestampIsTheBarTime` (5 tests: bar time used, no
bars, fetch failure, previous_close with a different newer bar, previous_close matching the bar). Before: all 5
failed with the timestamp equal to the test's wall clock (`2026-11-25 18:11:25 UTC` instead of the bar's
`2026-11-20 20:59 UTC`, or instead of `None`). After: 5 passed. Consumers already handle `timestamp=None`
(FMP emits it): `_quote_staleness` treats it as not current, `record_quote_latency` skips it, the APIs
serialize it as `null`.

## P15a: partial grades payload scored as if missing counts were 0

**Symptom.** `data/fmp_feeds_company.py::_derive_grade_score` summed only the present counts and used
`(x or 0.0)` in the numerator, so `{"hold": 5}` scored a plausible neutral `0.0`, and a payload missing
`strongSell` scored as if it were 0.

**Fix.** All five counts (`strongBuy`, `buy`, `hold`, `sell`, `strongSell`) are required: the numerator uses
four and the denominator all five. Any missing, non-numeric or non-finite count gives `None`. The caller
(`fetch_analyst_snapshot`) already treats `None` as "no grade score".

**Test.** `tests/test_fmp_feeds_company.py::TestDeriveGradeScore::test_partial_payload_is_none_not_a_score_from_zero_filled_counts`
(6 payloads). Before: 6 failed (`assert 0.0 is None` for `{'hold': 5}`, `0.7857` with no hold, `0.71875` with no
strongSell, `0.3889` for a None / "n/a" / NaN `buy`). After: passed.

## P15b: debtToEquity from total liabilities

**Symptom.** `data/yahoo_fundamentals.py::_total_debt` fell back to "Total Liabilities Net Minority Interest"
(a "COARSE PROXY") when there was no debt row, and `compute_fundamentals` emitted it as `debtToEquity` with no
flag. Total liabilities includes payables and deferred revenue, so the ratio overstated leverage and looked
measured.

**Fix.** No debt row ("Total Debt", or Long Term Debt / Current Debt) gives NaN debt, so `debtToEquity` is NaN.
The `TOTAL_LIABILITIES` alias list was removed (it had no other user). No downstream consumer relies on the
proxy (searched code, tests and docs).

**Tests.** `tests/test_yahoo_fundamentals.py::TestDebtToEquityNeverFromTotalLiabilities`. Before:
`test_only_total_liabilities_gives_nan` failed (`isnan(250.0)`: 2500 liabilities / 1000 equity x 100). After:
passed; `test_long_term_plus_current_debt_still_used` pins the LTD + current-debt path (150.0) both times.

## P16: exact-zero market-variance guard in beta

**Symptom.** `data/fmp_fundamentals.py::compute_beta` (`var_m <= 0`) and the beta block of
`data/yahoo_fundamentals.py::compute_fundamentals` (`var_m > 0`) used exact-zero checks. A near-constant
market series gave a ratio of noise: beta `-3339298.7` for a 1e-9-noise market, and `-1.0` for an exactly
constant one (`np.cov` returned a tiny positive variance from rounding).

**Fix.** Both use `var_m < 1e-12` (module constant `_DEGENERATE_VAR`, the repo's degenerate guard) together
with the existing `isfinite` check, so NaN/inf variance is unavailable too (that half already worked).

**Tests.** `tests/test_yahoo_fundamentals.py::TestBetaDegenerateMarketVariance` and
`tests/test_fmp_fundamentals.py::TestBetaParity::test_degenerate_market_variance_is_nan_in_both`. Before: the
near-constant and constant cases failed in both files (values above); the inf case passed. After: all pass, and
the existing parity tests still agree to 1e-9.

## P13: economics-calendar cache had no TTL or size bound

**Symptom.** `data/fmp_feeds_market.py::_ECON_CALENDAR_CACHE` kept every `from:to` key forever. A long-lived
daemon added about one key per day and never re-fetched a day's `actual` values once the release came out.

**Fix.** Entries are `(stored_at_monotonic, events)` and expire after `_ECON_CALENDAR_CACHE_TTL_SECONDS`
(3600 s: the feed is one request per cycle and the releases it reports are hours apart). Only the newest
`_ECON_CALENDAR_CACHE_MAX_KEYS` (32) keys are kept. Reads and writes hold a lock; expiry and eviction use
`pop(key, None)`. `reset_econ_calendar_cache()` still clears it (the root `conftest.py` reset and
`tests/_process_global_caches.py` entry are unchanged).

**Tests.** `tests/test_fmp_feeds_market.py::TestEconCalendarCacheTtlAndBound`. Before: the TTL test failed
(`actual` stayed `None` after the TTL, no re-fetch) and the bound test failed (`assert 37 == 32`). After: both
pass.
