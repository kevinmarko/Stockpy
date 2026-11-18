# Task tracker — last two open items from #1185 (2026-11-18)

Plan: `.claude/data_pipeline_last_open_items_2026_11_18_implementation_plan.md`.
Walkthrough: `.claude/data_pipeline_last_open_items_2026_11_18_walkthrough.md`.

- [x] Agent (Opus): `latest_bar_date` lookup error — confirmed (4:1 split spliced, scale check recorded) and fixed
- [x] Agent (Sonnet): cached SAHMREALTIME — confirmed and fixed, then superseded by #1186 (merged to main meanwhile); main's version kept
- [x] Merge main (#1186) and resolve conflicts to main's cached-macro design
- [x] Docs: bar-store known issue, README row, data-layer
- [ ] `python scripts/local_ci.py --profile pr` green
- [ ] PR #1189 squash-merged; local main fast-forwarded
