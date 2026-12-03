# Task tracker: sweep group B (honesty, sizing, data correctness)

| ID | Fix | Regression test | Revert-checked |
|----|-----|-----------------|----------------|
| sw075 | done | `tests/test_position_sizer.py::TestSizePositionEscalation::test_escalation_does_not_feed_its_own_streak_across_cycles` | yes |
| sw255 | done | `tests/test_cache_store.py::TestHistoryIncremental::test_failed_delta_is_not_cached_as_fresh` | yes |
| sw205 | done | `tests/test_pilots_scoring.py::TestLoadSnapshot::test_default_path_resolves_from_output_dir_not_cwd` | yes |
| sw268 | done | `tests/test_cleanup_pit_fundamentals_noise.py` | yes |
| sw198 | done | `tests/test_train_meta_labelers.py::test_live_panel_drops_failed_and_short_symbols_instead_of_synthesizing`, `::test_live_run_with_no_data_writes_nothing` | yes |
| sw199 | done | `tests/test_train_meta_labelers.py::test_cpcv_declares_the_triple_barrier_horizon` | yes |
| sw003 | done | `tests/test_processing_engine.py::TestCompileDashboard` (4 new), `tests/test_production_steps_coverage_wave2.py::TestForecastingStep::test_nan_price_row_is_skipped_like_a_zero_price`, `tests/test_forecasting_engine.py::test_positive_price_guard_treats_nan_as_no_price` | yes |
| sw076 | done | `tests/test_kelly_per_strategy.py::TestMixedColdAndWarm::test_all_losing_warm_strategy_sizes_zero_not_vol_target` | yes |
| sw077 | done | `tests/test_triple_barrier_labels.py` (3 new) | yes |
| sw074 | done | `tests/test_train_meta_labelers.py::test_bootstrap_refuses_a_pickle_the_deployable_row_does_not_name`, `::test_bootstrap_refuses_a_deployable_row_with_no_artifact_file`, `::test_failed_registry_update_removes_the_new_backfill_pickle` | yes |
| sw217 | done | `tests/test_pilots_paper_broker.py::test_get_positions_estimated_mark_is_null_and_flagged_unpriced`; vitest `LabLedgerPanel.test.tsx` | yes (Python) |
| sw219 | done | `tests/test_price_provider.py::TestGetCheckedQuote`, `::test_quick_trade_rejects_a_frozen_quote_with_the_reason` | yes |
| sw080 | done | `tests/test_investyo_mcp_server.py::TestTriggerForecastingInProcess::test_never_persists_a_forecast` | yes |
| sw081 | done | `tests/test_investyo_mcp_server.py::TestUpdateUniverseTickers` (seed, override, message) | yes |
| sw086 | done | `tests/test_macro_engine.py::TestCalculateFamaFrenchAlpha` (4 new) | yes |
| sw215 | done | `tests/test_retrospective_composer.py::test_unbridged_trade_with_measured_excursion_never_says_bridge_not_reached` | yes |
| sw216 | done | `tests/test_retrospective_composer.py::test_null_trade_fields_stay_none_not_a_fabricated_zero` | yes |
| sw206 | done | `tests/test_watchlist_writer.py` (3 new), `tests/test_pilots_api.py::...::test_watch_works_while_watchlist_setting_is_set` | yes |
| sw226 | done | `tests/test_gravity_alerting_audit_no_push.py` | yes |

- [x] Docs: known_issues write-up + README row, architecture docs, RUNBOOK §3.38
- [x] Webapp: types + mock parity, typecheck, vitest
- [x] Gate: targeted tests, offline suite, `make local-ci ARGS="--profile quick"` (results in the PR)
- [x] Draft PR (not merged)
