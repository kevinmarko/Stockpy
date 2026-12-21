# Lab sleeve cycle speed: task tracker

Plan: `.claude/lab_sleeve_cycle_speed_implementation_plan.md` (operator approved 2026-12-20, both fixes).

- [x] Profile the live log (warm weekday cycles 12-14..12-18): lab sleeves 225-394 s at 10:16 and 11:16
- [x] Fix 1: `_settled_after_fills` marks a fill day done in the cycle that fills it (`settled_in_cycle`)
- [x] Fix 2: `FMPProvider.peek_quote_payload`, `CompositeProvider.peek_recent_fmp_quote`,
      `FMPPaperBroker.get_planning_quote` / `_validated_quote_price`; the prelude uses them and records `quotes_reused`
- [x] Tests: `tests/test_lab_sleeve_cycle_speed.py` (36), mutation-checked (both fixes' tests fail when the fix is broken)
- [x] Related suites: lab sleeves, cycle quote reuse, paper broker quote tests, module/rule-arm/forward-test sleeves (1063 passed)
- [x] Docs: known issue addendum, `docs/architecture/execution.md`, `docs/architecture/testing.md`, `docs/experiments/lab_README.md`
- [x] Quick gate `make local-ci ARGS="--profile quick"`: lint, webapp typecheck/test/build, bandit PASS; ml steps skipped
- [ ] PR, merge, deploy (ask first), profile the next weekday's 10:16 and 11:16 cycles
