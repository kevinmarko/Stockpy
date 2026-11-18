# Agentic trading agent review fixes (2026-11-18) — task tracker

- [x] Review: 15 findings (xhigh `/code-review`)
- [x] Plan written (`.claude/agentic_agent_review_2026_11_18_fixes_implementation_plan.md`)
- [x] A — cycle: running-cycle gate, manual begin lock, verify-queue re-checks, fail_cycle guard, 60-min pending cap, checked ledger reads
- [x] B — preflight + ledger: soft-halt BUY veto, ledger_unreadable blocker, line-level decoding, checked readers, unique temp, single-pass day P&L
- [x] C — capture: fenced-JSON extraction, assemble manifest + verify_assembled, hook fast path
- [x] D — research + tools: cycle-run cite verification, research_required_ok, regime/recommendation as-of
- [x] E — order guard hook, `--queue "$QUEUE"`, command/agent/skill text
- [x] Integration: TestSummaryForRun via capture→assemble, execution-zone guard list, settings census, `.agents` skill port
- [x] Docs: execution.md, RUNBOOK, safety framework, testing.md, CLAUDE.md/AGENTS.md
- [x] `make local-ci` green (offline 14976 passed after regenerating settings_liveness.json) → draft PR kevinmarko/Stockpy#1198
- [ ] Operator sign-off and merge (live-execution behavior change)
