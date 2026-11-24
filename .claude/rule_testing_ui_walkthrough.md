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

### What changed
- **A "Rule testing" section on the Strategy Report Card** (`/strategies/report-card`). It holds two read-only panels, each with its own `useApi`, so one failing leaves the other.
  - **`RuleStudiesPanel`** shows one card per study: its read state, pause banner, progress meters (entries, divergent pairs per arm, weeks to the hard stop, A-shadow agreement, legs-lost share) and the pre-registered parameters (read-only, collapsed).
    - A verdict table appears only when `read_state === "frozen"`.
    - A study whose `kind` isn't `"exit"` (S3 `entry` is coming) gets a generic card: header, pause, entries, weeks and read state, with no ATR labels and no results.
    - A study whose own read failed gets an "unavailable" card.
  - **`EntryDecisionPanel`** shows outcome-fill freshness, decision counts by reason and the S1 gate against its floors, taken from the payload.
    - S1's own difference stays hidden until the gate is met.
    - The exploratory groups are labelled descriptive.
- **`TradeQualityControlsPanel`** gains:
  - the anchor `id="trade-quality-controls"`, which the pause banner links to;
  - a note under the control an active study reads (running, or paused with live vs arm value);
  - a static S1 note on the run-up row;
  - "Study status unavailable" on the ATR row when the study status can't be read.
- **Types, client, mock and help:** types, client and mock for both endpoints, with mock data for every read state and for the error and degraded shapes. `TAB_HELP` and 7 glossary terms. Docs: `webapp-and-gui.md`, `HOW_TO_GUIDE.md` §24, and the S1/S2 experiment docs.

### Review fixes
- **api-parity-reviewer:** no type or method drift. It found that some mock data didn't match the backend, now fixed:
  - the real pause-reason and read-state strings;
  - mock data plus tests for `read_pending`, `frozen_unreadable`, and the case where only the real closes are unreadable (agreement counts null, legs real);
  - `exploratory` is always present;
  - the comparison `reason` field the backend never sends is dropped.
- **Fable pre-PR review:** no high or medium findings. The four low ones are fixed:
  - the meters' "unavailable" reason no longer shows the frozen-read detail;
  - "keep the control value" appears only when every arm was actually measured;
  - a study whose own card failed now gets the unavailable line on the ATR row;
  - the `data_unavailable` wording says which numbers blank.

### Verification
- **Typecheck:** clean. The targeted vitest run passes (81 tests across the touched files).
- **Mock browser check** (`npm run dev`, `/strategies/report-card`): checked the collecting, paused (both kinds), frozen (ADOPT and KEEP, null bound), entry-kind and data_unavailable cards, and the gate-met entry log. The default page has no console errors.
- **Live check:** the worktree's `uvicorn api.pilots_api:app --port 8612` with `VITE_USE_MOCK=false VITE_API_BASE_URL=http://localhost:8612`.
  - Both endpoints return 200.
  - S2 shows collecting with 0 of 100 entries and agreement "unavailable: 0 comparable closes < 10 needed".
  - The entry log is empty and gives its reason.
  - `/paper-broker#trade-quality-controls` scrolls to the panel, and the ATR row shows the running note.
  - No console errors on these endpoints.
  - A malformed `since` returns 422.

### Gate
`make local-ci` on HEAD `21969287a`:

| step | result |
|---|---|
| lint | PASS |
| webapp-typecheck | PASS |
| webapp-test | PASS (2303) |
| webapp-build | PASS |
| bandit | PASS |
| ml-audit / ml-lookahead | SKIPPED (no watched path changed) |
| pip-audit | PASS |
| offline | PASS (17879 passed, 16 skipped) |
| coverage | PASS |
| slow | PASS (54) |
