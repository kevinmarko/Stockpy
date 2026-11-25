# B7 close-out + yfinance quote rule: task tracker

- [x] Verify B7 status on main (#1410 fix, #1427 tests: 39 passed)
- [x] Operator decision: close B7 + fix yfinance
- [x] Audit 13 `get_latest_quote` callers; found live-MCP risk-gate missing-vs-NaN interaction
- [x] Operator decision: keep live path fail-closed
- [x] yfinance usable-price rule; live MCP records NaN
- [x] Regression tests: before 11 failed / 1 passed, after 12 passed
- [x] Wider sweep: 2218 passed (60 files)
- [x] Docs
- [x] Quick gate (rebased, clean tree at 5c1509a: all selected steps passed)
- [ ] PR
