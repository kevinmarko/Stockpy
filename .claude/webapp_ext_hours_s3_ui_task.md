# Webapp ext-hours / S3 re-base / $1M account UI: task tracker

- [x] Survey the data shapes on main (PR-1 #1365), `paper-extended-hours-pr2` and `s3-no-caps-control`
- [x] Implementation plan and contract types (`webapp_ext_hours_s3_ui_implementation_plan.md`)
- [x] Fable design checkpoint (session rules, offline clock, pre-re-base filtering before per_arm, no hard-coded cutoff)
- [x] Backend: `pilots/paper_sessions.py`, paper_broker / paper_portfolio / rule_studies / rule_study_lab wiring, `GET /pilots/paper-broker/session`, /thresholds and /settings/paper-broker additions (Opus agent)
- [x] Paper Broker UI: SessionTag, ExtQuoteDetail, PaperSessionIndicator, reset cash from the live setting (Sonnet agent)
- [x] Rule Tests re-base banner, ext reason labels, help text, docs (Sonnet agent)
- [x] Screens phase: 2 independent reviews, 2 fixers
- [x] Backend phase: `/code-review high` plus an independent Opus review, 2 fixers
- [x] Whole diff: `/code-review high`, an independent Opus review, api-parity-reviewer, 2 fixers
- [x] Browser check against a live `uvicorn api.pilots_api:app` (port 8712; CORS set in that process's env only)
- [x] Operator follow-ups: the caps' and the earnings blackout / cooldown "Turn on" copy, PAPER_EXT_EXIT_LIMIT_BUFFER_BPS, new reason codes
- [x] Adopt `RuleShadowStore.read_frame(since=, study_ids=)` (guarded) and the frozen-report `rebased_at` / `entry_profiles` keys
- [x] Rebase onto origin/main after S3 (#1387) and PR-2 (#1384); add PAPER_EXT_EXIT_LIMIT_BUFFER_BPS to the editor group
- [ ] Banner browser check on the rebased tree, `make local-ci`, PR, squash-merge, sync main
- [x] Trim #1374 (it merged first, so the trim is in this PR's merge of main): session labels + control text removed, `entry_rules_check` kept
