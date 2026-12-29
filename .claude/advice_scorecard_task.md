# Advice scorecard: tasks

- [x] Label: `shared/advice_label.py`, `Recommendation.headline`, alerts, run summary, HTML report
- [x] Log: `data/advice_call_store.py`, `AdviceLogStep`, `ADVICE_LOG_ENABLED`, test isolation
- [x] Outcomes: `scripts/fill_advice_outcomes.py`, called by the daily job
- [x] Statistics: `shared/advice_scorecard.py`
- [x] Display: `GET /calibration/advice-scorecard`, Calibration panel, track-record line, MCP text, mock and types
- [x] Docs: CLAUDE.md / AGENTS.md, architecture, RUNBOOK §3.42, HOW_TO_GUIDE, FEATURE_TIER_HISTORY, in-app help
- [x] Full test run with the repo's requirements installed (results in the walkthrough)
- [x] Web typecheck, vitest and build
- [ ] Browser check: no browser on the build machine
