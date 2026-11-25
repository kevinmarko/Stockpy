# Walkthrough: paper stale-quote → bid/ask fallback (`paper-stale-exit-bid-ask`)

## What changed

1. `execution/fmp_paper_broker.py`
   - Stale-quote block of `submit_order`: `reduces` is read once; then
     `_bid_ask_fallback` is tried first, then (unchanged, opt-in, reducing orders only) the
     yfinance fallback, then the unchanged stale-quote rejection + #1430 telemetry.
   - `_bid_ask_fallback`: no injected book → None. `book.get(symbol, not_before=None,
     wait_seconds=FILL_QUOTE_WAIT_SECONDS)`; usable only if the book's own verdict is usable AND
     the quote timestamp is within `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`. SELL → bid, BUY → ask.
     Entries bounded to 100 bps from the stale FMP price (`_BID_ASK_FALLBACK_MAX_ENTRY_DRIFT_BPS`).
   - Cost model: `spread_paid=True` on these fills (the same flag the extended-hours path sets),
     so spread and market slippage are 0, commission/SEC/TAF unchanged. One `calculate_cost` call.
   - LIMIT orders: the existing marketability check now runs against the bid/ask.
   - Recording: `OrderResult.quote_context` (price_source `bid_ask_fallback`, quote_age_s, bid,
     ask, sizes, spread, fill_side, FMP age/reason, drift); ledger entry snapshot / exit context
     via `_with_fill_source`. `order_kind` untouched (it drives pre/post classification).
   - After a fallback fill: `stale_quote_rejects.clear(symbol, side)`.
2. `execution/stale_quote_rejects.py`: `clear()`.
3. Wiring: `pipeline/production_steps.py::_record_broker_market_clock` builds the cycle's book in
   "regular" too; `main_orchestrator._execute_broker_orders` and the module / forward-test /
   rule-arm sleeves pass the book to `FMPPaperBroker` in every session. All other book consumers
   are gated on `ext_session` / `ext` (checked each call site), so in the regular session the
   book only serves the broker's stale-quote fallback.

## Paper behaviour changed

- A regular-session paper order whose FMP quote is stale now FILLS (at the bid/ask) when the
  cycle book has a fresh quote; before it was always rejected (unless the opt-in yfinance
  fallback found a fresh trade for a reducing order).
- Entries can now fill on a stale FMP quote (within 100 bps); before they never could.
- A stale order can now wait up to 30 s for the book's `/aftermarket-quote` fetch (once per
  symbol per cycle, memoized after).

## Not verified

Whether FMP `/aftermarket-quote` returns a fresh bid/ask during regular hours (no FMP key in
this container). If it does not, the book says `ext_stale_quote`/`ext_no_quote` and the order
is rejected as before.

## Verification

See the PR body (targeted tests + `local_ci.py --profile quick`).

## Follow-up (parent review, ported from PR #1455)

- Kill switch `PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED` (default true, paper only) in
  `settings.py`, `.env.example`, `shared/env_io.py::ALLOWED_KEYS`; settings census and liveness
  regenerated after merging main.
- Session floor: `book.get(..., not_before=<today's 09:30 ET open>)`, from
  `paper_session_window(now, "pre")[1]`; None (holiday / unknown calendar) → no fill,
  `ext_window_unknown`.
- Reject reason suffix `; quote book: <why>` when the book cannot rescue the order
  (`extended_quotes` codes, or `entry_drift` for the 100 bps entry bound).
