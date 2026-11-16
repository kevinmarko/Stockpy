# Task: yfinance fallback for a stale FMP paper-fill quote

- [x] `YFinanceProvider.get_latest_trade` (real 1-minute bar timestamp)
- [x] Broker fallback, held to the same age limit; fails closed
- [x] Setting `PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED` (default False), `.env.example`, census and liveness
- [x] Tests (14 new; the broker and market_data suites pass)
- [x] Docs (execution, testing index, known issue)
- [ ] `make local-ci`
