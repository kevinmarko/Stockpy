# Rule-testing UI (A/B/C studies in the Pilots PWA): implementation plan

Status: **draft, awaiting operator approval** (2026-11-24). Task tracker:
`.claude/rule_testing_ui_task.md`. Walkthrough: `.claude/rule_testing_ui_walkthrough.md`.

## Goal

Give the operator a webapp view of the rule-testing system that today exists
only as SQLite tables, CLI reports and a launchd timer:

1. **Rule studies (S2 and later):** status, live pause state, progress toward
   the pre-registered n and read point, A-shadow agreement, and the frozen
   verdict once there is one.
2. **Entry-decision log (S1 and exploratory):** skip counts by reason, skipped
   vs taken forward excess returns with two-way clustered SEs, the S1 gate.
3. **Parameters:** study parameters are **read-only** (pre-registration). Live
   rule tunables stay editable only where they already are
   (`TradeQualityControlsPanel`, Paper Broker screen); the new view links there
   and shows clearly when a live change has paused a study.

## Freeze check: no new screen

Recommendation: **one "Rule testing" section on the existing Strategy Report
Card screen** (`/strategies/report-card`, `webapp/src/screens/StrategyReportCard.tsx`),
below `PaperOutcomesPanel` and `ForwardTestPanel`. It holds two new panels.
That is an enhancement to an existing screen (allowed under the freeze, operator
2026-11-20), so no new route, nav entry or screen is needed.

Rejected: putting it on Paper Broker next to `TradeQualityControlsPanel`. That
screen is about the paper account and its controls; the report card is where
realized outcomes are measured, and the paper-outcomes panel is already there.
A link plus a note on the controls panel covers the "where do I change it" need.

## What is read-only and what is editable

| Item | Where | UI |
|---|---|---|
| S2 arms (A=2.5, B=2.0, C=3.5), control arm, `planned_entries`, `min_divergent`, `hard_stop_weeks`, `min_shadow_agreement`, `start_date`, bootstrap seed/draws, alpha | `execution/rule_studies.py` + `docs/experiments/s2_atr_stop.md` | Read-only, labelled "Pre-registered: changes are a docs + code change". Doc path shown. |
| S1 floor (40 dates, 100 rows, 10% no_bars, horizon 10) | `execution/entry_decision_stats.py::REGISTERED_STUDIES` + `docs/experiments/s1_runup_cap.md` | Read-only, same label. |
| Frozen read (`OUTPUT_DIR/rule_studies/<study>_read.json`) | Written only by `scripts/rule_study_report.py` | Read-only. **The API never writes it** (a GET has no side effects). |
| `PAPER_PIPELINE_ATR_STOP_MULTIPLE` (S2 control) | `TradeQualityControlsPanel` (unchanged edit path) | Editable there only. New: a note on that row: "S2 is running with arm A = 2.5. Changing this pauses S2 (no new legs)." |
| `PAPER_PIPELINE_MAX_RUNUP_20D` (S1 rule) | `TradeQualityControlsPanel` | Editable there only. New: a note on that row: "S1 is measuring this rule." (See open question 2 on a mismatch warning.) |

No study registration or edit form is built. Changing a study stays a docs +
code change, as pre-registration requires.

**Pause banner.** When `pause_reason(study)` is set, the study card shows a
warning `Notice`: the live value, arm A's value, "No new legs open; existing
legs run to exit", and a link to `/paper-broker#trade-quality-controls`
(the panel gets that `id`). `control_setting_unavailable` gets its own wording,
"live setting unreadable, paused (fails closed)".

## Backend

### Why a refactor is needed first

`build_report` in `scripts/rule_study_report.py` and
`scripts/entry_decision_report.py` call `scripts._bootstrap.bootstrap()` at
module import (venv re-exec + `.env` load). The API process cannot import them.
So the pure report code moves into importable modules with **no behavior
change**, and the scripts become thin CLIs that re-export the moved names, so
existing tests and the launchd timer keep working:

- `execution/rule_study_read.py`: `build_report`, `entry_table`, `arm_pairs`,
  `divergent_count`, `sign_flip_lower_bound`, `shadow_agreement`,
  `read_pending_reason`, `frozen_read_path`, `freeze_or_load_read`, verdict
  constants. Imports numpy, pandas, `execution.rule_shadow`,
  `execution.rule_studies`. No bootstrap.
- `execution/entry_decision_read.py`: `build_report`, `_study_status`,
  `_groups`, `_kelly_strata`, `_load_sessions`, `LABEL`, `STUDIES`.

New keyword on the rule-study `build_report`: `compute_results: bool = True`.
The API passes `False`, so a live request can never compute a difference,
mean or verdict. Results reach the UI **only** from the frozen file.

**Sequencing:** branch `fix-rule-study-review-findings` (not yet a PR) changes
`scripts/rule_study_report.py`: the degenerate-spread bound, `read_pending`,
`data_unavailable` and the strict leg read. PR-1 starts after that branch lands
on `main` and is rebased onto it, so the move carries those fixes and doesn't
conflict with them.

### Endpoints (fail-open read tier, `require_read_token`, `pilots-endpoint` skill)

**`GET /strategy/rule-studies`**, served by `pilots/rule_studies.py::compute_rule_studies()`.
Every project import is lazy and inside a function. The per-module allowlist in
`tests/test_pilots_strategy_matrix.py` gets an entry with a reason, like
`var_es`/`readiness`. The helper never raises (CONSTRAINT #6), and a 30 s
in-process TTL cache sits on it.

```jsonc
{
  "generated_at": "…Z",
  "today_et": "2026-11-24",
  "error": null,                       // top-level read failure → studies: []
  "studies": [{
    "study_id": "s2_atr_stop", "title": "…", "doc_path": "docs/experiments/s2_atr_stop.md",
    "status": "active",                // registry status
    "preregistered": {                 // read-only block, straight from RuleStudy
      "start_date": "2026-11-24", "arms": {"A": 2.5, "B": 2.0, "C": 3.5},
      "control_arm": "A", "control_setting": "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
      "planned_entries": 100, "min_divergent": 25, "hard_stop_weeks": 26,
      "min_shadow_agreement": 0.9, "min_comparable_closes": 10,
      "one_sided_alpha": 0.025, "bootstrap_draws": 10000
    },
    "live_control_value": 2.5,         // null when unreadable (never 0)
    "paused": false, "pause_reason": null,
    "read_state": "collecting",        // collecting | read_point_reached_unfrozen | read_pending
                                       // | frozen | frozen_unreadable | data_unavailable
    "read_state_detail": null,         // human reason for the non-collecting states
    "progress": {                      // build_report(..., compute_results=False)
      "entries": 7, "legs_per_arm": {"A": {"open": 5, "closed": 2, "row_lost": 0, "total": 7}, …},
      "divergent_pairs_in_cohort": {"B": 1, "C": 0},
      "weeks_elapsed": 0.0, "row_lost_share": {"A": 0.0, …},
      "shadow_agreement": {"rate": null, "comparable": 2, "reason": "fewer than 10 comparable closes", …},
      "read_point": false, "read_point_reason": null
    },
    "frozen_read": null                // the frozen JSON verbatim when read_state == "frozen"
  }]
}
```

`read_state` rules. Each is pinned by a test:
- frozen file exists and parses: `frozen`, with `frozen_read` set.
- frozen file exists but won't parse: `frozen_unreadable`, no results, the error shown.
- the legs store or the real closes are unreadable: `data_unavailable`, with
  the progress numbers null, never 0.
- read point reached, no frozen file: `read_point_reached_unfrozen`, or
  `read_pending` when `read_pending_reason` gives a reason. The detail says the
  daily report (launchd `com.investyo.daily-rule-evidence`, or
  `python scripts/rule_study_report.py`) freezes it. **No results are shown.**
- otherwise `collecting`.

**`GET /strategy/entry-decisions?since=YYYY-MM-DD`**, served by
`pilots/entry_decisions.py::compute_entry_decisions()`. It returns
`entry_decision_read.build_report(df, study="s1", all_reasons=True, sessions=stored-bars-only)`,
plus:
- `fill_freshness`: the latest `filled_at`, the count of rows still `pending`,
  and the share of `no_bars`, so the panel can show "outcomes last filled …" or
  "never filled: the daily timer may not be installed".
- `registered_studies`: the read-only S1 floor block.

That is the same no-peeking contract as the CLI. The S1 comparison (its skip
reason vs taken, and `rule_runup`) carries only `withheld` until `gate_met`.
Every other reason comes under the existing `exploratory_header`. Stored bars
only, no network. 60 s TTL cache. The two-way-SE computation is cheap at
today's row counts, and FastAPI runs a sync `def` endpoint in its threadpool,
so it doesn't block the event loop.

Both helpers keep `None`/`NaN` as `null` through a JSON sanitizer, the pattern
`pilots/reports.py` uses. Nothing is coerced to 0.

## Webapp (`new-pwa-screen` skill rules applied to panels; no route change)

- `webapp/src/api/types.ts`: `RuleStudiesResponse`, `RuleStudy`,
  `RuleStudyReadState`, `EntryDecisionsResponse`, and the group, comparison and
  strata types.
- `webapp/src/api/client.ts` + `mock.ts`: `getRuleStudies()` and
  `getEntryDecisions(since?)`, explicit `http<T>`, parity. The mock fixtures are
  honest and cover every state: `collecting` (agreement unavailable), `paused`
  (live 3.0 ≠ 2.5), `read_point_reached_unfrozen`, `frozen` with ADOPT/KEEP, and
  `data_unavailable`. For entry decisions: S1 withheld, gate failures listed,
  `fill_freshness` never-filled, and one exploratory group with
  `mean_diff: null` + reason.
- `webapp/src/components/RuleStudiesPanel.tsx`: one card per study. It shows a
  status chip, the pause banner, and progress bars: entries vs `planned_entries`,
  and divergent pairs per treatment arm vs `min_divergent`. Weeks elapsed shows
  against the hard stop, beside agreement vs threshold (or "unavailable:
  reason"). Next come row_lost shares and a collapsed "Pre-registered
  parameters (read-only)" table. When `frozen`, it adds the per-arm verdict
  table: mean d, lower bound at its level, p5 arm vs control, divergent/pairs,
  verdict and reason, and the recommended arm with "the operator decides".
- `webapp/src/components/EntryDecisionPanel.tsx` shows:
  - the fill freshness line and reason counts (a table);
  - the S1 gate card: floor vs observed for skipped/taken, gate failures, and
    the pooled result with SEs only when `gate_met`;
  - a collapsed "Exploratory" section with per-reason skipped vs taken at
    5/10/20 sessions: mean diff ± SE, raw n and thinned n.
- `StrategyReportCard.tsx`: adds a "Rule testing" section with the two panels.
  Each panel uses its own `useApi`, so one failing endpoint doesn't blank the
  other or the report card.
- `TradeQualityControlsPanel.tsx`: adds `id="trade-quality-controls"` and the
  study notes on the ATR-stop and run-up rows, fed by `getRuleStudies()`. If
  that call fails, the note says "study status unavailable", and editing is
  unchanged.
- Help: `webapp/src/help/helpContent.ts`. A `TAB_HELP` paragraph for the
  section, plus `GLOSSARY` entries for read point, shadow leg, A-shadow
  agreement, divergent pair, sign-flip bound and two-way clustered SE. Values
  come from the payload's `preregistered` block, not from literals, and
  `/thresholds` isn't needed because these aren't deployability thresholds. Any
  text that quotes a number takes it from the payload.
- Tests: `RuleStudiesPanel.test.tsx`, `EntryDecisionPanel.test.tsx` (every
  state, and that `null` renders "unavailable", never "0"), and an extended
  `TradeQualityControlsPanel.test.tsx` and `StrategyReportCard.test.tsx`.

## Tests (backend)

- `tests/test_rule_study_read_module.py`: the scripts re-export the moved
  names; `build_report(compute_results=False)` never returns `results` past the
  read point.
- `tests/test_pilots_rule_studies.py`: every `read_state` above, the pause
  reason reaching the payload, null-not-zero, never raises on a DB error, and
  the **GET never creates the frozen file** (tmp `OUTPUT_DIR`).
- `tests/test_pilots_entry_decisions.py`: S1 withheld until the gate, the
  exploratory groups, `fill_freshness`, and an empty log.
- The endpoint tests go in the existing `tests/test_pilots_api*.py` pattern
  (auth tier, shape). `tests/test_pilots_strategy_matrix.py` gets its allowlist
  entries.
- Existing: `tests/test_rule_study_report.py`, `tests/test_entry_decision_report.py`,
  `tests/test_daily_rule_evidence_schedule.py` must stay green unchanged. That
  is the proof the refactor didn't change behavior.

## Documentation step (part of the deliverable)

- `docs/architecture/observability-and-apis.md`: the two endpoints, their tier,
  the read-state contract, and "GET never freezes".
- `docs/architecture/webapp-and-gui.md`: the Rule testing section on the Report
  Card and the controls-panel notes.
- `docs/architecture/execution.md`: the new `execution/rule_study_read.py` and
  `entry_decision_read.py`, with the scripts as thin CLIs.
- `docs/architecture/testing.md`: the new test files.
- `docs/HOW_TO_GUIDE.md`: a "Rule testing" section (what each state means, why
  the parameters are read-only, how to resume a paused study). Anchors used by
  `shared/help_content.py` must resolve (`TestAnchorValidity`).
- `docs/experiments/s2_atr_stop.md` + `s1_runup_cap.md`: one line each, "Shown
  in the webapp: Strategy Report Card → Rule testing".
- `CLAUDE.md`/`AGENTS.md`: no change expected. No rule or command changes.

## Team and file ownership

Lead (me): writes the JSON contract above before anyone starts, reviews each
diff, owns `make local-ci`, the browser checks, the PRs and the merges.

| Builder | Model | Exclusive files |
|---|---|---|
| **B1, backend** | Opus (inherit). The move must be behavior-identical, and the no-peek/read-state logic is the integrity-critical part. | `execution/rule_study_read.py`, `execution/entry_decision_read.py`, `scripts/rule_study_report.py`, `scripts/entry_decision_report.py`, `pilots/rule_studies.py`, `pilots/entry_decisions.py`, `api/pilots_api.py` (two routes), `tests/test_rule_study_read_module.py`, `tests/test_pilots_rule_studies.py`, `tests/test_pilots_entry_decisions.py`, the allowlist lines in `tests/test_pilots_strategy_matrix.py` |
| **B2, webapp panels** | Sonnet | `webapp/src/api/{types,client,mock}.ts`, `components/RuleStudiesPanel{,.test}.tsx`, `components/EntryDecisionPanel{,.test}.tsx`, `screens/StrategyReportCard{,.test}.tsx` |
| **B3, controls + help + docs** | Sonnet | `components/TradeQualityControlsPanel{,.test}.tsx`, `help/helpContent.ts`, every docs file in the documentation step |

Fable (`model: "fable"`), read-only advisor, at three points:
- the re-plan checkpoint, after B1's contract is real and before B2 is
  finalized;
- whenever a builder is stuck;
- the pre-PR review of each PR, given the diff, not my conclusions.

Other agents:
- `api-parity-reviewer` runs on PR-2's API layer.
- `honesty-auditor` runs on PR-1's helpers.

Builders run targeted tests only. Each one uses `isolation: "worktree"` on its
own branch, and I merge their branches into the PR branch. No `git stash`, and
only named files are staged.

## PR breakdown

- **PR-1 `rule-testing-ui-backend`**: the refactor, both endpoints and the
  backend tests, plus `observability-and-apis.md`, `execution.md` and
  `testing.md`. Gate: one `make local-ci`, table in the PR. B1 builds it.
- **PR-2 `rule-testing-ui-webapp`**: types/client/mock, the panels, the Report
  Card wiring, the controls-panel notes, help, `webapp-and-gui.md`,
  `HOW_TO_GUIDE.md` and the experiment-doc lines. B2 and B3 build it in
  parallel. B2 starts on the contract as soon as PR-1's contract is fixed and
  doesn't wait for the merge. Gate:
  - `npm run --prefix webapp typecheck` clean;
  - a browser check of `npm run dev` on mock: console errors, plus screenshots
    of each state via the mock fixtures;
  - a browser check against the live backend (`VITE_USE_MOCK=false`). PR-1 code
    runs from the worktree as `uvicorn api.pilots_api:app --port 8612` against
    the real read-only data, with `VITE_API_BASE_URL=http://localhost:8612`;
  - one `make local-ci`, run after PR-1's.
- Plan artifacts (this file, `_task.md`, `_walkthrough.md`) are committed on
  PR-1's branch and updated on PR-2's.
- Defaults changed: none. Both endpoints are read-only and no setting is added.
  Paper behavior is unchanged.

## Open questions for the operator

1. **Placement:** is a "Rule testing" section on Strategy Report Card OK? It is
   recommended and needs no new screen. Or would you rather have it on Paper
   Broker, or a new screen? A new screen needs your explicit OK under the freeze.
2. **S1 drift warning:** `REGISTERED_STUDIES["s1"]` doesn't record the run-up
   threshold under test. It is only in the doc: 0.10. To warn when the live
   `PAPER_PIPELINE_MAX_RUNUP_20D` drifts from it, I'd add
   `control_setting`/`registered_value: 0.10` to the registry, copying the doc
   and changing nothing about the test. Without your OK, the UI shows the live
   value and a "S1 is measuring this rule" note only.
3. **Two PRs or one:** two is recommended, so the backend is reviewed and merged
   first. One PR saves a `make local-ci` run.
