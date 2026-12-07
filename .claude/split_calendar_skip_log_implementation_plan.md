# Implementation plan: log the lab split calendar gate's savings

## Problem
`pipeline/production_steps.py::PaperCorporateActionsStep._log` logs the dividend calendar gate's counts
(`N dividend call(s) skipped by the calendar, M calendar row(s) /dividends did not list`) but has no
counterpart for the split gate. On 2026-12-07 the split gate's saving (about 565 -> 219 per-symbol `/splits`
calls a day) could only be worked out from the FMP byte ledger.

## Scope
Telemetry only. `execution/paper_corporate_actions.py` already fills `report.split_calendar_skipped` (the
per-symbol `/splits` calls the calendar saved) and `report.calendar_disagreements` (calendar rows `/splits` did
not list); nothing there changes.

## Change
In `PaperCorporateActionsStep._log`, immediately before the dividend block, add:

```
Paper corporate actions, <ledger> (<session date>): N split call(s) skipped by the calendar,
M calendar row(s) /splits did not list.
```

- Emitted at INFO via `telemetry.info`, only when `N or M` is non-zero, exactly like the dividend line.
- Only the lab ledger runs the gate (`_calendar_kwargs` is passed to `_run_lab` alone), so main and sleeves
  have empty lists and log nothing. No ledger-name check is added: the lists are the single source of truth.
- Fail-safe: `getattr(report, "split_calendar_skipped", None) or []` (same pattern as the dividend line) and the
  whole block sits in `try/except Exception` (CONSTRAINT #6), so an odd report value or a failing sink never
  raises out of the step. CONSTRAINT #4: an absent attribute logs nothing, never a fabricated `0`.

## Out of scope
The dividend block is not refactored or wrapped (unchanged behavior). No setting, default, marker, gate rule,
ledger or schema change; no `DANGEROUS_KEYS`/real-money path. "Defaults changed: none."

## Tests (`tests/test_paper_corporate_actions.py::TestCalendarGateTelemetryLines`)
Written first and failing against the old source (4 line-presence tests fail, the 6 guard tests pass both ways):
exact line and counts next to the dividend line; split-only; disagreement-only; nothing when idle; a report
without the attributes; an unreadable value never raises; a raising sink never raises; the real step logs the
line for the lab ledger only.

## Documentation update (explicit step)
- `docs/known_issues/paper_corporate_actions_2026_11.md`: dated 2026-12-07 note (owns this gate's detail).
- `CLAUDE.md`/`AGENTS.md`: no rule, command or top-level fact changes, so untouched.
- `docs/architecture/execution.md`: unchanged; it describes the gates, not their log lines.

## Gate
Runtime code: targeted `tests/test_paper_corporate_actions.py` plus
`scripts/local_ci.py --profile quick` in a cloud container; result pasted into the PR.
