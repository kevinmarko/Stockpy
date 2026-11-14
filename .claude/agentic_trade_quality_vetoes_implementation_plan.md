# Agentic trade-quality vetoes — implementation plan

Branch `agentic-trade-quality-vetoes`. Operator approved on 2026-11-14 ("Okay that works yes")
six new BUY-only vetoes for the Agentic preflight, with the thresholds below. This is new capability
under the step-7 freeze, and the operator's OK is that approval. All six are enforced only by the
agentic preflight CLI the `rh-risk-manager` runs; no other path changes. **SELLs are never vetoed by
these.** Missing data → the BUY is vetoed (fail closed), except where noted.

## Vetoes (P — `execution/agentic_preflight.py`)
| # | Code(s) | Rule | Constant (CLI override) |
|---|---|---|---|
| 1 | `spread_too_wide`, `spread_unavailable` | spread_bps > 50, or bid/ask missing | `MAX_SPREAD_BPS=50` (`--max-spread-bps`) |
| 2 | `above_buy_zone`, `price_ran_up`, `signal_price_unavailable` | ask > top of `context.buy_range`; with no parseable range, `drift_vs_signal_pct` > 3; neither available → veto | `MAX_DRIFT_PCT=3.0` (`--max-drift-pct`) |
| 3 | `open_buy_order_exists`, `open_orders_unavailable` | an open (queued/unconfirmed/confirmed/partially_filled) BUY for the same symbol; open BUY notional (remaining qty × limit, else ask) is reserved against buying power + gross cap and counted in the symbol's weight; open-orders file missing/unreadable or an amount unknown → veto every BUY | CLI `--open-orders <file>` (raw `get_equity_orders`) |
| 4 | `declined_recently` | a BUY for the same symbol declined within 5 calendar days (approvals ledger events with ts; approvals payload terminal items with a timestamp) | `DECLINE_COOLDOWN_DAYS=5` |
| 5 | `sector_limit`, `sector_unavailable` | after this BUY, more than 2 open Agentic positions in its sector (held + this cycle's earlier survivors; adding to an existing position doesn't add a position); intent sector unknown → veto; held positions with unknown sector don't count and are listed in `limits.held_sector_unknown` (disclosed, so one ETF can't freeze the burn-in) | `MAX_POSITIONS_PER_SECTOR=2` |
| 6 | `daily_loss_limit`, `daily_loss_unavailable` | day P&L = Σ held qty × (last − previous_close) / total_value < −2% → veto BUYs; any held position missing last or previous_close → unavailable veto; record `limits.daily_pnl_pct` | `MAX_DAILY_LOSS_PCT=2.0` |

Sector source: the queue's new top-level `symbol_sectors` (below). All constants live in the module
next to the existing defaults; every new field serializes into preflight.json.

## Queue + prompts (Q)
- `AgenticQueueStep` passes `{symbol: rec.sector}` for **every** recommendation in `ctx.recommendations`
  (HOLDs included, so Agentic-held names are covered) into `compose_and_emit(..., symbol_sectors=)` →
  queue payload top-level `symbol_sectors` (null for ""/"Unknown"/"n/a"). Additive; regenerate goldens.
- `rh-risk-manager`: gains read-only `get_equity_orders` (three prefixes; allowlist test); fetches the
  Agentic account's open orders (all pages), saves `$RUN_DIR/inputs/open_orders.json` (via `assemble`
  when captured), passes `--open-orders`; makes sure held-symbol quotes are fetched (they carry
  `previous_close`); explains the new codes. Skill + `.agents` mirror where they list preflight checks.

## Outcome measurement (R — `execution/agentic_review.py`, no veto)
`review.json` gains `feedback`: per-strategy hit rate of approved trades past their horizon (direction
right / wrong / too_early), fill slippage in bps vs the preflight's limit/ref price, approval latency
(placed → approved/declined event), operator decline rate. Nulls when unmeasurable; never a default.

## Separately (asked after merge, it's a live setting)
`ROBINHOOD_LIMIT_BUFFER_BPS` 0 → 25 (limit orders instead of market) — via the runtime flags store,
only on the operator's explicit yes.

## Verification
Targeted tests for every code incl. fail-closed paths and SELL exemption; e2e fixtures updated;
goldens regenerated (additive only); `make ci`, `make local-ci`; daemon restart.
