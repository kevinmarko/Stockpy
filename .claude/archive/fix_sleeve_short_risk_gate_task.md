# Task: fix-sleeve-short-risk-gate

- [x] Branch from origin/main
- [x] Verify the five review findings in code (all confirmed)
- [x] Plan: `.claude/fix_sleeve_short_risk_gate_implementation_plan.md`
- [x] 1 risk gate `_increases_risk` + tests (kill switch, soft halt, daily loss, HMM/heat/size/validation pairs; long-only unchanged)
- [x] 2 fixed `NOW` + frozen ledger clock in the forward-test tests
- [x] 3 off-target retry within the session + test
- [x] 4 `asyncio.to_thread` + per-session top-up cache + timeout test
- [x] 5 main_pipeline BUYs exclude sleeve short collateral + tests
- [x] `/code-review high` + fresh Fable reviewer; confirmed findings fixed with tests
- [x] Docs: `docs/architecture/execution.md`, `.claude/strategy_forward_test_walkthrough.md`, this walkthrough
- [ ] `make local-ci` green, PR opened with the table and the review results, merged
