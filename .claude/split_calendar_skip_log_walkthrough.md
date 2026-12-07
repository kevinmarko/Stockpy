# Walkthrough: split calendar gate savings are logged

## What changed
- `pipeline/production_steps.py::PaperCorporateActionsStep._log`: a new INFO line, placed right before the
  dividend line, reading `Paper corporate actions, <ledger> (<date>): N split call(s) skipped by the calendar,
  M calendar row(s) /splits did not list.` N is `report.split_calendar_skipped`, M `report.calendar_disagreements`.
  It appears only when N or M is non-zero. The lab ledger is the only one that runs the gate, so it is the only
  one that can log it.
- The block uses `getattr(..., None) or []` and a `try/except`, so a stand-in report, a non-sized value or a
  failing telemetry sink never raises out of the step.
- `tests/test_paper_corporate_actions.py::TestCalendarGateTelemetryLines` (10 tests incl. 3 parametrized cases).
- `docs/known_issues/paper_corporate_actions_2026_11.md`: dated note.

## What did not change
No setting, default, gate rule, marker, ledger, schema, order path or real-money switch. The gate's behavior is
identical; only a log line was added. Defaults changed: none.

## Verification
- Failing first: against the unmodified `production_steps.py`, 4 of the 10 new tests fail (the line-presence
  ones); the 6 "no line / never raises" guards pass both ways, as they should.
- `tests/test_paper_corporate_actions.py`: 163 passed.
- `scripts/local_ci.py --profile quick`: see the PR description for the pasted table.

## Reading the line
`3 split call(s) skipped by the calendar` means three per-symbol `/splits` requests were replaced by the day's
single `/splits-calendar` read. `M calendar row(s) /splits did not list` is the existing disagreement signal: the
calendar named a split `/splits` did not confirm, so nothing was applied (a split is only applied from `/splits`).
