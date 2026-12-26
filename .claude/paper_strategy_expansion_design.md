# Paper strategy expansion: design

Approved by the operator on 2026-12-22 (chat), with "start with the options recorder and agent test".

**Why.** Find strategies that work without using real money, try options, and learn whether an AI agent's
stock picks add anything. **Success** = honest evidence, not a winner. **Failure** = a number that looks
real and isn't, or any path from this work to a real order.

## Parts, in order (one PR each, two independent reviews each)
1. **Options recorder + shadow book** (this build). Study O1.
2. **Agent paper test** (this build). Study A1.
3. Three stock strategies (profitability + low issuance, cash profitability, declining volume) on a shared
   declarative recipe. Must disclose that candidates were chosen after seeing 2005-2025 returns (206 signals screened).
4. Automated 3-month / 12-month reads (first due 2027-02-26) and one blind-aware results page.

## Constraints
- Paper only. No Robinhood tool, queue, flag or credential is touched. `ROBINHOOD_EXECUTION_MODE` gets no new value.
- Nothing here reaches the paper track record, Kelly, `transactions_store` or main_pipeline's risk context.
- Data: FMP or yfinance only. A missing value is None with a reason, never a guess (CONSTRAINT #4).
- Comparisons between arms are not shown before their read date (lab rule "no peeking").
- Ships on (features-ship-on rule); each part has one off switch.

## Approaches considered
- Agent test: (A) mirror the pipeline's queue: small, but measures the preflight code. **(B) agent picks vs a
  no-agent twin: chosen**, because the difference is the agent's contribution.
- Options: (A) paper orders now: the broker has five known defects (premium-only collateral, unreserved
  collateral, caller-supplied prices, no strategy id, no live expiry settlement). (B) backtest on modelled IV:
  invented prices. **(C) record real quotes and run a no-cash shadow book: chosen.**

## Known limits, accepted
- Yahoo option quotes are delayed and carry no bid/ask timestamp. Early assignment is not modelled.
- A year tests fills, costs and drawdown behaviour, not edge.
- Agent decisions need the operator's Mac awake with Claude Code signed in; a missed day opens nothing in either arm.
