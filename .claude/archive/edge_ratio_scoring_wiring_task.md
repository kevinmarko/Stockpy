# Edge Ratio scoring wiring — task tracker

- [x] Trace the Edge Ratio flow (StrategyEvalStep, advisory, evaluate_portfolio, edge_garch)
- [x] Implementation plan reviewed (`.claude/edge_ratio_scoring_wiring_implementation_plan.md`)
- [x] `evaluation_engine.scoring_edge_ratios` (pure, lookahead-free, NaN below minimum)
- [x] Settings `EDGE_RATIO_SCORING_MIN_TRADES` (3) / `EDGE_RATIO_SCORING_LOOKBACK_TRADES` (20) + `shared/env_io.py` ALLOWED_KEYS + regenerated census/liveness docs
- [x] `pipeline/advisory_inputs.py::build_scoring_edge_ratio_map` (cached closed-trades read)
- [x] StrategyEvalStep writes the map before scoring; fallback `edge_ratio_val` uses it
- [x] `build_context_extras` exports `edge_ratio_scoring`; `advisory.evaluate` scores it
- [x] Tests: new `tests/test_edge_ratio_scoring_inputs.py`; parity tests extended (3 files)
- [x] Docs: `docs/signals/edge_garch.md`, architecture notes, testing index
- [x] `make local-ci`
- [ ] Operator sign-off on the scoring change, then merge
