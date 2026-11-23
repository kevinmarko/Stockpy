# Paper outcomes panel: implementation plan (WS4)

Goal: show paper outcomes per strategy and per signal module on the existing Strategy Report Card (an enhancement of an existing screen, allowed under the feature freeze).

- Backend: `GET /strategy/paper-outcomes?since=` in `api/pilots_api.py`, fail-open read tier. It lazily imports `pilots.paper_outcomes.compute_paper_outcomes` (owned by WS3) and degrades to HTTP 200 with empty lists and `error` on any failure.
- Webapp: types, `client.getPaperOutcomes`, `mock.getPaperOutcomes` (honest fixtures: below-min-n rows, control sleeve, null backtest, error path via `since="error"`).
- UI: `PaperOutcomesPanel.tsx` (per-strategy table, module leaderboard with the control pinned, main_pipeline attribution). `ForwardTestPanel` gains Expectancy and Sharpe paper/backtest columns from the same single fetch.
- Help: `expectancy`, `excess vs control`, `minimum sample (min-n)` glossary entries; thresholds come from the payload's `min_n`, never literals.
- Docs: `docs/architecture/observability-and-apis.md`, `docs/architecture/webapp-and-gui.md`, `docs/HOW_TO_GUIDE.md`.
- Tests: `tests/test_pilots_api_paper_outcomes.py`; extended `StrategyReportCard.test.tsx`.
