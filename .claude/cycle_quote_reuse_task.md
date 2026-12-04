# Cycle quote reuse — task tracker
- [x] Measure the repeat `/quote` pattern on the live ledger (13:09 ET cycle)
- [x] Operator decisions: flipped fundamentals reuse + 8-min window, scope = cycle steps only
- [x] `data/market_data.py`: window contextvar, memo reuse in `get_latest_quote`, pass hand-off, honest cache ageing
- [x] `pipeline/runner.py` scope; advisory pool `copy_context`
- [x] Settings `CYCLE_QUOTE_REUSE_SECONDS`, `FUNDAMENTALS_QUOTE_REUSE_SECONDS`
- [x] Tests: new file + updated fundamentals tests (window pinned where they test rescaling)
- [x] Docs: FMP_INTEGRATION §27, data-layer
- [x] Quick gate (green), independent review (1 real bug found and fixed: advisory pool context copy)
- [ ] PR, merge, deploy, measure a warm cycle
