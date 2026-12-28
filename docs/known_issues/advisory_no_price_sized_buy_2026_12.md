# Advisory could size a BUY, or issue a SELL, with no price (2026-12)

**Status:** fixed 2026-12-28; live after the next daemon restart. No setting or execution mode changed.

## What was wrong

`engine/advisory.py::evaluate()` rejected a price only when `current_price <= 0.0`, which is False for
NaN and +inf. Two routes put such a price there, both leaving `price_source="live_quote"`:

- the quote call **raised** and the newest bar's Close was NaN or inf: the close `_latest_bar_close`
  had just rejected was assigned again;
- the quote **returned** a NaN or inf price: it was taken as it came.

A newest bar with no close is a real input: since
[`missing_close_bars_2026_12.md`](missing_close_bars_2026_12.md) it is kept, not dropped.

## Reach (reproduced offline, 40 synthetic stocks, flat and held, `live` mode)

| Route | Recommendations | Queue | Agentic preflight |
|---|---|---|---|
| Quote raises | BUY up to 3.8%, and SELL | no intents | not reached |
| Quote returns NaN | same | 16 BUY and 7 SELL with `allow_place=true`, `decision_price` null | BUYs vetoed (`signal_price_unavailable`); all 7 SELLs passed |

- The raising route was kept out of the queue only indirectly: `quote_unavailable` makes the result
  PARTIAL, which multiplies conviction by 0.6, under both queue floors. The sized BUY still reached
  the advisory output (dashboard columns, snapshot, API and MCP recommendations).
- The returned-NaN route was **not reachable with the FMP or yfinance providers**, which already
  reject an unusable price (`data/market_data.py::_usable_price`).
- The preflight's price checks are BUY-only, so it would not have stopped a SELL.

## Fix

- A quote counts only if `_usable_price` accepts it; only then is `price_source` `"live_quote"`.
- A rejected last close is never re-assigned.
- With no finite positive price the result is the unsized `HOLD`, `price_source="unavailable"`.
- `Recommendation.price_source` now defaults to `"unavailable"` (it defaulted to `"live_quote"`,
  so a recommendation built without a quote claimed one; no queue path did that).
- A NaN quote with a good stored close is priced from the bar, `"bar_close"`, which the queue never
  places.

A held symbol with no price now gets no advisory exit that cycle and is evaluated again next cycle.

## Not covered

The yfinance provider returns `previous_close` as a quote when there is no last price
(`YFinanceProvider.get_latest_quote`), so the advisory still labels that `"live_quote"`, with the
quote marked stale.

Tests: `tests/test_advisory_no_price.py`.
