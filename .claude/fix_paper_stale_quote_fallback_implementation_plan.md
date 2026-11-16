# Implementation plan: fall back to yfinance when FMP's paper-fill quote is stale

**Problem.** FMP's `/quote` for ET has been frozen at 2026-10-16 ($20.245) while yfinance
shows ET trading normally (about $19.21, NYSE Texas listing). `FMPPaperBroker` rejected every
hourly RISK REDUCE close of the open `main_pipeline` ET paper position with "quote is
2671118s old (max 900s)".

**Approach (opt-in, default off per the default-value policy for execution behavior):**
1. `data/market_data.py::YFinanceProvider.get_latest_trade(symbol)` returns
   `(close, bar_start_utc)` from today's 1-minute bars. It uses the real bar timestamp (not
   the fetch time) and returns `None` on no data, NaN, a non-positive price or an error.
2. `FMPPaperBroker._fresh_fallback_price`: when the FMP quote is stale or has no timestamp
   and `PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED` is on, fill at the yfinance close only if the
   bar is within `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`. Otherwise reject as before. Every
   fallback fill logs a WARNING.
3. Settings field plus an `.env.example` entry; regenerate liveness and census.
4. Docs: `docs/architecture/execution.md`, `docs/architecture/testing.md`, a new
   `docs/known_issues/fmp_quote_frozen_paper_close_rejected_2026_11_16.md` and its README
   index entry.
5. Tests: `tests/test_fmp_paper_broker_stale_quote_fallback.py`.

**Feature freeze.** This is a bug fix: the paper ledger couldn't close a position. The
operator approved it in session on 2026-11-16.
