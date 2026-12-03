# Task tracker: lab liquidity reads the EOD bar store (branch goteamgo/gracious-ride-jztsr4)

- [x] Read-only investigation (liquidity path, EOD store reader, pacer, quote prelude, step deadline)
- [x] Plan written and approved (`.claude/lab_liquidity_eod_store_implementation_plan.md`)
- [x] 1. `execution/paper_liquidity.py`: `_servable_window` shared rule, `_eod_store_daily_bars`, new tier order
- [x] 2. `data/fmp_client.py`: "exhausted history" DEBUG within 3 business days of `from_date`, WARNING otherwise
- [x] 3. Tests: `tests/test_paper_liquidity_eod_store.py`, `tests/test_fmp_client_eod_gap_logging.py`
- [x] 4. Docs: execution.md, FMP_INTEGRATION.md §14, RUNBOOK §3.25, testing.md, known issue + README row
- [x] Targeted tests (808 passed)
- [x] `python scripts/local_ci.py --profile quick`: lint, bandit PASS; ml-audit, ml-lookahead SKIPPED (no watched path changed); webapp-typecheck, webapp-test, webapp-build PASS after `npm ci --prefix webapp` (first run errored: no node_modules in the cloud container)
- [ ] Draft PR; operator decides merge, deploy and option A (lab order rate)

Not done on purpose: lab order-rate default, quote-prelude concurrency, skipping the wasted follow-up page,
any lab method, target or fill rule.
