# Advice scorecard: implementation plan

**Goal.** Show whether Stockpy's BUY / SELL / HOLD advice works, and stop calling a BUY a BUY while its measured edge
isn't above zero.

**Asked for (operator, 2026-12-28):** "Build the scorecard": track every call against SPY, and label unproven ones "not
proven".

## 0. What exists already (checked in live code at f5bd673)

- `engine/advisory.py::evaluate` makes the call. `aggregate_kelly_lower_bound` sizes a BUY, so a BUY with no edge already
  gets 0% but still says BUY. That number is the evidence; no second edge measure is added.
- `data/entry_decision_store.py` + `scripts/fill_entry_decision_outcomes.py` log and score PAPER ENTRIES (5/10/20
  sessions). They hold only `main_pipeline` BUY candidates, so SELL and HOLD, and the advice wording, have nowhere to go.
  The store pattern, calendar, coverage and top-up helpers are reused; that table is not changed.
- `OUTPUT_DIR/history/` snapshots are pruned after 30 days, so they can't serve a 60-session outcome.

## 1. Design

1. **Label** (`shared/advice_label.py`): display text beside the action, never instead of it.
2. **Log** (`data/advice_call_store.py`, `pipeline/advice_log_step.py`): one row per (session, symbol, action), first write
   wins, dated to the first NYSE close after the write.
3. **Outcomes** (`scripts/fill_advice_outcomes.py`): 5 / 20 / 60 sessions, stock and SPY, inside the existing daily job.
4. **Statistics** (`shared/advice_scorecard.py`): right / wrong rules, non-overlapping windows, period-clustered 95%
   range, baseline, minimum sample.
5. **Display**: endpoint, Calibration panel, one line beside calls, MCP text, HTML report label.

## 2. Choices that were not specified

| Choice | Taken | Why |
|---|---|---|
| Fewer than 30 closed paper trades | also "not proven" | Unmeasured is not proven |
| Unproven SELL / HOLD | wording unchanged | A SELL lowers risk; hiding it is the unsafe direction |
| HOLD right / wrong | margin of 2 / 4 / 7% | HOLD claims "nothing worth doing", which needs room; grows with time |
| Holding unknown on a HOLD | not judged | The rule depends on it |
| Enough data | 30 separate calls AND 10 separate periods | `MIN_TRADES_REQUIRED`, `cluster_bootstrap.SMALL_G` |
| Paper-study screens, Robinhood queue, pilot cards | unchanged | They describe orders and rules, not advice |

## 3. Out of scope

Paper studies (no result read or shown), sizing, order rules, the queue, the other six gaps of the 2026-12-28 review.

## AGENT HANDOFF NOTES

- `Recommendation.evaluated_price` is deliberately not named `current_price`: `queue_builder._decision_price` reads that.
- Horizons are also column names; adding one needs a migration.
- Undo: revert the PR; dropping the two new tables is optional (RUNBOOK §3.42).
