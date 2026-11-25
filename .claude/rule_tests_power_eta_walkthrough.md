# Rule Tests power/ETA (backlog F1) — walkthrough

## What changed and why

The three registered rule studies (S1 run-up cap, S2 ATR stop, S3 entry rules) had no shared answer to
"when is the read due?". The S2/S3 pane had a client-side pace line (`estimatePace`), measured from the
study start and at study level only, and S1 had none. This change moves the arithmetic to the backend, adds
it per arm and for S1, and pins that it stays progress-only.

### Backend
- `shared/study_sample_eta.py::project_eta` (stdlib only). For a list of unit dates (one per unit that
  counts toward n), it returns n, the planned n, progress, the trailing-window rate and `eta_date`.
  - Window: the last 28 calendar days, shortened to the time since the study started.
  - No date when the window holds fewer than 5 units ("too few … to project a date"), when it holds none
    ("stalled" if units arrived before, else "the rate is 0"), when n or the planned n is unknown, or when
    the dates are unreadable. `reached` has neither date nor reason. CONSTRAINT #4: never a guessed date.
  - `after_hard_stop` flags a projected date later than the registered hard stop.
- `pilots/rule_studies.py::sample_eta` adds `sample_eta` to each `GET /strategy/rule-studies` card:
  - S2 (exit): unit = entries, planned n = `RuleStudy.planned_entries`; the study row plus one row per arm
    (that arm's legs; every arm gets a leg per entry, so they normally match).
  - S3 (entry): unit = observed sessions, planned n = `RuleStudy.planned_days` on the study row; arm rows
    show legs entered with `planned_n` null, because S3 reads every arm at the study's sessions.
- `execution/entry_decision_read.py::_s1_sample_eta` adds `sample_eta` to S1's `study` block on
  `GET /strategy/entry-decisions`: groups skipped / taken, n = thinned resolved rows toward
  `REGISTERED_STUDIES["s1"]["min_rows"]`, plus the `min_dates` floor. A row counts only once its 10-session
  return resolves, so the window ends ⌈10·7/5⌉+1 = 15 days before today (calendar approximation, disclosed
  in `lag_note`). Without the lag, the most recent two weeks would always look like a slowdown.

No new endpoint; no setting; no default changed; no study design, arm, adoption logic or planned n touched.

### No peeking
The block is built from unit counts and their dates only. It never reads `net_ret`, a close reason, a
difference or a verdict. Tests pin this:
- `test_no_effect_estimate_before_planned_n_even_at_the_read_point` (S2 collecting and at the unfrozen read
  point: no effect key or word in `sample_eta`, and none anywhere on the card);
- `test_s1_sample_eta_carries_no_comparison_before_the_gate` (no diff/SE/p/mean/pooled keys);
- `test_no_outcome_field_can_appear` (the math's own output keys);
- the webapp test "sample ETA never renders an effect estimate before the planned n".

### Webapp
- Types `SampleEtaRow`, `RuleStudySampleEta`, `EntryDecisionSampleEta` (optional on the responses so an
  older backend still type-checks and renders).
- `components/SampleEtaTable.tsx`: Arm | n | Planned n | Progress | (Dates, S1) | Rate / week |
  Planned n reached. A missing date shows "unavailable: <backend reason>"; a projected date is shown as an
  ISO date with the year.
- `screens/RuleTests.tsx`: the table on the S2/S3 Overview tab (S3 arm rows labelled "legs entered") and
  above the S1 panel. The old client pace line now renders only when the backend sends no `sample_eta`.
- Mocks are honest: S2 projects a date; S3's study row has 1 session (unavailable), its arm H has no legs row
  (n "unavailable", not 0); S1's skipped group has 3 rows in the window (unavailable) while taken projects.
- Help: glossary entry "sample size and eta" on the rule-tests tab (28 days and 5 are algorithm constants,
  commented as such).

## Verification
- Python targeted: 613 passed (`test_study_sample_eta`, `test_pilots_rule_studies`,
  `test_pilots_entry_decisions`, `test_pilots_strategy_matrix`, `test_pilots_api_rule_testing`,
  `test_rule_study_report`, `test_rule_study_read_module`, `test_pilots_rule_study_lab`,
  `test_entry_decision_outcomes`, `test_process_global_cache_isolation`); 102 passed on the three changed
  test files after the final wording change.
- Webapp: `npm run --prefix webapp typecheck` clean; `RuleTests.test.tsx`, `RuleStudiesPanel.test.tsx` and
  `src/help` 95 passed.
- Browser (vite dev, mock data, Playwright): S2, S3 and S1 tables render with no console errors and no
  horizontal page scroll at 1280 px and 390 px. The live backend was not available in this cloud session,
  so the live shape is covered by the Python payload tests rather than a live browser run.
- `scripts/local_ci.py --profile quick`: see the PR body.

## Limits (disclosed)
- The rate is a plain count over a trailing window. It does not model a study being paused, the S2/S3
  divergence floors (`min_divergent`, `min_divergent_weeks`) or S1's no-bars attrition rule, so the date is
  when the planned n is reached, not necessarily when the read can be frozen.
- S1's lag uses calendar days (~7/5 per session), not the exact NYSE calendar.
