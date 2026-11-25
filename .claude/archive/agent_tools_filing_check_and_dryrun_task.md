# Agent tools: filing cross-check + agentic dry run — task tracker

Plan: `.claude/agent_tools_filing_check_and_dryrun_implementation_plan.md`
Walkthrough: `.claude/agent_tools_filing_check_and_dryrun_walkthrough.md`

- [x] Probe FMP `key-metrics-ttm` / `ratios-ttm` / quarterly `income-statement` shapes (FMP MCP, AAPL)
- [x] `data/fundamentals_crosscheck.py` (+ `fmp_client.income_statement` wrapper)
- [x] `tests/test_fundamentals_crosscheck.py` (mocked payloads only)
- [x] `execution/dryrun_markers.py` (markers, `placement_refusal`, `guard` CLI)
- [x] Refusals: `receipts_store.make_ref_id` / `append_placed` / `append_approval_event`; `OrderManager`
- [x] Skill hard stop (`.claude/skills/robinhood-execution/SKILL.md` + the `.agents/` copy)
- [x] `execution/agentic_dryrun.py` (create / preflight / validate / paths)
- [x] `.claude/commands/rh-agentic-dryrun.md`
- [x] `tests/test_agentic_dryrun.py` (markers, guard, isolation, real preflight, review exclusion)
- [x] Extend `tests/test_receipts_store.py`, `tests/test_order_manager_idempotency.py`, `_EXECUTION_ZONE_GUARDED_FILES`
- [x] Docs: `docs/architecture/execution.md`, `docs/architecture/data-layer.md`,
      `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md`, `docs/RUNBOOK.md`, `docs/FMP_INTEGRATION.md`
- [x] Targeted tests + `ruff --select=F821,F822,F823,E9`
- [x] Commit, push, open PR (not merged)
- [ ] Integration (other owners): `agentic_cycle.begin` refuses a dry-run queue; CLAUDE.md/AGENTS.md mention; testing.md index
