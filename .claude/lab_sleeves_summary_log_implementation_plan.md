# Lab sleeves summary log line: implementation plan (2026-12-07)

## Problem
`LabSleeveStep` (`execution/lab_sleeves.py::run_lab_sleeves`) logs no line of its own on a run with work. On the
2026-12-07 fill day the step ran 1011 s and 6.4 minutes passed before the first fill with nothing in `investyo.log`
to say whether that was the book's mark, the quote prelude or something else. The rule-arm and module sleeves each
log a one-line summary; the lab step did not.

## Change (observability only)
1. `LabSleeveReport.timings` (new dict field): `mark_s`, `positions_marked`, `quotes_s`, `quotes_fetched`,
   `quotes_needed`, `orders_s`, `step_s`, measured with the injected `clock` (tests use a fake clock).
2. `summary_line(report)`: one string with sleeves, sleeves with work, orders submitted with a per-status count,
   deferred, and the phase timings; a missing or non-finite timing prints `n/a`.
3. Log it at INFO at the end of a run with work (before the existing prelude-cut WARNING), and a one-line
   "none with work" note when every sleeve is skipped. Gated runs (disabled, before start, not regular hours) log
   nothing new.

No order, plan, quote, fill or gate behavior changes. Defaults changed: none.

## Tests
`tests/test_lab_sleeves.py`: phase timings and the line on a run with work; rejects counted separately; a prelude-cut
run still logs with its deferrals; the no-work line with empty timings; a gated run logs no summary; `n/a` for a
missing timing.

## Documentation
`docs/known_issues/lab_sleeve_fill_day_duration_2026_12.md` (dated 2026-12-07 section: the measurement, the
L7 under-count in the 2027-01-04 estimate, the new line) and its `docs/known_issues/README.md` row.
