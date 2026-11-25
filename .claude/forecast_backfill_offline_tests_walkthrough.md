# Walkthrough: forecast-backfill tests run offline

See `.claude/forecast_backfill_offline_tests_implementation_plan.md` for the why and the options.

| Test | Before | Now |
|---|---|---|
| `test_sneqr_quality_facts_enabled_unblocks_sector_quality_rank_end_to_end` | real Yahoo + live EDGAR | synthetic prices + synthetic quarterly facts (patched `fetch_sneqr_quality_facts`) |
| `test_forecast_backfill_end_to_end_pipeline` | real Yahoo, 4 years | `_synthetic_engine`, 1000 business days |
| `test_step_6_no_model_produces_nan_not_fabricated_confidence` | real Yahoo | `_synthetic_engine` |
| `test_dropped_fallback_is_flagged_and_removed` | real Yahoo (AAPL ok, ZZZZ_NOT_REAL fails) | real `step_1_fetch_data()` on `_StubCompositeProvider` |
| `test_three_consecutive_dropped_runs_permanently_removes_from_watchlist` | 3 real Yahoo runs | 3 real `step_1_fetch_data()` runs on the stub |
| `test_train_test_split_embargoes_overlapping_forward_window` | real Yahoo | `_synthetic_engine` |

All assertions are unchanged. They now run under the suite's offline network guard, which
refuses real connections in non-network tests, so passing shows they make no network call.

Verification (2026-11-25, cloud session, Yahoo blocked):
- the six tests: 6 passed (185 s);
- `scripts/local_ci.py --only lint,ml-audit,ml-lookahead --all-paths`: lint PASS, ml-audit PASS,
  ml-lookahead PASS (90 passed; was 6 failed, 84 passed).

Left alone: `test_sneqr_quality_facts_disabled_by_default_adds_no_columns` still carries
`@pytest.mark.network` although it already uses `_synthetic_engine` and passes offline; it is
not one of the failures, so it is out of scope here.
