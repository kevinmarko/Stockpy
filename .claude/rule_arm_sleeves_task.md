# Rule-arm paper sleeves: task tracker

Plan: `.claude/rule_arm_sleeves_implementation_plan.md` (Stage 2 of
`.claude/s3_entry_rule_arms_implementation_plan.md`, approved 2026-11-24). Stage 1 merged as #1346.

## Stage 2: paper arm sleeves
- [x] Plan, checkpoint values and the arm-A sleeve amendment (lead)
- [x] Runner `execution/rule_arm_sleeves.py` and `tests/test_rule_arm_sleeves.py` (B1, Opus)
- [x] Report: the exploratory `sleeves` block in `execution/rule_study_read.py` and its tests (B2, Sonnet)
- [x] Settings `RULE_ARM_SLEEVES_ENABLED` / `RULE_ARM_SLEEVE_CASH` / `RULE_ARM_MAX_ACCOUNT_FRACTION`, regenerated census and liveness (lead)
- [x] `RuleArmSleeveStep`, universe source `_rule_arm_sleeve_symbols`, macro DTO hand-off (lead)
- [x] Docs: execution, testing, CLAUDE/AGENTS, `docs/experiments/s3_entry_rules.md`, history, walkthrough (B3, Sonnet)
- [x] Isolation tests end to end (`tests/test_rule_arm_sleeve_isolation.py`)
- [x] Review wave 1 (3 reviewers: data pipeline, bugs/wiring, maths); fix verified findings (runner 86b18f5ad, lead cc24e5801, fixed sizing base 607334de3, sleeve read rebuilt bd7a92d7a)
- [x] Docs updated for the wave-1 behaviour (D/E not run, sizing base and scale, reserve, arm-A seeding, real clock, capacity log, sleeve read and its separate freeze, step after ModuleSleeveStep)
- [x] Review wave 2 (3 fresh reviewers); fix verified findings (lead 3c45bb4c1, runner 9dbe58c2c, read 46da36e86)
- [ ] `make local-ci` green (table pasted in the PR)
- [ ] PR, merge, sync the main checkout

## Deploy
- [ ] Restart the daemon after the merge
- [ ] Live check during the next regular session: `paper_orders` / `paper_positions` by `strategy_id LIKE 'rulearm/s3_entry_rules/%'`; rule-arm gross under the 30% backstop; `feature_freeze_status` count unchanged
