# Advisory soft-gate demotion + single-trial PBO labels — task tracker

## Change 1 (audit f0684)
- [x] Re-verify the finding against `engine/advisory.py` (true: soft gate never touched `raw_signal`)
- [x] Confirm CONFIG threshold names (`buy_score_threshold` 55, `sell_score_threshold` 35) match StrategyEngine's Phase-5 bands
- [x] Tests first: `TestSoftGateDemotesAction` (14 cases; 4 failed on the old code)
- [x] Demote STRONG BUY/BUY → HOLD / RISK REDUCE after the penalty; never promote; rationale names it
- [x] Check queue consumers (`queue_builder` drops HOLD and unheld SELL; held SELL = ordinary exit)
- [x] Docs: orchestration-entrypoints.md, known_issues f0684 row, CONFIG comment
- [x] Commit 1

## Change 2 (single-trial PBO labels)
- [x] `validation/pbo_basis.py` helper (stdlib leaf)
- [x] Summary JSON / history store / refresh_validations table + `--json`
- [x] HTML + CPCV report templates
- [x] pilots read helpers, dynamic-weights gate record, live-weight deployability + preflight, MCP Pilot tools
- [x] Webapp types/mock parity (both cases), fmtPbo, six display sites
- [x] Tests: `tests/test_validation_pbo_basis.py`, `SingleTrialPboLabel.test.tsx`, `format.test.ts`
- [x] Typecheck + mock-mode Playwright check (no console errors)
- [x] Docs: VALIDATION_STRATEGY_FIX_LOG.md, validation-and-signals.md
- [x] Targeted pytest over every importing test file; `local_ci.py --profile pr`
- [x] Commit 2 (not pushed, no PR — per instructions)

## Left
- ML model registry PBO (Models screen, MCP model tool, ForecastBackfill) has no recorded trial count → basis unknown, shown as before.
