# Forward-test sleeves skip the regime gates: task tracker

- [x] `execution/risk_gate.py`: public `ALL_CHECK_NAMES`
- [x] `execution/order_manager.py`: `risk_skip=` (validated at construction, passed to `run_all(skip=)`)
- [x] `execution/forward_test_sleeves.py`: `SLEEVE_SKIPPED_RISK_CHECKS`, `sleeve_risk_skip()`, report `skipped_risk_checks`, INFO log
- [x] `settings.py` `FORWARD_TEST_SKIP_REGIME_GATES=True`; `shared/env_io.py` ALLOWED_KEYS; census + liveness regenerated
- [x] `pilots/forward_tests.py` passes `skipped_risk_checks` (null before any cycle)
- [x] Webapp: types, mock, Paper sleeves panel line, help text, vitest
- [x] Tests: sleeve orders pass both regime vetoes; setting off restores each; daily loss + global kill switch still block; short-opening SELL skip at the gate; OrderManager skip plumbing + unknown name; main_pipeline OrderManager has no risk_skip (AST)
- [x] Docs: execution.md, testing.md, HOW_TO_GUIDE §11
- [x] `make local-ci` green (all 9 run steps PASS), independent review (no defects; 3 minor points fixed)
- [ ] PR, merge, daemon restart, next in-hours cycle checked
