# Gate admission-size report: walkthrough

Follow-up from PR #1730 ("count how often ≥2 models are admitted"). Plan: extend the existing
`ForecastTracker.gate_side_by_side` activity block and the `--gate` text instead of adding a script, so
the number sits next to the gate's other review figures. Read-only; no forecast, setting or ledger row
changes. Tracker: `.claude/forecast_gate_admission_size_task.md`.

## Why the number matters
`compute_naive_gate` shrinks the admitted models' inverse-error weights toward equal
(`FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK`, 0.5). With k = 1 the only weight is 1 whatever the shrink,
and with k = 0 the gate publishes naive. So the shrink changes a published forecast only on days with
k ≥ 2. `gate_admitted` stores exactly the models that carried weight, so its length is k.

## What changed
- `forecasting/forecast_tracker.py::gate_side_by_side`: the activity block gains
  `admitted_size_counts` ({k: days}; fallback days are k = 0), `multi_model_days`, `multi_model_symbols`,
  `multi_model_sets` ({"a+b": days}, names sorted inside a set) and `unrecorded_days` (rows that record
  no decision: not a fallback and `gate_admitted` NULL; reported, never counted as any k). Found in
  self-review: a `gate_fallback = 0` row with a NULL list was first read as k = 0; it is unrecorded now.
- `scripts/forecast_skill_report.py --gate`: one more line per horizon, e.g.
  `models admitted per day: naive (0) 4 (22.2%), 1 model 11 (61.1%), 2 models 2 (11.1%), ...` and
  `equal-weight shrink can act (>=2 admitted) on 3 of 18 days (16.7%), 1 symbols; most common sets: ...`.
- A stale comment on `MODEL_MONTE_CARLO_MEDIAN` now says closed form.

## Checks
- `tests/test_forecast_rebuild_f3.py`: two new tests (a mixed ledger with fallbacks, singles, pairs, a
  triple, unordered names and NULL rows; a ledger with no recorded decisions).
- Tracker, skill-report, pilots-forecasts and ACI test files: 390 passed.

## Not done
The count itself: this container has no forecast ledger. On the Mac:
`python scripts/forecast_skill_report.py --gate`.
