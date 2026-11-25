# Task: Track 2a honest unknowns

- [x] Reproduce all four on old code (every new test fails there; edge-case guards pass by design)
- [x] Fix 1-4; known-issue write-ups and README rows; testing.md / execution.md; census regenerated
- [x] Review (stockpy-quant-integrity pass by the author; my diff review)
- [x] Merge onto main after #1236 (testing.md: both kept; census regenerated)
- [ ] `make local-ci --profile pr`, PR, merge
- [ ] Operator: watch the daemon log for `price_provider: dropping` and macro `data_unavailable` after the daemon restart
