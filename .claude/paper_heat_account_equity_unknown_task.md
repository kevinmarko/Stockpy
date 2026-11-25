# Paper heat "account equity unknown": task tracker

- [x] Branch `paper-heat-account-equity-unknown` from origin/main
- [x] Reproduce the daemon-shaped book: real equity, heat measured, no warning
- [x] Find the second emitter: RetrospectiveComposer's per-trade evaluate_portfolio call
- [x] Regression tests in `tests/test_paper_heat_account_equity_unknown.py` (before: 6 failed / 2 passed; after: 8 passed)
- [x] Fix: `assess_portfolio_heat=False` for the composer; log the value in `_paper_account_equity`'s non-finite/non-positive branch
- [x] Real-money grep: no consumer reads the heat-halted Action Signal
- [x] Docs: known_issues write-up, README row, architecture note
- [x] Targeted tests and quick gate
- [ ] Draft PR (the coordinating session reviews and merges)
