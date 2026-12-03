# Testing health strip — implementation plan (PR 1 of the "Testing Hub via existing screens" plan)

Approved 2026-11-30 (operator decisions Q1–Q5, all "recommended"). This file covers PR 1 only;
PR 2 (`scoreboard-every-experiment`) and PR 3 (`experiments-detail-links-ruletests-eta`) follow.

## Goal

One read of "is the testing machinery itself running?" in the PWA: the nightly local CI, the
paper track record, the paper lab scheduler's last pass, the last cycle's experiment steps and the
newest batch review. Shown as a strip on the Experiments tab and as a separate "Testing health"
card on Today (Q3: `SystemHealthWidget` unchanged).

## Backend

1. `scripts/lab_scheduler.py::main` writes `OUTPUT_DIR/lab_studies/lab_scheduler_last_pass.json`
   (`{started_at, finished_at, exit_code, events: [Event.as_dict()]}`) atomically (temp +
   `os.replace`) after `run_pass`. Not on `--dry-run`, `--release-short` or a lock-held exit; a pass
   that raises writes `exit_code: 1` plus a `scheduler` error event and re-raises (Q4).
2. `pilots/testing_health.py` (stdlib + `settings`; lazy `pilots.readiness`, `pilots.cycle_steps`;
   no module cache) → `GET /system/testing-health`, fail-open read tier, lazy import, fallback
   shape with `error`, never a 500. Sources and their formats are checked against the real
   files: `scripts/nightly_local_ci.sh` (`last_status`, `settings_artifacts_status`, the end line),
   `scripts/local_ci.py::print_summary`, `docs/known_issues/batch_review_13_fixes_2026_11.md`,
   `scripts/lab_scheduler.py::Event`.
3. No-peek: scheduler event `detail` copied only for `held`, `waiting`, `error`,
   `coverage_frozen`; everything else (read_frozen, guards, lottery_frozen, sleeves_*) is counted
   and its text dropped; the guard log contributes only its last `at` (Q1/Q2).
4. Batch-review open count from the footer `<!-- batch-review: raised=N fixed=N open=N -->`
   (from review 14 on); without it `open: null` + `open_reason` (Q2).

## Frontend

`types.ts` (`TestingHealth`), `client.ts::getTestingHealth`, `mock.ts` (healthy, degraded,
deferred, empty; `localStorage["stockpy.mock.testing_health"]`), `components/TestingHealthStrip.tsx`
(variants full / compact), mounted on Experiments (under the TabGuide, above the view toggle) and
on Today (`widget-testing-health` in the cockpit grid).

## Tests

`tests/test_pilots_testing_health.py`, `tests/test_pilots_api_testing_health.py`,
`tests/test_lab_scheduler.py` (record), `tests/test_nightly_local_ci_schedule.py` (real wrapper
files fed to the reader), allowlist entry in `tests/test_pilots_strategy_matrix.py`; vitest
`TestingHealthStrip.test.tsx`, Experiments + Dashboard tests stub `getTestingHealth`, `mock.test.ts`.

## Documentation step

`docs/architecture/observability-and-apis.md` (route row), `docs/architecture/webapp-and-gui.md`
(strip), `docs/architecture/testing.md`, `docs/RUNBOOK.md` §3.25 (last-pass record) and §5.1b
(nightly in the PWA, deferred never green), `docs/HOW_TO_GUIDE.md` (Experiments: reading the strip),
`webapp/src/help/helpContent.ts` (`TAB_HELP.experiments`), `docs/known_issues/README.md` (the
batch-review footer convention). The batch-review skill text is not on main yet and is left out.

## Gate

Targeted pytest, `npm run --prefix webapp typecheck`, vitest on the touched files,
`scripts/local_ci.py --profile quick`, a mock-mode browser check at 390 px and 1280 px for every
variant.
