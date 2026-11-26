# B7 close-out + yfinance quote usable-price rule: walkthrough (2026-11-25)

Plan: `.claude/fmp_quote_reject_bad_price_implementation_plan.md`. Write-up:
`docs/known_issues/yfinance_quote_nan_price_cached_2026_11.md`.

## What I found
- **B7 was already done.** #1410 fixed FMP quotes accepting a 0/NaN price, and #1427 pinned it.
  `TestFMPQuoteRejectsUnusablePrice` and `TestFMPQuoteValidityB7` give 39 passed on main. Only the backlog
  entry was stale.
- **B7's goal still failed through yfinance.** `YFinanceProvider.get_latest_quote` returned a `Quote` with
  `price=NaN`, which the composite cached for 30 s and counted as a serve. It also let a negative price through,
  and a NaN `last_price` shadowed a valid `previous_close`. A test pinned the NaN-price Quote deliberately.
- **The caller audit found a live-execution interaction.** `PreTradeRiskGate.max_position_size_check` passes on
  a missing price and fails closed for a BUY on a NaN one. `broker_live_execution_mcp.confirm_live_trade` left a
  failed quote out of the risk context, so making yfinance raise alone would have turned today's block into a
  pass.

## Operator decisions (AskUserQuestion, 2026-11-25)
1. Close B7 and fix yfinance.
2. Keep the live path fail-closed by recording a failed quote as NaN. This is stricter for outages and never
   looser.

## Evidence
Regression file `tests/test_market_data_yfinance_quote_validity.py`, plus the replaced pinned test in
`tests/test_market_data.py`:

| case | before (origin sources) | after |
|---|---|---|
| no usable price (6 parametrized cases) | `DID NOT RAISE MarketDataError` | raises |
| NaN last price + previous close 142.0 | price NaN | 142.0 |
| composite, yfinance-only and FMP chain | NaN-price Quote cached and served | raises; nothing cached; next call re-asks |
| live MCP BUY with a failed quote | **reached the broker** (`'broker.submit_order must not be reached'`) | blocked by `max_position_size` |
| valid last price | pass (guard) | pass |

Totals: before 11 failed and 1 passed; after 12 passed.

Sweep: 2218 passed across 60 test files, covering every audited caller's tests and the risk gate.

Quick gate after rebasing onto origin/main (1 new docs-only commit, #1467; clean worktree, HEAD 5c1509a):

| step | result | time |
|---|---|---|
| lint | PASS | 0.2s |
| webapp-typecheck | PASS | 21.1s |
| webapp-test | PASS | 141.7s |
| webapp-build | PASS | 23.5s |
| bandit | PASS | 17.8s |
| ml-audit | SKIPPED (no watched path changed) | 0.0s |
| ml-lookahead | SKIPPED (no watched path changed) | 0.0s |

## Defaults / real-money effect
No setting or default changed, and `risk_gate.py` is not changed. Real-money effect, stricter only: in the live
MCP tool (`confirm_live_trade`), a risk-increasing BUY whose quote fetch fails is now blocked by the position-size
check. Before, it was blocked only when the quote came back NaN, and it **passed** on a provider exception.
Risk-reducing orders are unaffected.
