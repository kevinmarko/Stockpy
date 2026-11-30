# Lab start 2026-12-01: walkthrough

- **Decision (operator, 2026-11-30):** paper lab starts 2026-12-01. The frozen reads of
  2026-11-28 passed the gate for L1, L3, L5, L6 and their controls. No rule, arm, gate or
  statistic changes. Holm and lottery guards remain adoption conditions, not trading conditions.
- **Dates:** start 2026-12-01 (was 2027-01-04, -34 days). Fidelity read 2027-02-26, edge read
  2027-11-30 (same 34-day shift of 2027-04-01 and 2028-01-03). L4/L7/L8 keep the old dates; L2
  unchanged.
- **Behavior change to know:** `lab_eligibility` decides a group on the first pass whose last
  finished session is on or after the session before its start, so the 2026-11-30 evening pass
  (or the next one) decides the groups and writes the first targets; the first fills are the
  first regular-hours cycle on or after the first signal's fill day. Timer must be installed now.
- **Verification:** see the commit message and the report; results are not restated here.
