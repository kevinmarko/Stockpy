# L11 books (lab wave 2): task tracker

- [x] Rebase onto origin/main with #1715 (wave-2 guards) merged
- [x] Dated note in l11_net_issuance.md before any book code touches data
- [x] Books in validation/lab_issuance.py
- [x] run_l11 + wave-2 lottery books in scripts/lab_backtest.py; freeze refused on failed EDGAR fetch
- [x] Scheduler wiring (from2005, l11_facts, wave-2 handling)
- [x] Tests: band, rounding, sector mix, unmeasured, lookahead perturbation, runner, scheduler
- [x] Docs: lab_README index, validation-and-signals, testing
- [ ] Not run here: `make local-ci ARGS="--profile quick"` (16 GB Mac shared with the live daemon; targeted tests only per the task)
- [ ] Real read: frozen later by the nightly scheduler (never run here)
