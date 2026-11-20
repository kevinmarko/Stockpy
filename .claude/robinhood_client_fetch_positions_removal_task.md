# Task: remove the unused `RobinhoodClient.fetch_positions` path

- [x] Confirm there are no production callers of `fetch_positions`, `discover_universe` or a constructed `RobinhoodClient`.
- [x] Delete `fetch_positions`, `discover_universe` and the unused DTO import; update the module docs.
- [x] Tests: delete the obsolete classes and add the `TestRemovedHoldingsPath` guard.
- [x] Remove the `discover_universe` tests and the fake method from `test_portfolio_sync.py`.
- [x] Gravity step 35 checks (d) and (e): updated and run directly (all checks PASSED).
- [x] Fix the `SYNC_WATCHLIST_FILES` description and the `portfolio_sync` docstrings.
- [x] Regenerate the settings liveness/census artifacts.
- [x] Docs: the known-issue (follow-up 4), its index, the architecture and coverage docs.
- [x] Regression proof: the guard tests fail against the old module.
- [ ] `make local-ci ARGS="--profile pr"`, PR, merge, sync.
