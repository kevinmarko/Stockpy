# Queue drain: skipped orders spend no pacing slot (walkthrough)

Follow-up to #1647 (free-cash pre-check). Live 15:09 ET cycle on 21300c23: 25 BUYs skipped, 0 quotes, 0 "Insufficient
funds", but the execution step only went 167.6 s -> 160.6 s, because the live priority-queue drain paced each order
before the pre-check ran.

Change (`main_orchestrator.py::_execute_broker_orders`):
- `_presubmit_skipped(intent, entry_sector)` holds the three pre-submission checks (entry budget, sleeve-short
  collateral, free cash) and their records, unchanged in content.
- `_submit_and_log(..., prechecked=False)` runs it first unless the caller already did.
- The queue drain pops, runs `_presubmit_skipped`, then `wait_for_slot()` only for an order it submits.

Order is unchanged (no pushes during the drain; heap order). Inline path unchanged.

Verification: new test fails on origin/main (3 slot waits, 13.5 s of real sleep) and passes after (0.14 s);
488 passed across the execute-broker-orders family, entry_rule_arms, main_orchestrator, forward tests and the
priority-queue tests; `local_ci --profile quick` (PR body).
