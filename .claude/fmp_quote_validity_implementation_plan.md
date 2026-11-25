# FMP quote validity (backlog B7 / data sweep P3): implementation plan

Branch: `fmp-quote-validity`. The operator approved this as part of the 2026-11 improvement wave, so no plan-mode review was needed.

## Goal
An FMP quote whose price is non-finite, `<= 0` or non-numeric must never become a `Quote`. The composite
chain then falls back to yfinance, and `CompositeProvider` never caches the bad quote.

## Finding on re-read (main @ 1c770e9)
#1410 (a7beea4) already shipped the fix. `data/market_data.py::_usable_fmp_price` (the
`not isfinite or <= 0` rule from `get_latest_trade`) is used by `FMPProvider.get_latest_quote`, which raises
`MarketDataError`, and by `FMPProvider.get_quotes_batch`, which leaves the row out. No production change is left to make.

## Steps
1. Re-read the current code paths: `FMPProvider.get_latest_quote`, `get_quotes_batch`, `_quotes_one_by_one`,
   `CompositeProvider.get_latest_quote`, `get_quotes_batch`, `_get_quote_via_fmp_chain`.
2. Add `tests/test_market_data.py::TestFMPQuoteValidityB7` for the brief's cases not yet pinned: string and
   other non-numeric prices, valid and numeric-string prices unchanged, the bad quote not cached (with and
   without fallback), the fallback consulted, and the composite batch path.
3. Prove the tests catch the bug: run them against the pre-#1410 `data/market_data.py` (they fail) and against main (they pass).
4. Docs: add a B7 follow-up paragraph to `docs/known_issues/data_sweep_quotes_and_fmp_feeds_2026_11.md` and
   append to its row in `docs/known_issues/README.md`. CLAUDE.md, AGENTS.md and the architecture docs need no change (no rule or behaviour changed).
5. Verify: run `tests/test_market_data.py`, then `scripts/local_ci.py --profile quick`.
6. Open a draft PR.

## Out of scope
`YFinanceProvider.get_latest_quote`'s timestamp (an operator item). Real-money or execution code.
