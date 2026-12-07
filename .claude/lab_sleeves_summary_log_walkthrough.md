# Lab sleeves summary log line: walkthrough

**Why.** On 2026-12-07 the lab step's first fill came 6.4 minutes after the step began and the log could not say why.
Reading the code gives two candidates of about equal size: the single live mark of the whole lab book (~1,100 open
positions) and the serial quote prelude (~630 names at ~0.3 s each). This change makes the log answer it.

**What a line looks like.**
`lab sleeves: 12 sleeves, 3 with work, 632 orders submitted (filled 632), 0 deferred; mark 190.2 s (1100 positions), quotes 191.0 s (632 of 632), orders 629.5 s; step 1011.4 s (session 2026-12-07)`
(illustrative numbers). Idle cycles: `lab sleeves: 12 sleeves, none with work this cycle (session ...): nothing marked or quoted`.

**How it is measured.** Three `clock()` stamps around the existing phases, using the function's injected clock (the
same one the step deadline uses), so tests drive it with a fake clock and assert exact seconds. `orders_s` covers plan
building, the start-of-day equity record and the paced order loop. The timings also land in `lab_sleeves_status.json`
via `report.to_dict()`.

**Honesty.** A timing that was never measured, or is not finite, prints `n/a`, never 0 (CONSTRAINT #4). The status
counts come from each order record's own status (`filled`, `rejected`, `deferred`, `skipped`), so a deferral or a
cash skip is never reported as a submission.

**What did not change.** Order submission, plans, quotes, the pacer, deadlines, gates and the status file's existing
keys. No settings.

**Verify after deploy.** On the next lab fill day (L5 weekly, Monday 2026-12-14),
`grep "LabSleeves — lab sleeves:" ~/.stockpy_local/logs/investyo.log | tail -2`; compare `mark_s` and `quotes_s`
with the 6.4-minute 12-07 gap (that day ran under the old Background QoS; #1680 applies tonight).
