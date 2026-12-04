# Strategy phase timings: task tracker

- [x] Generalise `_PhaseClock`; add `_StrategyPhaseClock` and the `_strategy_phase_timed` decorator
- [x] Add spans to `StrategyEvalStep.run` (8 buckets, 8 feed sub-spans)
- [x] New test file `tests/test_strategy_eval_step_phase_timings.py`
- [x] cycle-profile parser, render, JSON and diff; SKILL.md; tests
- [x] Docs: signal-engines.md, testing.md
- [x] Fail-first: new tests fail on origin/main sources
- [x] Targeted tests green
- [x] `scripts/local_ci.py --profile quick`
- [x] Commit and push `strategy-phase-timings` (no PR, no merge)
