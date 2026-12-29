# Advice scorecard: walkthrough

## What changed, with one example

Before: AAPL scores 81, the engine says **BUY**, and the suggested size is **0%** because the model's own paper trades
show no edge. The app shows a green BUY and, above the conviction threshold, sends a push.

After: the same call reads **"Watch only: not proven"**, with "Stockpy's own last 41 paper trades don't show an edge once
luck is allowed for" under it, and no push. The stored action is still `BUY`. The call is saved, and 5, 20 and 60 sessions
later it is marked right or wrong against SPY. (The numbers are an illustration.)

## Where to look

1. `shared/advice_label.py`: the wording rule, 100 lines.
2. `engine/advisory.py`: `_aggregate_edge` is the one call both the BUY size and the label come from.
3. `pipeline/advice_log_step.py` + `data/advice_call_store.py`: what is saved, and `base_session_date` (no lookahead).
4. `scripts/fill_advice_outcomes.py`: `window_returns`, held equal to the existing `forward_window_returns` by a test.
5. `shared/advice_scorecard.py`: what "right" means and how luck is kept out.

## What has been run

The build machine has no Stockpy requirements installed (installing them needs the operator's yes), so this is a PARTIAL
run. Pure tests ran with scratch stand-ins for `scipy`, `holidays` and `pydantic_settings`:

| Ran | Result |
|---|---|
| `test_advice_scorecard.py`, statistics part | 27 passed (300 simulated no-edge logs are called an edge under 9% of the time) |
| `test_advice_label.py` | 26 passed, 4 could not import (`robin_stocks` missing) |
| `test_fill_advice_outcomes.py` against an in-memory store | 11 passed |
| `test_pilots_symbols.py`, `test_watch_alerts.py`, `test_alerting.py` | 163 passed, 2 could not import (`robin_stocks` missing) |
| `ruff --select=F821,F822,F823,E9` (the repo's lint gate) | clean |

**Not run yet:** `test_advice_call_store.py`, `test_advice_log_step.py`, the database, API and MCP parts of
`test_advice_scorecard.py`, `TestAdviceHeadline` in `test_advisory.py`, the snapshot-parity and step-order tests,
`make local-ci`, and the web typecheck, vitest and browser check.

## Known limits

- The verdicts take about 11 weeks (5 days), 10 months (20 days) and 2.5 years (60 days) of logging.
- It is read daily, so a narrow win can still be luck. Costs and taxes are not counted.
- The queue, pilot cards and paper screens still print the raw action: they describe orders, not advice.
- The log grows by roughly 100 MB a year (an estimate from about 270 rated stocks a day).
