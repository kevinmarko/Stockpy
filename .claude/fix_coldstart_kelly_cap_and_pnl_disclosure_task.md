# Task: cold-start KELLY_CAP, P&L entry-cost disclosure, Edge Ratio split guard, queue pacing

Branch `fix-coldstart-kelly-cap-and-pnl-disclosure` (Area 3 of the 2026-11-23 analyst review).
Plan: `.claude/fix_coldstart_kelly_cap_and_pnl_disclosure_implementation_plan.md`.

- [x] Verify the four findings in code and the live DB / flags
- [x] 1. Cap both cold-start vol-target fallbacks at KELLY_CAP (shared helper, cap then ramp)
- [x] 1b. Cold-start cap reported as `cold_start_kelly_cap`, not a `was_capped` event (review fix)
- [x] 2. `feature_freeze_status.py`: `entry_costs_unrecorded`, `entry_costs_unrecorded_open`, `pnl_basis`
- [x] 3. Edge Ratio skips fills outside their adjusted entry bar; skip count
- [x] 4. Priority-queue drain paced by `effective_leak_rate` under MAX_ORDER_RATE_PER_MIN
- [x] Regression tests for each item, plus a wiring test for item 4
- [x] `/code-review high` + fresh Fable reviewer; confirmed findings fixed
- [x] Peer review round: escalation test, Gravity rename, inline pacer, bad-cap tag, entry-session check
- [x] Docs: edge_garch.md, paper-losses known issue, signal-engines sizing notes, paper_rules_replay docstring
- [ ] `make local-ci` green, PR opened and merged

Follow-ups (not in this PR):
- Show the `pnl_basis` caveat in the webapp `FreezeProgressWidget` (types.ts + mock parity + browser check).
- Bring `validation/paper_rules_replay.py` sizing in line with the live cold-start cap/ramp and re-run the replay variants.
- Surface the Edge Ratio skip count beyond a log line (snapshot / UI).
