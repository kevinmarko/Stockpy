# Walkthrough: lab dividends-calendar gate

## What changed
- `data/fmp_client.py::dividends_calendar` and `data/dividend_calendar.py`: one `/dividends-calendar` request per ET day
  for `[today-8, today]`, memory + disk copy, single-flight, 900 s failure memo, plan latch, row cap 2,500 = unknown.
  Only `symbol` and `date` are kept; an unreadable date is kept as `None` (it triggers its symbol).
- `execution/paper_corporate_actions.py`: for the LAB ledger only, after a held symbol's splits are done, a symbol skips its
  `/dividends` call (marker still written, `report.dividend_calendar_skipped`) unless: no full-check record, anchor moved
  earlier, record older than `max(window start, today-7)` or dated after today, a listed unbooked ex-date in (anchor, today],
  an unreadable-date row, its weekly phase day, or the cycle memo already holds a covering payload (a free full check).
  Each successful full check writes the marker and the `(symbol, "dividend")` record. A calendar row `/dividends` does not
  list books nothing and is a once-per-process WARNING plus `report.dividend_calendar_disagreements`.
- `data/paper_account_store.py`: generalised full-check helpers (`corporate_action_full_checks`,
  `mark_corporate_action_full_check`), split wrappers unchanged. No schema change.
- `pipeline/production_steps.py`: the lab run alone gets `dividend_calendar` / `memo_holds_dividends`.
- `settings.py`, `shared/env_io.py`: `PAPER_CA_DIVIDEND_CALENDAR_ENABLED` (default on). Defaults changed:
  `PAPER_CA_DIVIDEND_CALENDAR_ENABLED` (new, default on; lab-ledger dividend fetches only).

## Deviations from the plan (operator decisions 2026-12-04)
- Window 8 days (plan 10); staleness bound 7 days; the gate's rule 4 uses `max(window_start, today-7)`.
- Row cap 2,500 (plan 4,000), justified in `data/dividend_calendar.py` from the measured ~165 rows/day.
- Scope lab only (the plan already did so; sleeves question closed). Row shape from the measurement, not an assumption.
- Rule order: the memo-coverage rule is checked after the trigger and phase rules, so a triggered symbol still reports its
  disagreement. Outcome is the same set of full checks.
- The unreadable-date case is kept in the calendar view as a trigger (`None`), as the plan's rule 6 says.

## Not measured
The call and time savings are an ESTIMATE (565 to ~170-250 `/dividends` calls/day). The first session after deploy seeds
the records; measure on the second with `cycle-profile` and `fmp-usage-measure`.

## Verification
See the PR/hand-back: targeted tests, failing-first on origin/main sources, `scripts/local_ci.py --profile quick`.
