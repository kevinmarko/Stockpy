# Advice scorecard: walkthrough

## What changed, with one example

Before: AAPL scores 81, the engine says **BUY**, and the suggested size is **0%** because the model's own paper trades
show no edge. The app shows a green BUY and, above the conviction threshold, sends a push.

After: the same call reads **"Watch only: not proven"**, with "Stockpy's own last 41 paper trades don't show an edge once
luck is allowed for" under it, and no push. The stored action is still `BUY`. The call is saved, and 5, 20 and 60 sessions
later it is marked right or wrong against SPY. (The numbers are an illustration.)

## Where to look

1. `shared/advice_label.py`: the wording rule, 100 lines.
2. `engine/advisory.py`: `_read_edge` is read once per call; the BUY size and the label both come from it.
3. `pipeline/advice_log_step.py` + `data/advice_call_store.py`: what is saved, and `base_session_date` (no lookahead).
4. `scripts/fill_advice_outcomes.py`: `window_returns`, held equal to the existing `forward_window_returns` by a test.
5. `shared/advice_scorecard.py`: what "right" means and how luck is kept out.

## What has been run

2026-12-29, on a Linux cloud machine with the full `requirements.txt` and `npm ci`, on top of main `a54f19e3`:

| Ran | Result |
|---|---|
| Offline Python suite (`local_ci --only offline`) | 30,190 passed, 30 skipped, 3 failed; those 3 fixed and re-run green with their whole files (127 passed) |
| Slow Python suite (`local_ci --only slow`) | 74 passed |
| Quick gate: lint, web typecheck, web build, bandit, repo guards | pass (167 guard tests) |
| Web tests (Vitest) | 2,795 passed |
| End to end on a throwaway database that already held data | 16,201 made-up calls logged, filled and scored; random BUYs got "No clear edge"; dropping the two tables left the old data as it was |

The full run found and this branch fixed: `evaluate()` read the closed trades twice per symbol outside a sizing cycle (it now
reads the edge once and shares it with the size), one unregistered process cache, one web test with a syntax error, and older
tests that pinned the step count, payload keys and "BUY" wording.

**Not run:** the browser check (no browser on the build machine and its download is blocked there), tests that need the live
network, and anything on the Mac mini or with real stored data.

## Known limits

- The verdicts take about 11 weeks (5 days), 10 months (20 days) and 2.5 years (60 days) of logging.
- It is read daily, so a narrow win can still be luck. Costs and taxes are not counted.
- The queue, pilot cards and paper screens still print the raw action: they describe orders, not advice.
- The log grows by roughly 50 to 100 MB a year (50 measured with 270 made-up calls a day).
