# Advisory no-price fix: walkthrough

The write-up is `docs/known_issues/advisory_no_price_sized_buy_2026_12.md`.

## Code (`engine/advisory.py`)
- `_fetch_quote` accepts a price only through `data.market_data._usable_price`, and only then sets
  `price_source="live_quote"`.
- The branch that re-assigned a rejected last close is gone.
- The no-price guard requires a finite positive price.
- `Recommendation.price_source` defaults to `"unavailable"`.

## Review findings
| Finding | Outcome |
|---|---|
| The "quote raises" queue tests passed on the old code (PARTIAL discount) | Fixed: discount switched off in those tests; all four queue refusals now fail on the old code |
| Nothing pinned the finite-price guard | Fixed: new test forcing a NaN bar close |
| One assertion only checked its own fixture | Fixed |
| `price_source` defaulted to `"live_quote"` | Fixed; three test fixtures now state `live_quote` |
| Private `_usable_price` import | Kept: reusing the rule beats writing it again |
| yfinance `previous_close` served as a quote | Older, data layer; recorded as not covered |
| A 1e-9 quote rounds `decision_price` to 0.0 | Older, unrealistic; the preflight treats 0 as no price |
| A priced BUY with no forecast has no `decision_price` | Older; the preflight vetoes it |

Not changed: `execution/queue_builder.py`, settings, execution mode.
