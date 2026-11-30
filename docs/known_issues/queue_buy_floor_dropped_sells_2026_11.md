# The real-money queue's BUY-tuned conviction floor dropped advisory SELLs (2026-11)

**Status:** fixed 2026-11-30 (wiring audit finding w173; operator chose a 0.65 SELL floor).

## Symptom
Ordinary advisory exits (RISK REDUCE) never reached `execution_queue.json`, so they never reached the operator's phone for approval. That included exits of Agentic-only holdings, which `execution/agentic_holdings.py` exists to make possible.

## Root cause
`execution/queue_builder.py` and `execution/compose.py::compose_targets` applied one floor, `CONFIG["min_conviction"]` = 0.85, to both sides. The advisory (`engine/advisory.py` CONFIG) gives an ordinary SELL `conviction_sell` = 0.65, and a loss-cutting Case A exit at most `conviction_strong_sell` = 0.80. Data-quality multipliers only lower these. So almost no SELL could clear 0.85. In the committed advisory golden, a KO Case A exit at 0.80 (13% below cost, bearish forecast) was silently dropped.

## Fix
- `queue_builder.conviction_floor(action, config)` is the single source of the floor.
- BUY: `min_conviction` (0.85, unchanged).
- SELL: `min_conviction_sell` (0.65), never above the BUY floor.
- Both the builder and the composer use it.

The regenerated golden gains exactly one intent, the KO exit, in review mode with `allow_place: false`.

## What did not change
- The BUY floor stays at 0.85.
- The risk gate, the kill switch, the per-order cap and the Agentic preflight are unchanged.
- Every real order is still placed only after the operator taps approve in the Robinhood app.
- A SELL whose conviction the data-quality multipliers pushed below 0.65 is still dropped.

## Tests
`tests/test_queue_sell_conviction_floor.py`. 5 of its 10 tests fail on the old code. The advisory golden is updated.
