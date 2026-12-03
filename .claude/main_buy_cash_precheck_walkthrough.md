# Walkthrough: main_buy_cash_precheck

Problem: main_pipeline BUYs sized on equity were submitted with about $739 free cash and rejected by the store, burning pacer
slots, risk-gate slots and FMP quotes each cycle.

Change: `main_orchestrator.py::_execute_broker_orders` seeds `free_cash` from `account.buying_power` (when no sleeve-short budget
applies) and skips a BUY as `insufficient_cash` before submission when its cycle cost less a 10% margin exceeds it. Earlier
fills adjust the budget via `_fill_cash_delta`. One summary WARNING per cycle. `entry_rule_arms.BROKER_FAILURE_REASONS` gains
`insufficient_cash`.

Not changed: sizing, Kelly, caps, order, the sleeve-short path, Robinhood queue, advisory path. No new setting.

Verification: new tests in `tests/test_execute_broker_orders.py` and `tests/test_entry_rule_arms.py` (failing before, passing
after); full results in the PR.

Open edge: a BUY that closes an existing short is bounded by cash, not buying_power; main_pipeline is long-only so it is not
expected to occur, and the margin is not meant to cover it.
