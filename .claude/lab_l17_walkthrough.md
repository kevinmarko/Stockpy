# Paper lab L17: walkthrough

**What:** L5's weekly losers, each kept until it ranks in the better half, against L5's own rule. Rules:
`docs/experiments/l17_low_turnover_reversal.md`, committed (`2eb883b7`) before any code. Not read yet: the nightly
scheduler makes the one frozen read. No real L17 number was computed while building.

**How it fits:** `validation/lab_patient_reversal.py` holds the sell rule; ranking, size, timing and costs are L5's. The
read and the live sleeve run the same function on the same bars from 2005-01-01. `lab_guards` has a family of one at
alpha 0.05 / 3. `lab_eligibility.cross_group_control` handles a control that is another group's sleeve.

**Two independent reviews.** Neither found an error in the rule, the books, the gate or L5's output (one re-implemented
the rule from the study text: 0 mismatches in 2,360 synthetic weekly books). Findings and outcomes:

| Finding | Outcome |
|---|---|
| Beta and alpha against the random control, a registered item, were not computed | added, asserted |
| The eligibility record always said L17's guards were unavailable | each group's own family is read |
| A decision delayed by L5 kept a start in the past | starts the next session, paper reads move with it |
| L5's sleeve paused by a safety stop | existing pause rule applies; disclosed in a dated note |
| A restated old price can move the rebuilt book | disclosed; it healed within weeks on synthetic prices |
| The backtest-to-sleeve parity test could not fail (40 names, floor of 50) | compares whole schedules with a small book; two mutations now fail it |
| No test that as-traded prices reach costs, or that L5's sleeve id is checked | added, each shown to fail on the mutation |
| Stale text: arm count, index row, RUNBOOK, mock lists | updated |
| The ranking runs twice per build (about 3 s on 5,300 days x 900 names) | left: the control stays literally L5's function |
