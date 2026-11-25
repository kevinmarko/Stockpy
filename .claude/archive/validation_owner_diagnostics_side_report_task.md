# Task: validation owner reads the diagnostics side report

- [x] Root-cause: owner read `paper_rules_diagnostics` from the harness summary, which never has it
- [x] `validation_owner.diagnostics_path` + `_load_paper_rules_diagnostics` (embedded key first, else side report)
- [x] Same-run check: side report `replay_span` == summary `start_date`..`end_date` (fail closed otherwise)
- [x] Test fixture writes the real layout by default; embedded layout kept as an option
- [x] New tests: missing / unreadable / different-run / unconfirmable / timestamp suffix / embedded wins / V3X passes
- [x] Writer↔reader contract test through the real `run_validations`
- [x] Revert check: 23 tests fail with the old lookup
- [x] Docs: RUNBOOK, known_issues (+ README row), VALIDATION_STRATEGY_FIX_LOG, architecture/validation-and-signals
- [ ] `make local-ci ARGS="--profile pr"`, PR, merge, sync main
