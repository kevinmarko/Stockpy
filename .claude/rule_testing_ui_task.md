# Rule-testing UI: task tracker

Plan: `.claude/rule_testing_ui_implementation_plan.md`. Walkthrough: `.claude/rule_testing_ui_walkthrough.md`.

## Phase 0: plan
- [x] Read the entry-decision log, the rule-study ledger, the reports, the timer and the existing panels
- [x] Write the plan, the tracker and the walkthrough stub
- [x] Operator approval: plan approved as written (two PRs; no S1 drift field)

## PR-1 `rule-testing-ui-backend` (B1, Opus)
- [x] Wait for `fix-rule-study-review-findings` to land; rebase onto `origin/main`
- [x] Move the report code into `execution/rule_study_read.py` and `execution/entry_decision_read.py`; the scripts become thin re-exporting CLIs
- [x] `build_report(compute_results=False)`
- [x] `pilots/rule_studies.py` (read states, pause, never writes the frozen file)
- [x] `pilots/entry_decisions.py` (S1 withheld until the gate, fill freshness)
- [x] Two GET routes in `api/pilots_api.py` (read tier)
- [x] Backend tests and the allowlist entries; the existing report tests stay green unchanged
- [x] `honesty-auditor`, then the Fable pre-PR review
- [x] Docs: `observability-and-apis.md`, `execution.md`, `testing.md`
- [x] `make local-ci` table in the PR; merge; sync main

## PR-2 `rule-testing-ui-webapp` (B2 + B3, Sonnet)
- [ ] B2: types/client/mock (honest fixtures for every state), RuleStudiesPanel, EntryDecisionPanel, the Report Card section, tests
- [ ] B3: the TradeQualityControlsPanel anchor and study notes, helpContent, and the docs (`webapp-and-gui.md`, `HOW_TO_GUIDE.md`, the experiment docs)
- [ ] `api-parity-reviewer`
- [ ] typecheck clean; mock browser check (each state, console clean); live check via a worktree uvicorn on :8612
- [ ] Fable pre-PR review; `make local-ci`; PR; merge; sync main
