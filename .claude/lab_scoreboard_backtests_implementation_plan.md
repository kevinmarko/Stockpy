# Lab scoreboard: finished backtests and the missing studies

Operator, 2026-12-23: "Add backtest results" (to the offer: a backtest line on each lab row, plus rows for O1, A1, F1, F2).
An enhancement of the existing Experiments, Scoreboard view. No trading, setting or study file changes.

1. `pilots/lab_backtest_results.py` (new, read only): saved reads plus the guard log; rows for F1 and F2 (O1 and A1 come from #1785).
2. `pilots/lab_scoreboard.py`: `backtest` on every row, F1 and F2 in `standalone_study`, two more `sources`.
3. Webapp: types, mock (every state), `LabScoreboard.tsx` result panel, tests.
4. Docs: `HOW_TO_GUIDE.md`, `docs/architecture/{webapp-and-gui,observability-and-apis,testing}.md`, `helpContent.ts`.
5. Checks: targeted tests, `local_ci.py --profile quick`, browser check, two independent reviews.

Rules kept: nothing recomputed; no paper comparison of a running sleeve; no arm value of O1 or A1; unreadable is "unavailable".
