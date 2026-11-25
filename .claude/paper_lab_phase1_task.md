# Paper lab phase 1: task tracker

- [x] validation/lab_stats.py: registered one-sided moving-block bootstrap
- [x] validation/lab_books.py: calendar, 12-1 momentum, band, random control,
      point-in-time universe, managed exposure, buy-and-hold simulator, L1 books
- [x] scripts/lab_backtest.py: read-only inputs, dry run, harness gate with
      no history writes, freeze-once
- [x] Tests: stats 10, books 21 (two lookahead checks), runner 11
- [x] Dated notes in lab_README.md and l1_momentum.md for the choices above
- [ ] L3 quality composite books (separate PR)
- [ ] `make local-ci ARGS="--profile quick"` on the operator's machine
- [ ] Operator: dry run, then `--freeze`; write the backtest read into
      l1_momentum.md and VALIDATION_STRATEGY_FIX_LOG.md
