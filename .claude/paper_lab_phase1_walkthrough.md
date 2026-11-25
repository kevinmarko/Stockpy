# Paper lab phase 1: walkthrough

## What a run does

1. Reads candidate symbols (every symbol in `price_bars`) and VIX from the
   local database with SQLite `mode=ro`; drops the reviewed ETF list.
2. Fetches two FMP bar variants per symbol (dividend-adjusted for returns,
   non-split-adjusted for the universe rule).
3. Rebuilds the 500-name universe at each month end with the phase 0 rule.
4. Builds four books, each $5,000, net of per-trade costs:
   raw (top 20%), managed (band plus vol scaling plus crash filter),
   control (100 random names), band_only (exploratory).
5. Prints d_t = managed minus raw with its one-sided p, the 2015+ check,
   rho, the detectable Sharpe gain, each arm's Sharpe and drawdown, and each
   arm's harness gate result.
6. With `--freeze`, saves `OUTPUT_DIR/lab_studies/l1_momentum_backtest.json`
   once; later `--freeze` runs print that file instead of recomputing.

## Reading the output

- "one-sided p" below 0.05 with the managed gate passing is the backtest
  half of L1's adoption rule. The paper half comes after 12 months.
- "detectable Sharpe gain" says how small an effect this backtest could see.
  A non-significant result with a large detectable gain is "underpowered",
  not "no effect".
- Exit code 2 means look closer: an arm failed the gate, or a month's
  universe was short of 500 names.

## Safety

No orders, no sleeves, no Pilot or settings changes, no writes to the trading
database, no validation-history rows. The only file written is the frozen
read, and only on request.
