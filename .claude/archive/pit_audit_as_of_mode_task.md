# Task: point-in-time audit "as of a past date" (operator-approved 2026-11-20)

- [x] Store: `HistoricalStore.read_fundamentals_row_as_of` (newest row whose `as_of` day ≤ the decision date).
- [x] Validation: `audit_from_historical_store(as_of=...)`; `PITAuditResult.row_as_of` filled in both modes.
- [x] Read helper and API: `pit_audit(mode=)`, `GET /validation/pit-audit?mode=` (422 on a bad mode, never 500).
- [x] MCP: `run_pit_audit(mode=)` with Mode and Row-checked lines; a bad mode gives an error string.
- [x] Webapp: type, client, mock (honest dated-row fixture), card toggle and row line, help text.
- [x] Tests: `tests/test_pit_audit_as_of_mode.py` (23, all failing on the old code), MCP tests, card/client/mock tests.
- [x] Live checks:
  - [x] the real API on a seeded DB: both modes, no-row, genuine FAIL, 422;
  - [x] the webapp in live and mock modes via Playwright: no card console errors; desktop and phone screenshots;
  - [x] the MCP tool over a real stdio client.
- [x] Docs: HOW_TO_GUIDE, observability-and-apis, webapp-and-gui, testing, FEATURE_TIER_HISTORY, the cockpit task note; regenerated settings artifacts.
- [ ] `make local-ci ARGS="--profile pr"`, PR, merge, sync.
