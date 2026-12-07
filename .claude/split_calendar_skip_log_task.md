# Task tracker: log the lab split calendar gate's savings

- [x] Read `_log`, the report fields and the existing step tests; confirm no split line exists
- [x] Tests first: `TestCalendarGateTelemetryLines` (4 failing on the old source, 6 guards)
- [x] `PaperCorporateActionsStep._log`: split line before the dividend line, getattr defaults, never raises
- [x] Docs: `docs/known_issues/paper_corporate_actions_2026_11.md` 2026-12-07 note
- [x] Artifacts: this tracker, the plan and the walkthrough under `.claude/split_calendar_skip_log_*`
- [x] `tests/test_paper_corporate_actions.py` passes (163)
- [ ] `scripts/local_ci.py --profile quick` passes (result in the PR)
- [ ] Draft PR, subscribe to its activity
