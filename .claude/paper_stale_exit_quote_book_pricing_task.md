# Paper stale-exit pricing off the quote book: task tracker

- [x] Branch `paper-stale-exit-quote-book-pricing` from origin/main
- [x] Plan written (`.claude/paper_stale_exit_quote_book_pricing_implementation_plan.md`)
- [x] `FMPPaperBroker(stale_exit_quote_book=...)` + `_stale_exit_book_fill` (book first, then yfinance)
- [x] Reject reason names the book's verdict (`; quote book: <reason>`)
- [x] main_pipeline regular-hours broker gets a private book
- [x] Setting `PAPER_FILL_STALE_EXIT_QUOTE_BOOK_ENABLED` (default on) in settings, env_io, .env.example
- [x] Census + liveness artifacts regenerated
- [x] Tests: new file (26), updated wiring test; run on main's broker (25 fail) and after (all pass)
- [x] Docs: two known-issue write-ups, README row, architecture bullet
- [x] Quick gate, draft PR
