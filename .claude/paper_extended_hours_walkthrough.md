# Extended-hours paper trading — walkthrough

## PR-1 (plumbing, inert)
Nothing in production sets `OrderIntent.session` or `RiskContext.paper_session`, so trading is unchanged.
- **Clock** `shared/market_hours.py`: `paper_session`, `paper_session_window`, `nyse_early_close`,
  `is_nyse_trading_day` (cached calendar). Unknown calendar or a regular-hours "closed" reading inside
  09:30–16:00 → None (no trading).
- **Quotes** `execution/extended_quotes.py`: `ExtendedQuoteBook` over `fmp_client.aftermarket_quote`.
  Every unusable quote has a reason; nothing falls back to `/quote`.
- **Broker** `execution/fmp_paper_broker.py::_extended_fill_price`: LIMIT only, ask/bid fills bounded by
  the limit, shared book required, setting + wall-clock session checked; regular path byte-identical
  apart from indentation.
- **Costs** `TieredCostModel.calculate_cost(spread_paid=True)`: no modelled spread/slippage; fees kept.
- **Risk gate**: paper-only extended pass; the Robinhood queue never sets `paper_session`.
- **Settings** (no on/off switch: always on for paper, operator 2026-11-25): `PAPER_EXT_MAX_SPREAD_BPS` (75),
  `PAPER_EXT_LIMIT_BUFFER_BPS` (10), `PAPER_EXT_MAX_QUOTE_AGE_SECONDS` (300).

## Review
Wave 1: Fable (design/maths), honesty auditor, regular-path equivalence (cost model identical over
2,880 input combinations). All findings fixed in commit 10fa16d18.
Wave 2: Fable re-review, honesty re-audit, a 16-thread stress test of the book and the calendar (no
bugs). Fixes: no network I/O in the risk gate (offline calendar), one age-only refetch of a memoized
quote, machine-readable `reject_reason` codes, `prefetch(not_before=)` with a hard lock timeout,
`FMPRequestSkipped` → `ext_fmp_unavailable` (no attempt spent), post-fetch quote age and session-end
check, richer `quote_context`, an atomic market-open cache, negative sizes rejected.

## Not yet done (PR-2)
Wiring main_pipeline, the sleeves and the shadow ledger to one shared book per cycle; persisting
`quote_context`; S2/S3 amendment 8; CLAUDE.md daemon-step line.
