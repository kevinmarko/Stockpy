# Rule Tests: honest sample size and ETA per study arm (backlog F1) — implementation plan

Branch `rule-tests-power-eta`. Approved by the operator's coordinating session as the brief (no plan mode).

## Goal
For S1, S2 and S3 (all registered 2026-11-23/24, none adopted), show on the Rule Tests screen, per study and arm:
the current n that counts toward the study, the pre-registered planned n (read from the registration, never
re-typed), progress n / planned n, and a projected date to reach planned n at the observed trailing-window
entry rate. "Unavailable" with a reason when fewer than 5 entries fall in the window or the rate is 0. No
effect estimate, p-value or arm comparison before the planned n (docs/experiments/README.md, Rules).

## Off-limits
Real money; any change to a study's design, arms, adoption logic or planned n. No new endpoint.

## Design
1. `shared/study_sample_eta.py::project_eta` — stdlib-only pure math. Inputs: unit dates, n, planned n, today,
   start, window (28 d), min entries (5), lag days, hard stop. Output: n, planned_n, progress, reached, window
   bounds, window_entries, rate_per_week, eta_date or eta_unavailable_reason, after_hard_stop.
2. `pilots/rule_studies.py` (GET /strategy/rule-studies): new card field `sample_eta`.
   - S2 (exit): unit = entries (`planned_entries`); study row + one row per arm (its legs).
   - S3 (entry): unit = observed sessions (`planned_days`) on the study row; arm rows carry legs entered and
     no planned n of their own (every arm reads at the study's sessions).
3. `execution/entry_decision_read.py::build_report` (GET /strategy/entry-decisions): S1's `study` block gets
   `sample_eta` with groups skipped / taken: thinned resolved rows toward `min_rows`, plus the `min_dates`
   floor's progress; the rate window ends ⌈h·7/5⌉+1 days before today because rows resolve after the horizon.
4. Webapp: types (`RuleStudySampleEta`, `SampleEtaRow`, `EntryDecisionSampleEta`), honest mocks (S2 projects,
   S3 study too few sessions, S1 skipped too few rows, S3 arm H n unavailable), `SampleEtaTable` component on
   the S2/S3 Overview and the S1 pane; client pace line kept only as fallback; help glossary entry.
   No client.ts change: same endpoints (parity via shared types).

## Tests
- `tests/test_study_sample_eta.py`: zero / few / exactly-5 / many entries, stalled, reached, unknown n,
  unreadable dates, shortened window, lag window, hard-stop flag, no outcome keys.
- `tests/test_pilots_rule_studies.py`: card shape (S2 and S3), planned n equals the registration, few
  entries unavailable, stalled, legs unreadable → null counts, no effect estimate before planned n.
- `tests/test_pilots_entry_decisions.py`: S1 block shape and no comparison keys before the gate.
- `webapp/src/screens/RuleTests.test.tsx`: renders S2 dates, S3 and S1 unavailable states, no effect text,
  fallback pace on an older backend.

## Documentation
`docs/architecture/observability-and-apis.md` (payload contract), `docs/architecture/testing.md` (new test
file), `docs/experiments/README.md` (Rules: the table is progress only), `webapp/src/help/helpContent.ts`.
CLAUDE.md unchanged (no rule or command changed).

## Defaults changed
None. No setting added; no paper or real-money behavior changes (read-only display).
