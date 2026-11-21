# Score_Uncapped measurement: walkthrough

- `strategy_engine.py`: `uncapped_score_from_components()` (50 + finite contributions, ignores `coverage_floor`, NaN if none); `evaluate_security()` returns `Score_Uncapped` computed from the same `score_components` it already builds. The `Score` line is untouched.
- `pipeline/production_steps.py`: `Score_Uncapped` carried into `eval_results` and `dashboard_df` (default None -> NaN, no fabricated value).
- `execution/trade_context.py`: `key_indicators_json.score_uncapped` (null when NaN).
- Proof capped behavior is unchanged: the new key is computed after `final_score`, nothing reads it; test asserts `Score == round(clamp(Score_Uncapped))` when the cap binds, equality when it does not, and `Score`/`Action Signal` identical on the NaN path. Existing `test_strategy_engine`, `test_paper_trade_entry_exit_context`, `test_state_snapshot_parity`, `test_signal_parity` pass (137 + 65).
- No `make ci`/`make local-ci` run (instructed).
