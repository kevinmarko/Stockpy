# Task: RobinhoodPositionDTO unknown cost / dividends stay unknown

Plan: `.claude/robinhood_position_dto_unknown_cost_implementation_plan.md` (approved 2026-11-19).

- [x] `dto_models.py::RobinhoodPositionDTO`: `average_cost`/`total_dividends` `Optional[float]`, `_finite_or_none`, `true_break_even` `Optional`, `None`-safe `__repr__`
- [x] `strategy_engine.py`: `_nan_if_none` for the Avg Cost / Dividends columns; advice states the return is unknown
- [x] `diagnostics_and_visuals.py`: report P&L / P&L % derived only from a known cost and a real price; unknown dividends "—"
- [x] Tests: `test_dto_boundary_contracts.py` (pinned `max(0.0, nan)` quirk replaced), `test_strategy_engine.py`, `test_strategy_eval_display_honesty.py`, `test_html_report.py`, `test_robinhood_portfolio.py`
- [x] Regression proof: 17 new tests fail with the source fix reverted
- [x] Docs: known-issue follow-up 2, `data-layer.md`, `signal-engines.md`, `testing.md`
- [x] `queue_builder._build_risk_context` 0.0 follow-up: checked, harmless (no change)
- [ ] `make local-ci ARGS="--profile pr"`, PR, merge
