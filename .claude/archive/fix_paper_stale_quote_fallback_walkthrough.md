# Walkthrough: yfinance fallback for a stale FMP paper-fill quote

**Evidence (2026-11-16).**
- `fmp_client.quote("ET")` returned `price 20.245, timestamp 1792179325` (2026-10-16 15:35, 31.0 days old).
- yfinance's 1-minute bars for ET were current to 21 s, at $19.21.
- yfinance reports exchange `TEX`.
- Daemon log: `rejecting ET: quote is 2671118s old (max 900s)`, once every hour.

**Why not `YFinanceProvider.get_latest_quote`?** Its `timestamp` is the fetch time
(`fast_info` has none), so it cannot prove the price is fresh. The new `get_latest_trade`
returns the last 1-minute bar's own start time instead. That overstates the age by at most
60 s, which errs on the safe side for a freshness check.

**Safety.**
- The flag defaults off. With it off, yfinance is never consulted.
- The yfinance bar must pass the same `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` limit as FMP.
- No bar, a stale bar or an error all lead to a rejection, exactly as before.
- This affects the paper ledger only.

**Disclosed, not fixed.** Paper marking (`CompositeProvider` batch quotes) still uses FMP's
frozen ET price, so ET's unrealized P&L is overstated until the position closes.

**Operator action.** Set `PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED=true`. The next hourly
RISK REDUCE during market hours then closes ET at the yfinance price.
