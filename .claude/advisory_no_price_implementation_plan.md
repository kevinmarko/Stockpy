# Plan: advisory must never act on a symbol with no price

## Context

`engine/advisory.py::evaluate()` can return a sized BUY (or a SELL) with no price, labelled
`price_source="live_quote"`. That label is what `execution/queue_builder.py` requires before it sets
`allow_place` on the real-money Robinhood queue.

**Root cause** (`engine/advisory.py`):
1. `price_source` starts as `"live_quote"`, so it claims a quote before one exists.
2. `elif live_quote: current_price = float(bars_df["Close"].iloc[-1])` assigns the very value
   `_latest_bar_close` has just rejected.
3. `if current_price <= 0.0` is False for NaN (and for +inf).
4. `_fetch_quote` accepts whatever `quote.price` holds, so a NaN quote gets in the same way.

This is realistic now: since today's #1828, a yfinance bar with no close is deliberately kept when it
is the latest one.

## What I reproduced (real evaluate → queue → preflight, 40 synthetic stocks, flat and held, `live` mode in a scratch script only)

| Way in | Recommendations | Queue | Agentic preflight |
|---|---|---|---|
| Quote **raises** + NaN last close | BUY up to 3.8%, and SELL | **0 intents** | not reached |
| Quote **returns NaN** + NaN last close | same | **16 BUY + 7 SELL, `allow_place=True`**, no `decision_price` | BUYs vetoed; **all 7 SELLs pass** |

- A raising quote is stopped only by accident: its `quote_unavailable` flag multiplies conviction by
  0.6, under the queue floors.
- The later checks you asked about stop BUYs only. SELLs get through.
- The NaN-quote way in is **not reachable with today's providers**: FMP and yfinance both reject an
  unusable price (`data/market_data.py::_usable_price`). It is a missing second line of defence.
- The raising-quote way in does reach the advisory output (dashboard columns, snapshot, MCP/PWA
  recommendations) with a sized BUY.

## Change (one file of runtime code: `engine/advisory.py`)

1. Start `price_source = "unavailable"`.
2. `_fetch_quote`: accept the price only through `data.market_data._usable_price` (the existing
   finite-and-positive rule; do not write a second one). Only then set `current_price`, `is_stale`
   and `price_source = "live_quote"`. Otherwise log and add `quote_unavailable`.
3. Delete the `elif live_quote: current_price = float(...)` branch.
4. Guard: `if not (math.isfinite(current_price) and current_price > 0.0):` → `_fallback_hold`.

Result: no quote and no usable close → HOLD, size 0, `price_source="unavailable"`. A NaN quote with a
good close → priced from the bar, labelled `bar_close`, never placeable.

**Behaviour changes:** a symbol with no price now shows HOLD instead of a BUY/SELL. A held name gets no
advisory exit that cycle and is retried next cycle. No setting, default or execution mode changes.

**Not changed:** `queue_builder.py`. It already refuses any non-`live_quote` source, and the bug was
the false label. Requiring `decision_price` there would also hold legitimate SELLs that have no forecast.

## Tests first (new `tests/test_advisory_no_price.py`, watched failing before the fix)

Real `evaluate()`, reusing the builders in `tests/test_advisory.py` and `tests/test_queue_builder.py`:
- failed quote + NaN last close → HOLD, size 0, `price_source="unavailable"` (also +inf)
- NaN / inf / 0 quote + NaN close → same
- NaN quote + good close → `bar_close`, never `live_quote`
- **queue:** that recommendation, BUY and held SELL, in `live` mode → no intent
  (today: `allow_place=True`)

## Steps

1. Write the tests, run, confirm they fail for the stated reason.
2. Fix; run the new tests plus `test_advisory*.py`, `test_queue_*.py`,
   `test_queue_decision_price_not_live.py`, `test_agentic_preflight.py`, `test_compose*.py`.
3. Docs: new `docs/known_issues/advisory_no_price_sized_buy_2026_12.md` and its README row; one
   sentence in `docs/architecture/orchestration-entrypoints.md`. `CLAUDE.md` unchanged.
   `.claude/advisory_no_price_{implementation_plan,task,walkthrough}.md`.
4. Regenerate the settings census/liveness files if their freshness test requires it.
5. `make local-ci ARGS="--profile quick"`.
6. Two independent reviews of the diff (two Sonnet agents, given the diff and not my conclusions);
   fix every real finding (fixer agents if there is more than a trivial amount), then re-run the gate.
7. Commit on `goteamgo/fervent-bardeen-pfsmkx`, push, open a ready PR with the gate table, watch it.
8. **Merge:** once the gate and both reviews are clean I will merge it, per `CLAUDE.md` rule 5. Say
   so if you would rather merge it yourself. A running daemon picks the fix up only after a restart.
