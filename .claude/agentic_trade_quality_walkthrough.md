# Agentic trade-quality vetoes — walkthrough

Plan: `.claude/agentic_trade_quality_vetoes_implementation_plan.md`. Operator approved the six BUY-only
vetoes and thresholds on 2026-11-14 (new capability under the freeze; this is the OK). Built by three
agents (P: preflight, Q: queue + prompts, R: review feedback), integrated by the lead.

## What a BUY must now clear (Agentic preflight CLI; SELLs never blocked by these)
| Check | Blocks when | Missing data |
|---|---|---|
| Spread | bid/ask spread > 50 bps | `spread_unavailable` |
| Run-up | ask > 3% above the signal's `decision_price` | `signal_price_unavailable` |
| Resting orders | an open BUY for the symbol; open BUY dollars also reserved against buying power / gross cap and counted in the symbol's weight | `open_orders_unavailable` |
| Declines | operator declined a BUY of the symbol within 5 days | — |
| Sector | > 2 Agentic positions in the BUY's sector after it | `sector_unavailable` (BUY's own sector unknown, or no `symbol_sectors`) |
| Daily loss | held positions' day change < −2% of account value | `daily_loss_unavailable` |

## Change from the approved proposal (operator decision, 2026-11-14)
The proposal also blocked a BUY "above the advisory's Buy Zone". That zone is a pullback zone whose top
is 0.5×ATR below the signal price (`strategy_engine.apply_tactical_ranges`), so it would have blocked
almost every BUY. The operator chose the drift rule only; `above_buy_zone` is recorded on each verdict
as a measurement and never vetoes.

## Plumbing
- The daemon's `AgenticQueueStep` passes `symbol_sectors` (every recommendation, HOLDs included) into
  the queue; the risk manager fetches open orders with its new read-only `get_equity_orders` tool and
  passes `--open-orders`.
- Daily P&L uses each held stock's `adjusted_previous_close` (else `previous_close`) from the quotes the
  risk manager already fetches — Robinhood's portfolio data has no account-level previous close here.
- Verdicts gain `strategy` (from the intent), `sector`, `buy_zone_high`, `above_buy_zone`.

## Outcome feedback (measurement only)
`review.json` → `feedback`: hit rate by strategy, fill slippage (bps, positive = worse), approval
latency, decline rate. Never changes READY/NOT READY.

## Known effects
- A held position with an unknown sector (e.g. an ETF) doesn't count toward the sector limit; it is
  listed in `limits.held_sector_unknown`.
- Buying power over-reserves for open orders (Robinhood likely holds cash for them already) — by design.
- A BUY whose recommendation had no forecast has no `decision_price` and is blocked
  (`signal_price_unavailable`).
- Goldens: `execution_queue.golden` gained only the `symbol_sectors` key.
