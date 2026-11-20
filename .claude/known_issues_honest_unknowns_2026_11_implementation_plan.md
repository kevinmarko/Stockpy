# Plan: four open known issues where a missing value became a made-up one (Track 2a)

Approved 2026-11-20 as Track 2, group 2a, of `/root/.claude/plans/fizzy-scribbling-parasol.md` (bug fixes; allowed
under the feature freeze). Rule: reproduce each with a failing test first; if it does not reproduce, update its doc only.

| # | Issue | Fix | Proof test |
|---|---|---|---|
| 1 | `.env` `KEY=   # note` arrives as the comment text (python-dotenv) | `Settings` before-validator: a value that is only a `#` comment (stripped, `#` then whitespace/end) becomes the field default; WARNING names the key only | `test_settings.py::TestEnvInlineCommentIsNotAValue` |
| 2 | Paper marking keeps FMP's frozen quote (`pilots/price_provider.get_latest_prices`) | A quote older than the last completed session's open (less `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`) is not current: yfinance's fresh trade replaces it only with `PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED`, else the price is unknown | `test_price_provider.py::TestGetLatestPricesDropsFrozenQuotes` |
| 3 | Robinhood Scenario B: `build_holdings()` is `{}` while the account holds stock | Profiles read first; `{}` with `market_value > 0` retried once, then raises into the cache fallback | `test_robinhood_portfolio.py::TestFetchLiveSnapshotEmptyHoldingsWithMarketValue` |
| 4 | `sahm_rule_indicator=None` raises TypeError in the macro kill switch | `_to_float` coercion; missing/non-finite -> NaN + `data_unavailable` (fails closed); dict branch NaN, not 0.0 | `test_gravity_mirrored_invariants.py::test_missing_sahm_rule_indicator_fails_closed_without_raising` |

Docs: the four known-issue write-ups and their README rows, `docs/architecture/{testing,execution}.md`, settings census.
