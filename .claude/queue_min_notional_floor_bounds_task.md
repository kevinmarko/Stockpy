# Task: bound the BUY round-up floor (O1, PR #1390 follow-up) — 2026-11-25

Plan: `.claude/queue_min_notional_floor_bounds_implementation_plan.md` (operator-approved 2026-11-25).

- [x] Regression tests written and shown FAILING on the unfixed builder
- [x] `execution/queue_builder.py`: floor only when floor <= min(cap, 5% × equity, buying power); else drop + INFO log + `min_notional_dropped`
- [x] Regression tests PASS after the fix; floor-0 byte-identity test extended
- [x] `settings.py` description + settings census/liveness artifacts regenerated
- [x] Docs: execution.md, GO_LIVE_CHECKLIST.md, RUNBOOK.md, HOW_TO_GUIDE.md, known_issues write-up + README row
- [x] Targeted tests + `local_ci.py --profile quick`
- [x] Draft PR (not ready, not merged)
