# Forward-test sleeves skip the regime gates: walkthrough

## Why
The sleeves' first in-hours cycles (2026-11-23) planned 4 SPY orders (TSMOM buy, MACD_LongShort
short, RSI14 OversoldLong and LongShort buys). At 10:09 ET the daily-loss gate blocked them; that
was a bad start-of-day equity file ($100,000 written at 08:09 ET by something other than the
daemon, real equity $94,594), and the file was removed. At 10:18 ET the HMM regime gate blocked
them (`risk-off=1.000 > 0.80`). The sleeves measure each strategy as backtested; no backtest has a
regime veto, so with it the paper record measures the veto. Operator decision: sleeves skip the
regime vetoes, keep everything else.

## What changed
- `OrderManager(risk_skip=...)` forwards named checks to `PreTradeRiskGate.run_all(skip=...)`
  (the mechanism the Robinhood queue already uses). Unknown names raise at construction. Default
  `()` = unchanged for every other caller; main_pipeline passes none (AST-pinned).
- Sleeves build their OrderManager with `risk_skip={"hmm_regime", "macro_kill_switch"}` while
  `FORWARD_TEST_SKIP_REGIME_GATES` (new, default True) is on. Still enforced: global kill switch
  (OrderManager + `kill_switch_halt`), `daily_loss_limit`, `market_hours`, `max_order_rate`,
  position size / heat / correlation on the sleeve-only context, and the sleeves' 30% gross cap.
- The report, targets file and `GET /strategy/forward-tests` carry `skipped_risk_checks`; the
  Paper sleeves panel states "Regime gates skipped for sleeves: HMM regime, macro kill switch."

## Disclosed consequence
The macro kill switch also fails closed on missing FRED data; sleeves no longer stop for that.
They read only SPY closes, so there is nothing for that fail-closed to protect.

## Changed default (paper only)
`FORWARD_TEST_SKIP_REGIME_GATES=True`: sleeves now trade through an HMM risk-off / macro kill
switch reading. `false` restores the old behavior. No real-money path is touched.
