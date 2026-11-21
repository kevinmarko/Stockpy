# validation-gate-trading-scope — task tracker

Plan: `.claude/validation_gate_trading_scope_implementation_plan.md` (operator chose A + B, 2026-11-21).

- [x] `execution/validation_owner.py` — resolver (live config → replay variant → family + own-variant gate), fail closed, never raises
- [x] `tests/test_validation_owner.py` (46)
- [x] `execution/risk_gate.py::minimum_validation_check` never blocks a SELL + 3 tests
- [x] `RISK_GATE_VALIDATION_OWNER_ENABLED` (default False, DANGEROUS_KEYS) wired in settings / env_io / settings_domains / settings_keysets / webapp mock.ts
- [x] `main_orchestrator._pipeline_validation_reports` (once per cycle) + `tests/test_pipeline_validation_owner_wiring.py` (9, golden order lists)
- [x] Preflight: scoped `validation_reports`, warning-only `validation_reports_research`, staleness-only alert routing + JSON `research`, advisory auto-skip entry, `check_no_unexpected_risk_blocks` docstring
- [x] `tests/test_preflight.py` rewritten classes + `TestValidationReportsTradingScope`
- [x] Regenerated `docs/settings_field_census.{json,md}`, `docs/settings_liveness.json`, CLI manifest + zsh completion
- [x] Revert check: every new/changed test fails against the pre-fix source
- [x] Docs: RUNBOOK §3.4/§5.4/advisory note, HOW_TO_GUIDE (preflight table, minimum_validation, validation section), GO_LIVE_CHECKLIST, architecture/execution.md, AGENTIC_TRADING_SAFETY_FRAMEWORK, known issue + index row, architecture/testing.md
- [x] Fixture demo of PASS / FAIL / research warning
- [ ] `make local-ci ARGS="--profile pr"` → table in PR
- [ ] Draft PR, self-review, merge, sync
- [x] Rebased onto #1249 (features ship on): live config now matches no variant; operator chose flag off + follow-up variant
- [ ] Follow-up PR: register V3X (calibrated + caps + stop + run-up) in `validation/paper_rules_replay.VARIANTS`
- [ ] Operator (Mac): replay incl. V3X, then `python scripts/preflight_check.py` → flip the flag once the live variant passes
