# Queue SELL conviction floor: implementation plan (wiring audit w173)

Operator decision, 2026-11-30 (AskUserQuestion): "SELL floor at 0.65 (Recommended)". Keep 0.85 for BUYs. Let SELL/exit intents through at the advisory's own SELL conviction.

1. In `execution/queue_builder.py`, add `CONFIG["min_conviction_sell"] = 0.65` and `conviction_floor(action, config)`. The SELL floor is `min(min_conviction, min_conviction_sell)`, so it is never stricter than a caller's lowered BUY floor. `_intent_dict` takes `min_conviction_sell`.
2. In `execution/compose.py::compose_targets`, apply a per-action floor through the same helper.
3. Tests: a new `tests/test_queue_sell_conviction_floor.py`, plus regenerating the advisory golden (expected: one new SELL intent).
4. Docs: `docs/architecture/execution.md` (queue_builder and compose entries), plus a known-issues write-up and its README row.
5. Gate: the targeted tests, then `local_ci.py --profile quick` (the real-money quick tier while no real money trades).
