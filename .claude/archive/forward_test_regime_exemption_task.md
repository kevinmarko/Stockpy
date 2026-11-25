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
- [x] PR #1304 merged (4a3198e59), daemon restarted 11:01 ET, next in-hours cycle checked: 11:38 ET 2026-11-23 logged the skip, all 4 sleeve orders FILLED (TSMOM buy 1.75, MACD_LongShort sell 2.77, RSI14_OversoldLong buy 2.77, RSI14_LongShort buy 2.77 SPY at 721.55); `forward_test_targets.json` has `skipped_risk_checks: [hmm_regime, macro_kill_switch]`
