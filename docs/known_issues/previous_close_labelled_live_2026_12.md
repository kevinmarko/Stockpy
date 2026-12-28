# Yahoo's previous close passed as a live price, and a blank bar crashed the signals screen (2026-12)

**Status:** fixed 2026-12-28; live after the next daemon and metrics API restart. No setting, threshold or
execution mode changed. Leftovers of [`advisory_no_price_sized_buy_2026_12.md`](advisory_no_price_sized_buy_2026_12.md).

## 1. A previous close was labelled `live_quote`

When an FMP quote call fails, the chain asks Yahoo. With no last price, `YFinanceProvider.get_latest_quote`
returns Yahoo's *previous close*. The advisory labelled that `live_quote`, the label the Robinhood queue
requires for `allow_place`. Yahoo's previous close is the close before its newest day, so it can be a session
older than the close already stored.

**Reach (reproduced offline, `live` mode).** Yahoo quotes are marked stale, which multiplies conviction by 0.8.

| Decision | Conviction | Floor | Placeable |
|---|---|---|---|
| Strongest BUY | 0.68 | 0.85 | No |
| Ordinary SELL | 0.52 | 0.65 | No |
| STRONG BUY signal turned into a SELL (held at a loss, bearish forecast) | 0.85 x 0.8 = 0.68 | 0.65 | **Yes** |

1 of 40 synthetic held stocks produced such an order. The agentic preflight's price-drift veto covers BUYs
only, and `ROBINHOOD_LIMIT_BUFFER_BPS` defaults to 0, so queue orders are market orders. What still stood in the
way is the operator's approval of every live order. Not known to have happened in production.

**Fix.** `Quote.from_previous_close` marks the fallback. The advisory treats it as no live quote: the newest
stored close prices the name (`bar_close`, PARTIAL, never placeable), or the result is an unsized HOLD.
The metrics API (signals and forecast) follows the same rule, so its scores and the
advisory action beside them use one price. Other displays still get the price, marked stale. [#1832](https://github.com/kevinmarko/Stockpy/pull/1832) covers a
*frozen* FMP quote; this covers a *failed* one.

## 2. The signals screen returned a 500, or scored a missing price

The newest daily bar is kept even when it is blank ([`missing_close_bars_2026_12.md`](missing_close_bars_2026_12.md)).
`GET /metrics/signals/{symbol}` handled one badly even with a good live quote:

- **Volume blank too:** a 500, from `int(NaN)`.
- **Volume present, High/Low blank (the usual shape):** a 200 with a score. `MarketBarDTO` clamps the close
  between High and Low, which turned the good quote into NaN, and modules read 0 as if measured.

**Fix.** With no usable price, or a newest bar with a missing Open, High, Low or volume, the breakdown is the
existing "no data" shape (`final_score: null`, `modules: []`), and `/metrics/signals/importance` leaves the stock
out of its averages. A blank Close alone is still priced by the quote. The web app's message now says so. The
forecast endpoint is unchanged: its numbers were already null.

## Not covered

- **The advisory builds its bar the same way** (`engine/advisory.py`, Step 2), so a newest bar with a blank High or
  Low is scored on a NaN close there too, still labelled `live_quote` / `OK`. In the 40-stock simulation the action
  changed for 44 of 80 rows. Pre-existing and open.
- **Yahoo's *last* price has no age check on the advisory path.** yfinance reads it from its daily history, so when
  that lags it is an older session's close with `from_previous_close` false. Pre-existing and open.
- An ordinary Yahoo *last* price is still a stale `live_quote`, so the same loss exit can be placeable on a
  delayed price. That is the existing rule for delayed quotes.
- `YahooFundamentalsProvider.get_fundamentals` lets a NaN last price hide a good previous close. The valuation
  fields come out blank, not wrong.

Tests: `tests/test_advisory_no_price.py`, `tests/test_metrics_api.py`,
`tests/test_market_data_yfinance_quote_validity.py`.
