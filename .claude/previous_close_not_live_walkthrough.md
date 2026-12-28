# Previous close is not a live price: walkthrough

Details: `docs/known_issues/previous_close_labelled_live_2026_12.md`.

## What changed
- `data/market_data.py`: `Quote.from_previous_close`, set only by the yfinance fallback.
- `engine/advisory.py`: such a quote counts as no live quote.
- `api/metrics_api.py`: no usable price or newest bar gives the "no data" shape, not a 500 or a score.

## What the plan got wrong
The plan called the first item a label problem that could not place an order. The 40-stock simulation found a SELL
at 0.68 conviction, above the 0.65 floor, and the real queue builder marked it placeable. It is now a test with
nothing switched off.

## Evidence
- 22 new cases failed on the old code; all pass now.
- 40 stocks, held and flat, 5 price situations (400 rows): the 240 rows with an FMP quote or a Yahoo last price
  are identical; the 160 previous-close rows are now `bar_close` (80) or an unsized HOLD (80), and none is queued.
