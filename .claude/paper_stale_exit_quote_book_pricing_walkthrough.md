# Paper stale-exit pricing off the quote book: walkthrough

## What changed
- `execution/fmp_paper_broker.py`
  - New kwarg `stale_exit_quote_book`, separate from `quote_book`.
  - New `_stale_exit_book_fill(intent, max_age, fmp_reason)`: blocking, never raises. It returns
    `((price, quote_context), None)` or `(None, why)`. It needs a book and the setting on; the
    session floor is today's 09:30 ET (`paper_session_window(now, "pre")[1]`, None on a holiday
    or an unknown calendar → `ext_window_unknown`, no fetch). It calls
    `book.get(..., wait_seconds=FILL_QUOTE_WAIT_SECONDS)`, checks the bid/ask, and re-checks the
    age against `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` after the fetch.
  - The stale branch's worker-thread `_fallback` now returns `(price, quote_context, book_why)`:
    the book first, then `_fresh_fallback_price` (yfinance, still opt-in), both only when
    `_reduces_existing_position`. A book fill sets `quote_context` and `spread_paid=True`. A book
    verdict is appended to the reject reason.
- `main_orchestrator._execute_broker_orders`: the regular branch builds
  `FMPPaperBroker(stale_exit_quote_book=ExtendedQuoteBook() or None)`. The book fetches nothing
  unless an exit is rejected as stale.
- `PAPER_FILL_STALE_EXIT_QUOTE_BOOK_ENABLED` (default True) in `settings.py`, `shared/env_io.py`
  and `.env.example`; census and liveness artifacts regenerated.

## Behavior that changes on `git pull` (paper only)
- A main_pipeline exit or short cover with a stale FMP `/quote` can now fill at the book's
  bid/ask in regular hours, where before it was rejected.
- With the yfinance fallback on (the live runtime-flags store has it on), such an exit is priced
  at the book's bid when the book has a usable quote, instead of at yfinance's last trade. That
  is a slightly lower, more realistic exit price.
- A stale reject's message gains `; quote book: <reason>` when a rescue was tried.

## Evidence
- New tests, against `origin/main`'s broker: 25 failed, 1 passed (the default-value test). Most
  fail because main's broker does not accept the `stale_exit_quote_book` kwarg.
- After: all pass. The updated wiring tests in `test_execute_broker_orders_extended.py` pass, and
  the 87 test files referencing the broker, the orchestrator broker step, extended quotes,
  env_io or stale quotes pass (numbers in the PR).
- Settings census and liveness freshness tests: 57 passed after regeneration.

## Unknown
Whether FMP `/aftermarket-quote` is fresh during regular hours. If it is not, the rescue never
fires and behavior is as before; the reject reason and `paper_stuck_exits` will say
`quote book: ext_stale_quote`.
