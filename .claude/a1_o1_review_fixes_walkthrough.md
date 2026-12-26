# A1 / O1 review fixes: walkthrough (2026-12-23)

The nine fixes are listed in `a1_o1_review_fixes_implementation_plan.md`. No data existed, so the
registered rules could change; each study file carries a dated note.

What the two reviews of the diff changed:

- The textbook two-look threshold (p < 0.0147) gave 8.3% false verdicts with the bootstrap the study
  uses (8,000 simulated null studies); 0.0075 gives 4.9%. The power table follows it.
- The decision rule became an outcome table, so the read script needs no judgment.
- 18 launches a session (one per tick) instead of 8, which an outage from 09:45 used up by 11:30.
- A valid answer that cannot be saved is not asked for again; answers are counted by a marker written
  before validation; no "no decision" push while the kill switch is on.
- The plan waits when a name an arm wants has an unconfirmed price, instead of dropping it for good
  from the arm that does not hold it yet.
- A price with no quote time (the fallback source) cannot confirm itself.

Known limits, disclosed in the study file: a bad low print on a name nobody holds, a bad high print
on a holding, and a crash first seen after the close gives no mark that day.
