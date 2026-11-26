# Score_Uncapped measurement: implementation plan

Goal: expose the pre-clamp entry score (measurement only; freeze-allowed observability).

- Clamp: `signals/aggregator.py::aggregate()` `max(0, min(100, score))`, `aggregate_vectorized()` `.clip(0, 100)`; `strategy_engine.py::evaluate_security()` rounds to int `Score`.
- No uncapped value was returned; `Score_Components` allows reconstruction (`50 + sum`).
- Change: `uncapped_score_from_components()` in `strategy_engine.py`; new `Score_Uncapped` key on the evaluate_security row (NaN if unmeasurable); thread into `dashboard_df` via `pipeline/production_steps.py`; add `score_uncapped` to `execution/trade_context.py::build_entry_context` `key_indicators_json` (no schema bump).
- Not changed: `Score`, `Action Signal`, aggregator, sizing, ranking, thresholds, `state_snapshot.json` (parity untouched).
- Tests: `tests/test_score_uncapped_measurement.py`; targeted `tests/test_strategy_engine.py`, `tests/test_paper_trade_entry_exit_context.py`, `tests/test_state_snapshot_parity.py`, `tests/test_signal_parity.py`.
- Docs: `docs/known_issues/score_rewards_extension_2026_11.md`, `docs/architecture/signal-engines.md`.
