# Paper rule-testing loop: task tracker

Plan: `.claude/s3_entry_rule_arms_implementation_plan.md` (approved 2026-11-24, as written).

## Stage 1: S3 shadow entry-rule arms
- [x] Shared contract: `EntryArmProfile`, the S3 registry entry, and the `rule_regime` and HMM p fields (lead)
- [x] Regime-veto verdict and HMM p per candidate; candidate hand-off to RuleShadowStep (lead)
- [x] Arm entry simulator, entry-study legs and the `weight` column (B1, Opus)
- [x] Entry-study pause, decision-log columns and the report's entry branch (B2, Sonnet)
- [x] Pre-registration `docs/experiments/s3_entry_rules.md` (B3, Sonnet)
- [x] Would-be weight for rule-withheld BUYs (lead, from B1's findings)
- [x] Docs: execution, testing, history, CLAUDE/AGENTS
- [x] Fable pre-PR review; fixed (raw-sum sign-flip p, NaN Kelly gets no probe, arm-own stop cooldown, one write for all arms)
- [x] Review wave 1 (3 reviewers: pipeline, bugs/wiring, maths); fixed:
  - Re-registered S3 against the deployed live control (A = live; B–G change one rule each, G and C re-apply the caps the operator turned off); dropped the priority-queue pause (candidates are published in the live loop's order instead)
  - Lead: candidates in loop order, `open_at_start`, `kill_switch_active`, arm F veto mirrors `_kill_switch_forces_hold`, RuleShadowStep hand-off test
  - Sim/ledger (Opus): cycle-wide blocks, pre-study holdings from `open_at_start`, `rule_study_runs` marker + `observed_sessions`, pause WARNING, per-study universe cap, migration race, perf
  - Report (Opus): SPY market adjustment, observed sessions only, per-arm divergent weeks + NOT_MEASURED, exact sign-flip p, Holm tie-break, agreement minimum, row_lost block; pre-registration amended before the start
  - Integration: strict `observed_sessions` read in the report
- [x] Merged main (#1342, #1343); ported the S3 read into `execution/rule_study_read.py`; the API passes S3 its observed sessions and decisions
- [x] Review wave 2 (3 fresh reviewers: pipeline Sonnet, bugs/wiring Opus, maths Fable); fixed:
  - Lead: no-candidate sessions handed off, start-of-cycle kill switch via to_thread, publish only logged decisions, cap budget spent with the taken record, S3 pauses with the decision log off, entry-aware API card + single-flight cache
  - Sim/ledger (Opus): live entries S3 missed counted in every arm's caps, broker-failure cycle blocks, unmeasured markers, atomic legs+marker, fill anchor, bounded ledger read
  - Report (Opus): calendar-time beta-adjusted book (family false-ADOPT 1.0-2.3% vs 3.7-11.8%), fixed n, no results while pending, tie-break, lost-evidence guard, shared Holm order, strict missing-log rule; pre-registration amended (2026-11-24, before the start)
  - Deferred: batched closed-trade read for symbols sold this cycle; a cross-study ceiling on added universe symbols
- [x] Merge main again (#1344 webapp panels)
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
