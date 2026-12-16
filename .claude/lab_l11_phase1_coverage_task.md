# L11 phase 1: net-issuance coverage pass (task tracker, 2026-12-16)

- [x] Read the L11 study file, L8's code (`validation/lab_value.py`, `scripts/lab_backtest.py`) and the add-group checklist.
- [x] Plan (`.claude/lab_l11_phase1_coverage_implementation_plan.md`).
- [x] `validation/lab_issuance.py`: issuance, statuses, coverage rows, usable years, STOP verdict.
- [x] `scripts/lab_backtest.py`: L11 block, share-only facts fetcher, `run_l11_coverage`, text lines, refusal without `--coverage-only`.
- [x] Tests: `tests/test_lab_issuance.py` (30) and `-k l11` runner cases (5), lookahead perturbation with a mutation check.
- [x] Docs: dated notes in `l11_net_issuance.md` and `lab_README.md`, architecture lines.
- [ ] Targeted lab test family and `make local-ci ARGS="--profile quick"`; paste the table in the PR.
- [ ] Run the real coverage pass on the operator's Mac (needs the price_bars database, the `from2005` bars cache and SEC access) and record its dated note.
- [ ] Operator decision before the books: does L11 use FMP's market-value screen (open method question)?
