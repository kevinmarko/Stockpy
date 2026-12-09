# Lab sleeve rebalance band: task tracker

- [x] `REBALANCE_BAND_FRAC = 0.05` and the cash-aware band in `execution/lab_sleeves.py::remaining_orders`
- [x] free cash computed before the call and passed in (fill and preview share the path)
- [x] plan `"rule"` string and module docstring
- [x] tests: pure band tests, end-to-end funding-trim test, dust regression, cash-drift test with band on/off
- [x] docs: lab_README dated note, `docs/architecture/execution.md` (LabSleeveStep orders), `docs/architecture/testing.md`
- [x] lab family `pytest tests/test_lab_*.py tests/test_pilots_lab_scoreboard.py -n 6`
- [x] `make local-ci ARGS="--profile quick"`
- [ ] PR, merge; deploy only with the operator's OK
