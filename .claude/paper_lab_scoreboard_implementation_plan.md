# Paper lab scoreboard: implementation plan

Operator-approved 2026-11-30. An enhancement of the Experiments tab, not a new data source.

## Design
- Backend: `pilots/lab_scoreboard.py` (stdlib only, lazy imports) re-composes `pilots.experiments.compute_experiments`,
  `pilots.rule_studies.compute_rule_studies`, `experiments.load_module_targets` (public alias of the hub's own loader),
  `execution.lab_registry` and read-only `settings` switches. One fail-open read endpoint `GET /strategy/lab-scoreboard`.
- Sections: main_pipeline, forward_test, module_sleeve, rule_study, lab. Each degrades alone with a reason.
- No peeking: rule-study and lab rows are counts and status only; verdicts only from a frozen read; module P&L only after M1 freezes.
- Webapp: Leaderboard / Scoreboard toggle on the Experiments tab (`?view=scoreboard`), card rows, mock fixtures (healthy, degraded, empty), help text.

## Documentation step
`docs/architecture/webapp-and-gui.md`, `observability-and-apis.md`, `testing.md`, `docs/HOW_TO_GUIDE.md` (Experiments tab).

## Verification
Targeted pytest, typecheck, vitest, `local_ci --profile quick`, mock-mode Playwright check (healthy, degraded, empty; desktop and 390 px).
