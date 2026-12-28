# Advisory no-price HOLD: walkthrough

**Change:** three small edits in `engine/advisory.py::evaluate()`. A stock with no finite, positive price now always
gets the existing "no usable price" HOLD. Write-up: `docs/known_issues/advisory_no_price_buy_2026_12.md`.

## Simulation (40 synthetic stocks, 8 cases, Kelly fixed at 4%, calm market)

| Case | Before | After |
|---|---|---|
| Failed quote, latest close missing | 19 BUY (up to 3.6%), 21 HOLD, all labelled `live_quote` | 40 HOLD, `unavailable` |
| Failed quote, last two closes missing | 40 HOLD labelled `live_quote` | 40 HOLD, `unavailable` |
| The six cases with a live quote (240 results) | - | Identical |

## Review findings

| Finding | Outcome |
|---|---|
| The queue test passed on the old code: a failed quote's PARTIAL conviction never clears the floor | Fixed: it now uses a NaN quote, which failed on the old code. The plan and write-up overstated the reach and were corrected |
| Undoing only the removed branch, or only the guard, fails no test | Accepted: with the quote check in place, each is a second barrier for the same case |
| One cycle of HOLD on screens and a possible double `action_change` alert | Existing fallback behaviour; documented |
| `api/metrics_api.py::_current_price` can return a NaN bar close | Older, display only, not changed here |

No setting, model, gate or cap changed.
