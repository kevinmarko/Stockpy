# Options recorder and shadow book (O1): walkthrough

One new daemon step, `OptionsShadowStep` (after `LabSleeveStep`): snapshot, closes, settle, exit, enter.
No orders. Its own database. Off switch `OPTIONS_SHADOW_ENABLED` (default on).

## Where the build differs from the plan

- SPY bid/ask come from the chain's `underlying` payload, not the platform quote: the FMP quote has no bid/ask.
  `quote_fn` can still override it.
- Raw close: `YFinanceProvider.get_raw_daily_close` (`auto_adjust=False`), captured from 16:30 ET, not 16:00,
  because Yahoo lags. Missed expiry closes are backfilled.
- The control is marked at the official close at expiry (no bid exists then).
- A spread still open at expiry is settled at intrinsic.
- Trades are decided only on a snapshot at most 20 minutes old.
- Held strikes are kept even outside 75% to 115% of spot.
- `option_shadow_runs` has a `phase` column (entry, exit): both can happen in one session.
- The dividend parse is copied: `execution.paper_corporate_actions` imports the paper store.

## Live check (2026-12-22, one read)

yfinance 1.5.2 `option_chain().underlying` carries `regularMarketPrice`, `regularMarketTime`, `bid`, `ask`.
SPY's `Close` (719.14 on 12-17) differs from `Adj Close` (716.80) across the 12-18 ex-date.

FMP `/treasury-rates` for 2026-12-15 to 12-22 (one connector read, 12-22): rows with `month1` in percent, newest
2026-12-21 (4.31).

## After the reviews

- Trade states: `open`, `exited` (exit prices final, arm free), `closed` (dividends, financing, P&L).
- A missing short rate blocks the entry instead of leaving it to fill later: delta cannot be solved without a rate,
  and a rate read in the last 7 days covers a short FMP outage.
- `option_shadow_runs` also holds arm `recorder`, phase `snapshot`: `rejected`, then `stored` or `missed`.
- Every session since the first recorded one gets an outcome, also after days with the daemon off.
