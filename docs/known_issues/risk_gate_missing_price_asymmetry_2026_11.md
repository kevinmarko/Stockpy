# Risk gate: a missing price passes the position-size check, a NaN one fails it (2026-11)

**Status:** Investigated, then pinned rather than changed (2026-11-25, operator decision). There is no
behaviour change. Raised while closing backlog B7 (`yfinance_quote_nan_price_cached_2026_11.md`, PR #1471).

## The asymmetry

`execution/risk_gate.py::PreTradeRiskGate.max_position_size_check` treats a BUY's price two ways:

| `RiskContext.current_prices[symbol]` | result for a risk-increasing BUY |
|---|---|
| missing | **passes**, with "no market price — skipping" |
| NaN / non-finite | **fails closed** |
| finite | measured: `qty × price` against `max_position_size_pct × equity` |

Risk-reducing orders (exits) skip the check in every case.

The gap the asymmetry opens is a builder whose price lookup failed and that **left the symbol out** of the
risk context. Its BUY passes a check that would have blocked it had the failed price been recorded as NaN.
That happened in `broker_live_execution_mcp.py` until #1471.

## Audit of every production builder (2026-11-25)

| builder | can a risk-increasing BUY reach the gate with a missing price? |
|---|---|
| `main_orchestrator.py` (paper pipeline) | No. `to_numeric(final_df["Price"])` covers every symbol, so an unpriced row is NaN and the check fails closed. |
| `broker_live_execution_mcp.py` (live MCP) | No, since #1471: a failed quote is recorded as NaN. |
| `execution/forward_test_sleeves.py` | No. A non-finite SPY price skips every plan before any order; a missing price only reaches the gate on exits. |
| `execution/module_sleeves.py` | No. An opening order needs `isfinite(px) and px > 0` before `qty` is computed. |
| `execution/rule_arm_sleeves.py` | No. A non-finite quote is skipped before `qty`. |
| `execution/flatten_proposal.py` | No. It emits SELLs only. |
| `execution/regime_explainer.py` | No. It is a macro-only probe and never submits an order. |
| `execution/queue_builder.py` (Robinhood queue) | **Yes, by design.** BUYs of unheld symbols carry no price ("the headless pipeline has no live price"). |

The Robinhood-queue skip is bounded in other ways:

- the intent is **notional-sized**: `target_notional` is equity × pct, capped by `max_notional_per_order`;
- `qty` is left null and resolved downstream from a **live** quote by the execution skill;
- Robinhood's `review_equity_order` runs next, and then the operator's per-trade confirmation.

## Decision

Changing the gate so that a missing price fails closed would close no real hole. Its only effect would be to
block **every new-position BUY in the Robinhood queue**. The operator chose to pin the asymmetry instead of
changing it:

- **`tests/test_risk_gate_missing_price_invariant.py`**:
  - `TestGateAsymmetry` pins the four behaviours above, so any gate change is a deliberate, reviewed edit.
  - `TestRobinhoodQueueUnpricedBuyIsNotionalBounded` checks both halves of the queue's safety together: the
    gate skips an unheld BUY, **and** that same intent has `qty=None` and a `target_notional` within the
    per-order cap.
  - `TestEveryRiskContextBuilderIsReviewed` is an AST guard. Every production `RiskContext(...)` call must
    be in a reviewed allowlist that records how it handles a BUY's price, and a stale entry also fails.
- A docstring note on `max_position_size_check` explaining the asymmetry. It is comment-only.

## Verification that the guards work

The guard tests were mutation-checked:

- A throwaway production file that built a `RiskContext` and left a failed price out failed
  `test_no_unreviewed_builder` by name.
- Removing the per-order notional cap from `queue_builder.py` failed the queue pin with
  `assert 500.0 <= 300.0`.

Both mutations were reverted.

## If this is revisited

Making a missing price fail closed is only safe once the queue builder passes the cycle's decision price
(`rec.decision_price` / `current_price`) for unheld BUYs. That is a real-money gating change and needs its own
plan.
