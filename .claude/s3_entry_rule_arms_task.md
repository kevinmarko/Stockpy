# Paper rule-testing loop: task tracker

Plan: `.claude/s3_entry_rule_arms_implementation_plan.md` (approved 2026-11-24, as written).

## Stage 1: S3 shadow entry-rule arms
- [x] Shared contract: `EntryArmProfile`, the S3 registry entry, and the `rule_regime` and HMM p fields (lead)
- [x] Regime-veto verdict and HMM p per candidate; candidate hand-off to RuleShadowStep (lead)
- [x] Arm entry simulator, entry-study legs and the `weight` column (B1, Opus)
- [x] Entry-study pause, decision-log columns and the report's entry branch (B2, Sonnet)
- [x] Pre-registration `docs/experiments/s3_entry_rules.md` (B3, Sonnet)
- [x] Would-be weight for rule-withheld BUYs; pause S3 under the priority queue (lead, from B1's findings)
- [x] Docs: execution, testing, history, CLAUDE/AGENTS
- [ ] Port the report's entry branch into `execution/rule_study_read.py` once the UI PR-1 lands
- [ ] Fable pre-PR review; fix the findings
- [ ] `make local-ci` green, PR, merge, sync the main checkout

## Stage 2: paper arm sleeves
- [ ] Plan checkpoint: read sleeve cash use and set `RULE_ARM_SLEEVE_CASH` / `RULE_ARM_MAX_ACCOUNT_FRACTION`
- [ ] `execution/rule_arm_sleeves.py` (B1, Opus), wiring, isolation tests, docs, local-ci, PR

## Stage 3: auto-adoption
- [ ] Paper-only `PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER`
- [ ] `execution/rule_study_promotion.py`, the audit table, rollback script, push alert and kill flag
- [ ] Tests, docs, local-ci, PR

## Deploy
- [ ] Restart the daemon after each merge; live check of `rule_shadow_legs` by arm after one session
