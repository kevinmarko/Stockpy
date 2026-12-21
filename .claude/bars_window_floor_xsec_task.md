# Bars window floor for xsec momentum: task tracker

- [x] Root cause traced: BARS_BACKFILL_DAYS=400 gives 274 sessions on Monday mornings, below the 275 needed
- [x] Live: BARS_BACKFILL_DAYS=504 in the runtime flags store (2026-12-21 16:48 UTC, audited actor)
- [x] data/bars_window.py helper; every served-window call site uses it
- [x] Coverage-collapse WARNING in StrategyEvalStep
- [x] Tests: test_bars_window.py (17) and two updated assertions
- [x] Docs: known-issues doc and README row, data-layer.md, settings description
- [x] Targeted tests (1,799 + 725 passed) and the quick gate green (ML steps skipped: no watched path)
- [ ] PR, merge, pull the live checkout; restart (operator OK) so the floor is live
- [ ] Operator: set .env BARS_BACKFILL_DAYS=504 (or delete the line) so .env and the store agree
