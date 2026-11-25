# Task: Track 2b ops/observability fixes

- [x] Item 6: WS live-chat idle timeout + test (fails on old code: socket never closes)
- [x] Item 7: `check_single_daemon_process` preflight WARN + tests (0/1/2 processes, listing error, argv matching)
- [x] Item 8: per-step elapsed log + `RunContext.step_elapsed_seconds` in both runners + tests
- [x] Known-issue docs + README rows + architecture docs
- [x] Merge onto main after #1241 (conflicts: `testing.md` kept both sides; README took main's WATCHLIST row and 2b's FRED row)
- [x] Correct a stale code comment that cited the feature freeze as forbidding a settings field (no longer true since e5fe9600)
- [x] Targeted + freshness suites: 291 passed, 1 skipped
- [ ] `make local-ci --profile pr` table in PR
- [ ] Squash-merge, sync
