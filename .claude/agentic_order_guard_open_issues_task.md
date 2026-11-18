# Agentic order guard — open issues (2026-11-18) — task tracker

- [x] Measure hook identity (live probe: `rh-trader` subagent → `agent_type "rh-trader"`, top-level → none)
- [x] 1 identity: place requires `rh-trader` during a cycle
- [x] 2 account: order bound to the run's verified assembled account
- [x] 3 market hours: 4 s budget, offline NYSE calendar fallback (`offline_us_market_open` extracted)
- [x] 4 unknown cycle state denies
- [x] Tests: new open-issues file (14) + updated guard tests (60) + end-to-end hook harness
- [x] Docs: RUNBOOK, execution.md, safety framework, testing.md, CLAUDE.md/AGENTS.md, cycle command, risk manager
- [ ] `make local-ci` green → PR → operator sign-off and merge
