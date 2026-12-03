# FMP insider statistics honesty: task tracker

Branch `fmp-insider-stats-honesty`. Plan: `.claude/fmp_insider_stats_honesty_implementation_plan.md`.

- [x] Read CLAUDE.md, the design review (sections 1 and 5), verify each defect against the code
- [x] Write the implementation plan first
- [x] 1. Undefined ratio is NaN/NULL: parser, write and read; share-ratio fallback removed
- [x] 2. `Insider_Purchases_Q` / `Insider_Sales_Q` added; `Insider_Buy_Sell_Ratio` kept with honest NaN
- [x] 3. `get_insider_stats`: real rows only, optional `min_lag_days`, `limit` after the filters
- [x] 4. Store read-back moved out of the fetch budget
- [x] 5. `_int_setting`: a lag/refresh of 0 is honored
- [x] 6. `cik` parsed and stored; in-place ALTER on first connect
- [x] 7. Append-only `insider_stats_versions`
- [x] 8. `prune_insider_junk` + `python -m data.historical_store prune-insider-junk` (dry run default)
- [x] `tests/test_fmp_insider_stats_honesty.py` (42 tests; 39 fail on `origin/main`)
- [x] Existing tests updated where the old behavior was the bug (4 tests, listed in the walkthrough)
- [x] Docs: `docs/FMP_INTEGRATION.md` section 17, `docs/architecture/data-layer.md`, `docs/architecture/testing.md`
- [x] Targeted tests, then `make local-ci ARGS="--profile quick"`
- [ ] Operator: open the PR; run the prune dry run on the live DB, then `--apply` if the report looks right
