# Rule-testing UI: task tracker

Plan: `.claude/rule_testing_ui_implementation_plan.md`. Walkthrough: `.claude/rule_testing_ui_walkthrough.md`.

## Phase 0: plan
- [x] Read the entry-decision log, the rule-study ledger, the reports, the timer and the existing panels
- [x] Write the plan, the tracker and the walkthrough stub
- [ ] Operator approval (placement, S1 drift field, PR split)

## PR-1 `rule-testing-ui-backend` (B1, Opus)
- [ ] Wait for `fix-rule-study-review-findings` to land; rebase onto `origin/main`
- [ ] Move the report code into `execution/rule_study_read.py` and `execution/entry_decision_read.py`; the scripts become thin re-exporting CLIs
- [ ] `build_report(compute_results=False)`
- [ ] `pilots/rule_studies.py` (read states, pause, never writes the frozen file)
- [ ] `pilots/entry_decisions.py` (S1 withheld until the gate, fill freshness)
- [ ] Two GET routes in `api/pilots_api.py` (read tier)
- [ ] Backend tests and the allowlist entries; the existing report tests stay green unchanged
- [ ] `honesty-auditor`, then the Fable pre-PR review
- [ ] Docs: `observability-and-apis.md`, `execution.md`, `testing.md`
- [ ] `make local-ci` table in the PR; merge; sync main

## PR-2 `rule-testing-ui-webapp` (B2 + B3, Sonnet)
- [ ] B2: types/client/mock (honest fixtures for every state), RuleStudiesPanel, EntryDecisionPanel, the Report Card section, tests
- [ ] B3: the TradeQualityControlsPanel anchor and study notes, helpContent, and the docs (`webapp-and-gui.md`, `HOW_TO_GUIDE.md`, the experiment docs)
- [ ] `api-parity-reviewer`
- [ ] typecheck clean; mock browser check (each state, console clean); live check via a worktree uvicorn on :8612
- [ ] Fable pre-PR review; `make local-ci`; PR; merge; sync main
