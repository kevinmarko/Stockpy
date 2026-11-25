# Strategy forward-test sleeves — walkthrough

## Why
Operator, 2026-11-22: "we should be using the paper trading as way to test all our strategies."
Only `main_pipeline` traded on the paper ledger; the registered strategies were backtest-only and
the Report Card's Actual column had nothing for them.

## What
- **Positions from the backtest itself.** Each of the 8 SPY timing adapters in
  `scripts/refresh_validations.py` takes `return_positions=True` and returns the exact position series
  its backtest multiplies (`.shift(1)`) by the next day's return. Deviation from the plan: the plan
  said to move these into `validation/spy_timing_positions.py`; returning them from the adapters keeps
  one copy of each strategy's logic, so paper and backtest cannot drift. The daemon imports the script
  lazily (~1.2 s once, no ML libraries). Backtest output was compared bit-for-bit before/after on
  synthetic and real SPY history.
- **16 sleeves** (`execution/forward_test_ids.py`): `"<pilot-or-registry-name>/<variant>"`.
- **`execution/forward_test_sleeves.py`** (named so it doesn't match the `*_test.py` test-file
  pattern that pytest and the settings scanners skip): target = position at the last completed bar;
  sleeve equity = `FORWARD_TEST_SLEEVE_CASH` + realized + unrealized; rebalance band; flat/flip always
  trade; gross cap; once per session; negative exposure → cash-collateralised short
  (`OrderIntent.allow_short`, set only by sleeves).
- **`StrategyForwardTestStep`** after `BrokerExecutionStep`, same gates, bounded by
  `PIPELINE_STEP_TIMEOUT_SECONDS`, writes `OUTPUT_DIR/forward_tests/forward_test_targets.json`.
- **Isolation:** bridge exclusion (Kelly + scoring Edge Ratio stay main_pipeline's), main-pipeline
  `RiskContext.open_positions` excludes sleeves, freeze counts only `main_pipeline`.
- **Reporting:** `GET /strategy/forward-tests`, Report Card Actual groups sleeve trades under the Pilot,
  webapp Paper sleeves panel.

## Disclosed limits
- Fill timing: the backtest earns close-to-close; a sleeve fills at the FMP quote when the cycle runs.
  Sizing uses the last completed close.
- Shared account: sleeves use the paper account's cash (main_pipeline trades first each cycle; total
  sleeve gross ≤ 30% of equity) and the account-level daily-loss check sees their P&L.
- The sleeves' risk gate has its own 10-orders/minute budget; extra rebalances wait a cycle.
- A Pilot's Actual column mixes its variants; the panel splits them.
- Real-SPY dry run on 2026-11-22 (last bar 11-20): TSMOM +0.63, MACD long/short −1.00, both RSI14
  oversold longs +1.00, the rest flat. About $7.3k gross on the first in-hours cycle.

## Phase 2
EDGAR PIT 10-name strategies (feasible next), `pairs_trading`, `forecast_direction_arima_hw`, and the
cross-sectional / ML strategies (need ~100–500 names of bars per day, or return a `strategy_fn`).
Pre-existing, not changed here: the MCP `execute_paper_trade` tool writes straight into
`transactions_store` (the Kelly feed) with a caller-chosen strategy.


## Follow-up fixes (2026-11-23, `fix-sleeve-short-risk-gate`)

See `.claude/fix_sleeve_short_risk_gate_walkthrough.md`. In short: the risk gate now judges a
sleeve's short-opening SELL like a new long and lets its buy-to-cover through
(`risk_gate._increases_risk`); a flip whose open was rejected retries that session; the runner's
synchronous work runs off the event loop and the SPY top-up is cached per session; sleeve short
collateral (+5% cushion) is kept back from main_pipeline's BUYs and other sleeves' longs; a flip's
open no longer shares its close's `client_order_id`; the order tests use a fixed regular-hours `NOW`.
