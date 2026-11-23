# Paper pipeline loosening (WS2) — task tracker

- [x] Branch `paper-pipeline-loosen-gates` from `origin/main`
- [x] `strategy_engine.py`: `Action_Signal_Pre_Macro`
- [x] `pipeline/production_steps.py` (`StrategyEvalStep`): carry the column
- [x] `evaluation_engine.py`: heat halt rewrites the pre-macro column too
- [x] `settings.py` / `settings_keysets.py` / `shared/env_io.py`: `PAPER_PIPELINE_SKIP_REGIME_GATES`
- [x] `main_orchestrator.py`: pre-macro BUYs, `risk_skip`, probe sized by the regime multiplier (#1325 size-down governs; unscaled probe reverted), entry tags, missing-data / no-DTO fail-closed
- [x] Entry rules: 0 = off/unlimited confirmed (no default change)
- [x] Tests: new `tests/test_paper_pipeline_regime_skip.py`; strategy engine, evaluation engine, AST pin; conftest baseline
- [x] Regenerate `docs/settings_field_census.*`, `docs/settings_liveness.json`
- [x] Docs: execution.md, testing.md, RUNBOOK §3.19, HOW_TO_GUIDE, CLAUDE.md + AGENTS.md
- [x] Targeted tests green
- [x] Commit, push, open PR (not merged)
