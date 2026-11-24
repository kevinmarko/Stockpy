# Rule-study auto-adoption: task tracker (Stage 3)

Plan: `.claude/rule_study_promotion_implementation_plan.md` (Stage 3 of
`.claude/s3_entry_rule_arms_implementation_plan.md`, approved 2026-11-24). Stage 2 merged as #1347.

- [x] Settings `RULE_STUDY_AUTO_ADOPT_ENABLED`, `PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER`; keysets, env_io, census (lead)
- [x] `rule_studies.paper_regime_floor`; S3 control check and shadow read the effective paper floor (lead)
- [x] Paper floor rescale of main_pipeline paper BUY rows, `tests/test_paper_regime_floor.py` (lead)
- [x] Promotion module, audit store, CLI, tests, conftest isolation (B1, Sonnet); allowlist, derivation and rollback reviewed by the lead
- [x] Daily rule-evidence timer runs the promotion after the report
- [x] Docs: experiments S2/S3, execution, testing, RUNBOOK §3.21, CLAUDE/AGENTS, history
- [x] Review wave 1 (data pipeline, bugs/safety, decision maths); fix verified findings
- [x] Review wave 2; fix verified findings (recovery race, fresh view, unreadable audit, 30-session expiry, sleeve note, repeat alerts, timing note, S3 baseline settings, paper veto row test)
- [x] End-to-end test: adoption → daemon refresh → paper orders; rollback; kill flag
- [ ] `make local-ci` green; PR; merge; sync; reload the timer plist; restart the daemon
- [ ] Live check: `scripts/rule_study_promotion.py --dry-run` says no frozen read for S2 and S3
