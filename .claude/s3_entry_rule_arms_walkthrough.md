# S3 entry-rule arms: walkthrough (Stage 1)

## What it does
Each cycle, `_execute_broker_orders` already records every main_pipeline BUY candidate, taken or
skipped, along with each rule's verdict. Stage 1 adds three things to that record:
- the regime-veto verdict;
- the HMM risk-on probability;
- the weight a rule-withheld BUY would have had.

Once those decisions reach the entry-decision log, the cycle hands them to `RuleShadowStep` in
memory. The hand-off carries:
- the candidates, in the live loop's processing order;
- the main_pipeline holdings at the start of the cycle;
- the kill switch's state as the cycle starts.

A session with no BUY candidate is handed off too, so it still counts as observed with nothing
bought.

For each S3 arm, `execution/entry_rule_arms.py` replays the candidates in loop order:
- **Rules the arms don't vary** bind every arm: cooldown, earnings, risk-gate checks that fired,
  and sizing failures.
- **Cycle-wide blocks** hold back every arm-only entry. A block is any of:
  - the kill switch on, or unreadable;
  - a live `kill_switch` or `cycle_error` skip;
  - an account-level risk check;
  - an attempted live BUY that failed at the broker or on cash.
- **The run-up and cap rules** are re-decided with the arm's own values. The caps are counted from
  the arm's own legs, plus holdings from before the study, plus live entries that S3 missed.
- **Weights** are rescaled to the arm's regime floor.
- **Entry price:** names live bought open at the live fill; arm-only names open at the decision
  price.

The legs share the live exits (2.5×ATR stop and signal exits) through the existing shadow exit
loop. Legs and the session's `rule_study_runs` marker are written together in one database write,
which is undone as a whole if it fails.

## Arms
Since amendment 8 (2026-11-25, operator: no caps; `.claude/s3_no_caps_control_walkthrough.md`)
arm A is the live control with no entry caps: no daily cap, no sector cap, no run-up cap,
size-down floor 0.25, and regime vetoes skipped on paper. Each other arm puts back one rule:
- B: sector cap 2.
- C: run-up cap 0.10.
- D: regime floor 0.50.
- E: no regime sizing.
- F: regime veto applied.
- G: daily cap 3.

(Before amendment 8, arm A had a sector cap of 2 and B was "no sector cap".)

## Validity
- **Golden test:** the arm-A test drives the real `_execute_broker_orders` against the registered
  S3 and reproduces live's taken set.
- **Live agreement:** the Jaccard overlap between arm A's entries and the live taken rows. It must
  be at least 0.90, over at least 30 live entries.
- **When S3 pauses**, with a WARNING each cycle:
  - while the live settings differ from arm A (the field defaults do differ, so a deployment
    without the 2026-11-23 runtime flags pauses);
  - while the entry-decision log is off.

## Report (`execution/rule_study_read.py`; CLI `scripts/rule_study_report.py`)
- **Sample:** a fixed n of the first 60 observed sessions, or every observed session at the
  26-week hard stop.
- **Each arm's book** is built in calendar time. Each session, it sums weight × (the leg's daily
  return − β × SPY's daily return) over every leg the arm holds.
  - Prices are stored daily closes, from completed sessions only.
  - β is estimated before each leg's entry and shrunk.
- **The test:** D = book_arm − book_A, summed by calendar week. A sign-flip p (exact up to 16
  weeks) per arm, with Holm across the 6 arms at 0.05.
- **Verdicts:**
  - NOT_MEASURED: fewer than 8 divergent weeks, or the smallest possible p is above the arm's Holm
    threshold.
  - ADOPT also needs the drawdown guard, a lost-evidence share ≤ 0.10, and validity.
- **No early results:** nothing is shown while the read is pending.
- **One freeze:** the read is frozen once, never on unavailable data.
- **Ties** go to the arm closer to the control; E is recommended only if D is also ADOPT.
- **Measured zero-edge family ADOPT rate:** 1.0–2.3% across beta ≠ 1, drift and shared style
  factors. The previous entry-cohort read reached 3.7–11.8%.
- **API:** `pilots/rule_studies.py` shows S3 with its own preregistration and progress, and never
  computes results.

## Reviews
- Fable read the plan before the PR.
- Wave 1 had three reviewers. Its fixes:
  - re-registered the arms against the deployed control;
  - loop-order hand-off;
  - cycle blocks;
  - observed-session markers;
  - market adjustment;
  - exact p-values.
- Wave 2 had three reviewers. Its fixes:
  - no-candidate sessions observed;
  - the calendar-time, beta-adjusted test, which fixed the over-rejection;
  - fixed n;
  - broker-outage blocks;
  - atomic writes;
  - fill anchor;
  - bounded reads.
- Two items were deferred:
  - a per-cycle batched closed-trade read for symbols sold this cycle;
  - a ceiling on extra universe symbols across studies.

## Defaults
- S3 is active from 2026-11-24 (moved from 11-25 by amendment 4). Paper only: no orders and no capital.
- No live tunable changed.
- `RULE_STUDY_MAX_UNIVERSE_SYMBOLS` (25) is now a per-study cap.

## Verification
See the PR body for the targeted runs and `make local-ci`.
