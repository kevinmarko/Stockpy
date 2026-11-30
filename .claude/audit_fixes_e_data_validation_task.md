# Audit fixes E: data and validation correctness - task tracker

- [x] w133 verified: already fixed by #1563 (f0334); property kept
- [x] w214 cache_store overlap check + full re-fetch on basis change (tests/test_cache_store.py)
- [x] w336 FMP outage -> {} and no-numeric payloads never positively cached / disk-cached / upserted (tests/test_market_data_fundamentals_outage_fallback.py, tests/test_fmp_provider.py)
- [x] w318 extract_shares sums classes via edgar_shares; backfill --recompute (tests/test_edgar_fundamentals.py, tests/test_backfill_edgar_fundamentals.py)
- [x] w043 compute_max_drawdown peak seeded at 1.0 (tests/test_stress_scenarios_first_day_drawdown.py)
- [x] w013 FRED release lag in both macro builders; panel keeps observation-dated map for paper rules (tests/test_refresh_validations_fred_release_lag.py)
- [x] fail-on-old proof for each new test
- [x] lab impact answered (L8, L3 frozen read, lab_stats.max_drawdown not fixed)
- [x] docs: known issue + README row, fix log, macro_regime.md, data-layer.md, validation-and-signals.md
- [x] importer test files green (246 files: 8732 passed, 3 skipped)
- [ ] local_ci --profile quick table in the PR
