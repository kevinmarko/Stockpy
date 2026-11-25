# Paper stale-exit pricing off the extended-hours quote book: implementation plan

Source: the proposal in PR #1430 ("price stale exits off the ExtendedQuoteBook"). The operator asked
for it to be built in this session ("build the ExtendedQuoteBook stale-exit pricing proposal"); that
proposal is the reviewed plan, and this file writes it down.

## Problem
In regular hours, `FMPPaperBroker` rejects any fill whose FMP `/quote` is older than
`PAPER_FILL_MAX_QUOTE_AGE_SECONDS` (900 s). For a thin name FMP's `/quote` can stay frozen for hours,
so a `main_pipeline` exit is rejected every cycle (2026-11-21..25: `sell CRAC` 8 times, quotes
3.7–5.2 h old). The opt-in yfinance fallback (on in the live runtime-flags store since 11-16) did not
help: it needs a recent *trade*, and a thin name may not print for hours. A bid/ask *quote* can be
fresh without a trade.

## Change (paper only)
1. `execution/fmp_paper_broker.py`
   - New constructor kwarg `stale_exit_quote_book` (an `ExtendedQuoteBook`). It is separate from
     `quote_book` so an extended-hours order is still only ever priced off the cycle's shared book.
   - In the regular path, after the FMP quote is found stale and only when the order
     **reduces an existing position** (`_reduces_existing_position`, unchanged):
     try the book first, then the existing yfinance fallback.
     - The book's own checks apply: fresh within `PAPER_EXT_MAX_QUOTE_AGE_SECONDS`, spread within
       `PAPER_EXT_MAX_SPREAD_BPS`, not crossed, displayed size not 0, printed at or after today's
       09:30 ET (`paper_session_window(now, "pre")[1]`; a non-trading day or unknown calendar → no
       rescue).
     - Its age is also re-checked against `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` after the fetch.
     - Price: SELL of a held long at the **bid**, BUY covering a held short at the **ask**.
       The cost model gets `spread_paid=True` (the half-spread is already in the price).
     - The fill's `quote_context` = `{"session": "regular", "price_source":
       "stale_exit_quote_book", "fmp_quote_reason", bid, ask, sizes, quote_ts, quote_age_s,
       spread_bps, fill_side}`, so the closed trade's `exit_context_json` records it.
       `order_kind` stays NULL so session analytics still read the order as regular.
     - No book, setting off, no usable quote, or any error → unchanged: yfinance fallback, then
       the stale reject. The reject reason now names the book's verdict (`...; quote book:
       ext_stale_quote`) so `paper_stuck_exits` shows why a rescue failed.
   - Entries and adds keep the rejection (they were sized and risk-gated on the frozen price).
2. `main_orchestrator._execute_broker_orders`: the regular-hours main_pipeline broker gets its own
   `ExtendedQuoteBook()` as `stale_exit_quote_book` while the setting is on. Sleeves and manual
   orders are unchanged.
3. Setting `PAPER_FILL_STALE_EXIT_QUOTE_BOOK_ENABLED` (bool, default **True** per the default-value
   policy; paper only), in `settings.py`, `shared/env_io.py` `ALLOWED_KEYS` and `.env.example`;
   regenerate the settings census and liveness artifacts.

## Not changed
Robinhood queue, risk gate decisions, kill switch, `DANGEROUS_KEYS`, real-money defaults, the
extended-hours path, entries.

## Unknown, disclosed
Whether FMP `/aftermarket-quote` returns a fresh bid/ask during **regular** hours is not recorded
anywhere in this repo and could not be checked live (the change was built after the close). If it
does not, the rescue never fires and every reject reads `quote book: ext_stale_quote`: behavior is
then exactly today's. The first regular session will show which.

## Tests
- New `tests/test_fmp_paper_broker_stale_exit_quote_book.py`: rescue at bid/ask, quote_context and
  exit-context tagging, spread_paid, entries still rejected, stale/wide/no-quote book → reject with
  the book reason, setting off → reject, no book → reject, book error → reject, book first then
  yfinance, a pre-09:30 print rejected, orchestrator wiring.
- Existing: the `test_fmp_paper_broker*.py` family, `test_order_manager_*`, the snapshot/stale
  reject tests, settings census/liveness, env_io.
- Gate: `scripts/local_ci.py --profile quick` (runtime code).

## Docs
- `docs/known_issues/paper_stale_quote_reject_log_spam_2026_11.md`: "Not done" becomes done.
- `docs/known_issues/fmp_quote_frozen_paper_close_rejected_2026_11_16.md`: note the book-first rescue.
- `docs/architecture/execution.md`: broker bullet.
- `.claude/paper_stale_exit_quote_book_pricing_{task,walkthrough}.md`.
