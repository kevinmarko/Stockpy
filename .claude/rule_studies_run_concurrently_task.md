# Rule studies run concurrently: task tracker

- [x] Cap 5 and S5 `waits_for` removed (`execution/rule_studies.py`)
- [x] S5 `control_keys` = exit-rule keys only (`execution/rule_study_promotion.py`)
- [x] Adopted alert names the studies it pauses (`_pauses_note`)
- [x] Queue docstring (`execution/rule_study_queue.py`)
- [x] Webapp mock fixtures and `RuleTests.test.tsx`
- [x] Existing tests updated (cap-2 mechanism via `cap_two`; real-queue pins rewritten)
- [x] New regression tests (queue activation, S2/S5 interaction, acyclicity, alert, fail-soft)
- [x] Docs: s3/s4/s5/s6 dated notes, experiments README, RUNBOOK 3.27/3.31, architecture/execution.md
- [x] Targeted tests, webapp typecheck and vitest, `local_ci.py --profile quick`
- [ ] Not built by decision: `run_rule_shadow` per-study try/except (advisor change 6)
