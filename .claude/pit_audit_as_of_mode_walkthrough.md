# Walkthrough: PIT audit "as of a past date" (2026-11-20)

## The problem
The point-in-time audit asks: were these fundamentals public by the decision
date? It answered that question about the **newest** cached row. For a past
decision date, the newest row usually carries a later report, so the answer
was FAIL even when the data the platform held back then was fine. The audit was
asking the wrong row. The card already warned about this.

## The fix: choose the row
- **`latest`** (default, unchanged): the newest cached row.
- **`as_of`** (new): the row that was current on the decision date, meaning the
  newest row whose `as_of` day is on or before it
  (`HistoricalStore.read_fundamentals_row_as_of`). Comparing only the day
  (`substr(as_of, 1, 10)`) keeps any timestamp-format rows on the same
  granularity as the decision date.

Every response now names the row it checked (`row_as_of`), so a verdict can be
traced to its evidence.

What a verdict means in `as_of` mode:
- **PASS:** the row held that day was already public.
- **FAIL:** a row the platform already held carried a report dated after that
  day. That is a real data problem, not an artifact of looking at a newer row.
- **UNVERIFIABLE:** nothing was cached yet, or the row has no report date.

## Why it can't leak the future
Rows cached after the decision date are never read in `as_of` mode. A
perturbation test rewrites one future row and adds another, and the result is
identical. That is the repo's lookahead-free test pattern, applied to an audit.

## Verification, layer by layer
| Layer | Check |
|---|---|
| Store + audit | 23 new tests; all 23 fail on the old code |
| HTTP API | real `uvicorn` on a seeded scratch DB: latest FAIL / as_of PASS, no-row UNVERIFIABLE, genuine FAIL, 422 on a bad mode |
| MCP | `run_pit_audit` over a real stdio `ClientSession`: the same answers |
| Webapp, live | Vite (`VITE_USE_MOCK=false`) against that API, Playwright: the requests carry `mode=`, the card shows the row checked, no card console errors |
| Webapp, mock | the same check; the fixture covers every shape (motivating case, no row, undated row, genuine FAIL) |
| Phone | 390 px: no horizontal scroll, the toggle fits |

## Lessons from the browser check
- A fresh browser profile hits the first-run onboarding screen, so the card was
  never on the page. The check sets the onboarding flag first, as a returning
  user's browser has it.
- Scope locators to the component under test. "Symbol" and "Check" also
  matched help buttons elsewhere on the screen.
