# Task tracker: main_buy_cash_precheck

- [x] Tests first (fail on origin/main): free-cash skip, under-cash submit, margin boundary, SELL frees cash, NaN price / buying power, entry_rule_arms parametrization
- [x] `_CASH_PRECHECK_MARGIN`, `free_cash` seed, pre-check in `_submit_and_log`, budget update, per-cycle summary (main_orchestrator.py)
- [x] `insufficient_cash` in `BROKER_FAILURE_REASONS`
- [x] Docs: execution.md, known issue + README row
- [ ] Gate: targeted tests, local_ci quick (see PR)
- [ ] Deploy in an idle gap and verify the summary line (operator)
