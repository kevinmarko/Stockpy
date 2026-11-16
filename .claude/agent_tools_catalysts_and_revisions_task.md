# Agent tools: catalyst calendar + analyst-revision tracker — task tracker

Branch `agent-tools-catalysts-and-revisions`. Plan:
`.claude/agent_tools_catalysts_and_revisions_implementation_plan.md`.

- [x] Read CLAUDE.md, load `stockpy-quant-integrity`, read `data/fmp_client.py`,
      `data/fmp_feeds_company.py`, `data/fmp_feeds_market.py`, `execution/agentic_preflight.py`
      (earnings.json shape), `pipeline/advisory_inputs.py`, `db_config.py`, root `conftest.py`
- [x] Implementation plan written first
- [x] `data/catalyst_calendar.py` (earnings / dividends / macro legs, RH cross-check, queue
      fallback, text + JSON CLI)
- [x] `data/analyst_revisions.py` (store via db_config, snapshot + report CLIs, cache-only
      default universe, point-in-time `--as-of`)
- [x] Root `conftest.py`: `_isolate_analyst_revision_db_in_tests` + session baseline entry
- [x] `tests/test_catalyst_calendar.py` (32 tests), `tests/test_analyst_revisions.py` (25 tests)
- [x] Regenerated `docs/settings_field_census.{json,md}` and `docs/settings_liveness.json`
      (they count production files; two new modules made them stale)
- [x] Docs: `docs/architecture/data-layer.md`, `docs/HOW_TO_GUIDE.md`
- [x] Verification: targeted pytest + timeout/census/liveness guards + ruff genuine-bug rules
- [x] Walkthrough with integration items for the operator/integrator
- [ ] Integrator: MCP wrappers, agent-procedure lines, `docs/architecture/testing.md`,
      CLAUDE.md/AGENTS.md conftest fixture list (not this branch's files)
- [ ] Operator: decide whether/how to schedule `analyst_revisions snapshot`
