# Agent tools: trade post-mortem + data-health report — Task tracker

- [x] Survey what is persisted (paper ledger, entry snapshots, exit context, history snapshots, daemon log, dead_letter.json, fmp_client state)
- [x] Implementation plan (`.claude/agent_tools_postmortem_and_data_health_implementation_plan.md`)
- [x] `data/fmp_client.py`: persist plan-skip record to `OUTPUT_DIR/fmp_plan_skips.json`
- [x] `observability/trade_postmortem.py` (per-trade + aggregate, CLI)
- [x] `observability/data_health.py` (log parser, feeds, dead letter, synthetic, staleness, CLI)
- [x] Tests: `tests/test_trade_postmortem.py`, `tests/test_data_health.py`, additions to `tests/test_fmp_client.py`
- [x] Docs: `docs/architecture/observability-and-apis.md`, `docs/RUNBOOK.md`, `docs/FMP_INTEGRATION.md`
- [x] Regenerate `docs/settings_field_census.{json,md}` and `docs/settings_liveness.json` (new modules change file counts)
- [x] Verification: targeted pytest + ruff genuine-bug lint
- [x] Read-only sanity runs of both CLIs against the real OUTPUT_DIR; samples in the walkthrough
- [x] Walkthrough with integration items
- [x] Commit, push, `gh pr create` (do not merge) — PR #1172
- [ ] Operator: run `make local-ci` before merging; then the integration items in the walkthrough
