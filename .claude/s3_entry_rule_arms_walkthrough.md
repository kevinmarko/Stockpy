# S3 entry-rule arms: walkthrough (Stage 1)

## What it does
Each cycle, `_execute_broker_orders` already records every main_pipeline BUY candidate, taken or
skipped, along with each rule's verdict. Stage 1 adds three things to that record: the
regime-veto verdict, the HMM risk-on probability, and (in memory only) the weight a rule-withheld
BUY would have had. The decisions are handed in memory to `RuleShadowStep`.

For each S3 arm, `execution/entry_rule_arms.py` replays the candidates in loop order:
- Rules the arms do not vary bind every arm.
- The run-up and cap rules are re-decided with the arm's own values. The caps are counted from the
  arm's own legs plus pre-study holdings.
- The weight is rescaled to the arm's regime floor.

The legs share the live exits, through the existing shadow exit loop.

## Arms
- A: live.
- B: no daily or sector caps.
- C: no run-up cap.
- D: regime floor 0.50.
- E: no regime sizing.
- F: regime veto applied.

## Validity
- The arm A golden test drives the real `_execute_broker_orders` and reproduces its decisions.
- Live agreement is the Jaccard overlap between arm A's entries and the live taken rows. It must be
  at least 0.90, or every verdict is SHADOW_INVALID.
- S3 pauses whenever live settings differ from arm A, or the priority queue is on.

## Report
- The report reads on completed ET sessions: 60 sessions with at least 40 divergent, or the 26-week
  hard stop.
- Each arm's paired daily difference from arm A gets a week-clustered sign-flip p-value, with Holm
  across the 5 treatment arms at 0.05, plus the 1.5× worst-week drawdown rule.
- The read is frozen once, and never on unavailable data.

## Defaults
S3 is active from 2026-11-25. No live tunable changed. Paper behavior is unchanged: there are no
orders and no capital.

## Verification
See the PR body for the targeted runs and `make local-ci`.
