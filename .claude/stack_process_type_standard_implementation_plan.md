# Stack ProcessType Standard: implementation plan

Goal: run the always-on daemon (com.investyo.stack) at normal QoS instead of Background.

1. `scripts/com.investyo.stack.plist`: `ProcessType` Background -> Standard, with a header
   comment giving the measurement and how to apply it.
2. `tests/test_launchd_plist_process_types.py`: pin Standard for the stack and Background for
   every other `com.investyo.*` plist.
3. Docs: `docs/known_issues/daemon_background_qos_2026_12.md` (new) + README row; a RUNBOOK §0.1
   note that a plist change needs a reload, not `kickstart -k`; a cross-reference in
   `nightly_platform_and_timing_tests_2026_11.md`. CLAUDE.md/AGENTS.md unchanged (no rule changed).
4. Apply on the Mac (operator-approved, 2026-12-07): after the last weekday cycle, pull and re-run
   `scripts/install_stack_service.command`; confirm health; measure the next day with cycle-profile.
