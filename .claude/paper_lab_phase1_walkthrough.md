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

## Code review fixes (2026-11-25, before any backtest data was read)

A code review of PRs 1394, 1399 and 1404 for bugs, speed and math found
these in the L1 code; each has a test that fails without the fix.

- Gate: one configuration per arm makes the harness's PBO 0 by construction,
  so the lab gate reports PBO as not measurable (`harness_pbo` kept).
- Crash filter: reads SPY's as-traded close (its price level), not the
  dividend-adjusted series.
- Costs: trades are priced at the as-traded close for the cost model, so
  per-share fees count real shares; adjusted closes stay the returns source.
- Arm summaries cover the comparison window only.
- Degenerate-std guard (`< 1e-12`) in `realized_vol` and `managed_exposure`.
- `--bars-cache` without `--end` reuses an earlier day's cache.
- Speed: `simulate_book` builds its session set once, not per fill.

Dated notes: `lab_README.md` and `l1_momentum.md`.

## Second review pass (2026-11-25)

A second review, of the fixes themselves, found five smaller gaps:

- Gate line says it is read on DSR, Sharpe and max drawdown (`gate_basis`).
- `--bars-cache` without `--end` reuses only a cache also made without `--end`.
- The terminal read prints the bars' date range.
- Cost prices: as-traded close carried up to 5 sessions, then the adjusted
  close, counted in `cost_price_fallbacks`.
- Window summaries count the book held on the window's first day.
