# Lab quote prelude deadline: task tracker (2026-12-03)

- [x] Read docs/known_issues/lab_sleeve_fill_day_duration_2026_12.md ("Open risk")
- [x] Plan: `.claude/lab_quote_prelude_deadline_implementation_plan.md`
- [x] `execution/lab_sleeves.py`: deadline computed before the prelude; prelude stops at it; no partial-quote plan; one WARNING
- [x] Tests in `tests/test_lab_sleeves.py` (4 new), fail-before proven (2 of the 4 fail on origin/main; the regression and preview ones pass by design)
- [x] Docs: known issue, `docs/architecture/execution.md`, walkthrough
- [ ] Targeted tests, `make local-ci --profile quick` on the committed head
- [ ] Draft PR (not merged)
