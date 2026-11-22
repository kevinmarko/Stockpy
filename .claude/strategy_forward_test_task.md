# Strategy forward-test sleeves — task tracker

- [x] Map paper broker step, ledger, registry and every unfiltered ledger reader
- [x] Plan reviewed (`.claude/strategy_forward_test_implementation_plan.md`); operator chose every variant + the main paper account
- [x] `return_positions=True` on the 8 SPY timing adapters (bit-identical backtest output, checked on synthetic + real SPY)
- [x] `execution/forward_test_ids.py` (stdlib leaf) + `execution/forward_test_sleeves.py` + `StrategyForwardTestStep`
- [x] `OrderIntent.allow_short` + `FMPPaperBroker._short_kwargs` (cash-collateralised paper shorts, sleeves only)
- [x] Bridge exclusion; main-pipeline risk context excludes sleeves
- [x] `PaperAccountStore` per-strategy read helpers
- [x] `GET /strategy/forward-tests` (`pilots/forward_tests.py`), Report Card grouping, webapp Paper sleeves panel
- [x] Settings `FORWARD_TEST_*` (ship on), env_io allowlist, census/liveness regenerated
- [x] Tests (`tests/test_strategy_forward_test.py`, vitest), docs, CLAUDE.md/AGENTS.md step list
- [x] Browser check (mock) + live endpoint shape check + real-SPY dry run of today's targets
- [ ] `make local-ci`, PR
- [ ] Phase 2 (separate PR): EDGAR PIT 10-name strategies, pairs_trading, forecast_direction_arima_hw, cross-sectional / ML strategies
