# Paper lab phase 0: task tracker

- [x] lab_README.md: shared rules, power table, reads, stops, ledger, index
- [x] L1 momentum, L2 ML ranker, L3 quality, F1 volatility, F2 bands registered
- [x] L4 ETF trend written as proposed, pending operator OK
- [x] README.md links the lab index
- [x] scripts/build_lab_universe.py with read-only DB and dry-run default
- [x] docs/experiments/lab_universe_exclude.txt seed list
- [x] tests/test_build_lab_universe.py (15 tests)
- [x] forecast_day backfill: dropped, reason in the plan
- [ ] `make local-ci ARGS="--profile quick"` on the operator's machine
- [ ] Operator: review dry-run output of the builder, extend the exclude list
- [ ] Operator: OK or no for L4 and lgbm_ranker_panel; lab cash option
- [ ] 2026-12-31: save the live snapshot with `--write`
