# Task: record the macro inputs behind each paper decision

- [x] Confirm the `fetch_macro_raw()` caller note is already closed in code (docs fix only)
- [x] `execution/trade_context.py::macro_inputs_snapshot()` + `macro_inputs` on entry / exit / stop contexts, schema v2
- [x] `main_orchestrator._execute_broker_orders` passes `macro_dto` to both exit builders
- [x] Tests: `tests/test_paper_trade_entry_exit_context.py`, `tests/test_execute_broker_orders.py`
- [x] Docs: known-issue write-up, known-issues index, `docs/architecture/execution.md`
- [ ] `make local-ci` green, PR opened and merged
