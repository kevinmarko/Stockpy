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
- 28 new cases failed before their fix; all pass now.
- 40 stocks, held and flat, 5 price situations (400 rows): the 240 rows with an FMP quote or a Yahoo last price
  are identical; the 160 previous-close rows are now `bar_close` (80) or an unsized HOLD (80), and none is queued.

## Reviews
Two independent agent reviews, plus a third by a local model (`qwen3.8:27b` in Ollama on the operator's Mac Studio).

| Finding | Outcome |
|---|---|
| A bar with volume but blank High/Low was still scored on a NaN close | Fixed, tested |
| Infinite volume was still a 500 | Fixed, tested |
| The signals screen still used Yahoo's previous close (local model) | Fixed, tested |
| Doc said a live Robinhood limit price bounds the order; the default is market orders | Doc corrected |
| Web app wording blamed "no bars in the store" | Reworded in both places |
| A held loser with no usable price is now an unsized HOLD | Intended: no price, no verdict |
| Missing advisory test for a previous close with a stored close (local model) | Wrong: `test_yahoo_previous_close_is_not_a_live_quote` |
| A frame with no Close column at all is a 500 | Not fixed: the store always has the column |
| Yahoo's last price has no age check in the advisory | Pre-existing, listed under "Not covered" |
| The advisory scores a bar with blank High/Low the same way | Pre-existing, listed under "Not covered" |
