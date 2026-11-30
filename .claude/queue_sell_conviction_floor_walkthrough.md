# Queue SELL conviction floor: walkthrough

**Why.** The queue's only conviction floor (0.85) was tuned for BUYs. Advisory SELLs are 0.65, or 0.80 for a Case A loss-cutting exit, so exits were filtered out before the risk gate ever saw them. The advisory golden showed it: a KO exit at 0.80 (13% under cost, bearish forecast) was silently missing.

**What changed.**
- `queue_builder.conviction_floor(action, config)` returns 0.85 for a BUY and 0.65 for a SELL. The SELL floor is never above the BUY floor, because the composer runs the builder with `min_conviction=0.0` after filtering itself.
- The builder and the composer both call it.

**Verified.**
- `tests/test_queue_sell_conviction_floor.py` (10 tests): 5 fail on the old code.
- All 27+ test files that import queue_builder, compose or the advisory goldens: 2026 passed.
- The regenerated golden adds exactly one intent: the KO SELL, `allow_place: false` in review mode.

**Live effect.** In primary queue mode, advisory exits now appear in `execution_queue.json`, and the agentic cycle sends them to the phone. Each still needs the operator's tap. BUYs and every gate are unchanged.
