# Paper-sleeve order rate (implementation plan)

Problem: `rule_arm_sleeves` took ~124 s in cycles with orders (12-21 11:11: 24 orders, sent in
groups of 9 with two 58 s gaps). The runners pace at `MAX_ORDER_RATE_PER_MIN` (10, so 9 per 61 s),
a limit set for the main account. The step takes 0.1-0.2 s when it has no orders, so this is not
the lab-sleeve problem (idle marking) that #1739 fixed. `module_sleeves` and the forward tests use
the same limit.

Plan
1. New setting `PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN` (default 60, 1-600), mirroring
   `PAPER_LAB_MAX_ORDER_RATE_PER_MIN`.
2. `sleeve_ledgers.sleeve_order_rate()`; the three runners and the routed ledger's gates pass it to
   `PreTradeRiskGate` and `RateWindowPacer`.
3. `MAX_ORDER_RATE_PER_MIN` unchanged: main_pipeline, the Robinhood queue and manual orders keep 10.
   Paper only. No sizing, selection or gate logic changes; same orders and FMP calls, sent sooner.
4. GUI allowlist, settings editor, mock parity, docs (RUNBOOK, HOW_TO_GUIDE, architecture).
5. Tests that fail on origin/main.

Rollback: set the new setting to 10.
