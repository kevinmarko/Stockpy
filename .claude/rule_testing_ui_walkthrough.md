# Rule-testing UI: walkthrough

Plan: `.claude/rule_testing_ui_implementation_plan.md`. Tracker: `.claude/rule_testing_ui_task.md`.

## PR-1: backend (`rule-testing-ui-backend`)

### What changed
- **The report code moved, with no behavior change.**
  - The report code now lives in `execution/rule_study_read.py` and `execution/entry_decision_read.py`; the scripts kept `bootstrap()`, `main()` and `format_report` and re-export every moved name.
  - The rule-study `build_report` gained three keyword parameters, all additive:
    - `compute_results` (False skips the results and verdict block);
    - `weeks_elapsed_fn` and `lower_bound_fn`, so the tests that monkeypatch `rpt.*` still take effect.
- **`GET /strategy/rule-studies`** (`pilots/rule_studies.py`, read tier).
  - Each study gets a card: `kind`, the read-only `preregistered` block, the live control value and pause state, `progress` (`compute_results=False`), `read_state`, and `frozen_read`.
  - A GET never computes a result and never writes the frozen file.
- **`GET /strategy/entry-decisions`** (`pilots/entry_decisions.py`, read tier).
  - It returns `build_report(study="s1", all_reasons=True)` over stored bars only, plus `fill_freshness`, `registered_studies`, `study_scope` and `empty_reason`.

### Review fixes (honesty auditor + Fable pre-PR review)
- A failed entry-log query is an `error`, never an empty log of zeros: `EntryDecisionStore.read_frame(strict=True)`.
- The S1 gate is always evaluated on the full log. With `since` set, S1's own groups are always withheld, because the gate is not monotone in `since` (Fable reproduced a `since` that opened it).
- Agreement counts are null, not 0, when the real closes are unreadable. This is done in the API layer, so CLI output is unchanged.
- A frozen file counts only if it carries this study's `study_id` and a non-empty per-arm `results`.
- The JSON sanitizer turns NaT, NA and unknown objects into null; sets come out sorted.
- `_load_real_closes` logs its failure.
- `fill_freshness` counts are null on a table without the fill columns.

### How the move was verified
- **CLIs:** `rule_study_report.py` (text and `--json`) and `entry_decision_report.py --study s1` (with and without `--all-reasons --json`) print byte-identical output before and after the move, on the real data.
- **Old vs new code:** the old HEAD `build_report` and `format_report` match the new modules on 96 synthetic rule-study cases and 16 entry-decision cases.
- **Existing tests:** `test_rule_study_report.py`, `test_entry_decision_outcomes.py`, `test_rule_study_isolation_fixes.py` and `test_daily_rule_evidence_schedule.py` pass unchanged.

### Gate
`make local-ci` on HEAD `a5081ed8c` (rebased onto #1342; the generated settings census was the only conflict and was regenerated):

| step | result |
|---|---|
| lint | PASS |
| webapp-typecheck | PASS |
| webapp-test | PASS (2261) |
| webapp-build | PASS |
| bandit | PASS |
| ml-audit / ml-lookahead | SKIPPED (no watched path changed) |
| pip-audit | PASS |
| offline | PASS (17879 passed, 16 skipped) |
| coverage | PASS |
| slow | PASS (54) |

## PR-2: webapp (`rule-testing-ui-webapp`)
To be filled in when PR-2 lands.
