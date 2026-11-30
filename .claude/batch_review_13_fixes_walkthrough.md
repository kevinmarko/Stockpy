# Batch review 13 fixes: walkthrough

Branch `batch-review-13-fixes`. Detail per finding: `docs/known_issues/batch_review_13_fixes_2026_11.md`.

## What changed, by file

- `shared/orchestrator_runner.py`: the 409 `already_running` branch sets `refusal`
  when no run id can be verified (br011).
- `ml/meta_bootstrap.py`: an `uncertain` set (registry read error, `load_latest` /
  `register` exceptions) is kept at revocation; an unreadable registry registers
  nothing new (br003).
- `data/sentiment_sources.py`: `_edgar_filing_stamp` returns max(ET, UTC) readings (br001).
- `validation/pbo_basis.py` (+ `is_finite_pbo`), `validation/harness.py`, both report
  templates, `scripts/preflight_check.py`, `scripts/refresh_validations.py`,
  `investyo_mcp_server.py::_mcp_pbo_text`; webapp `format.ts`, `StrategyHealth.tsx`,
  `ui.tsx`, `Comparison.tsx`, `ValidationTrend.tsx`, `types.ts`, mock Deep Value card (br012).
- `investyo_mcp_server.py::run_stress_scenario_simulation`: union alignment,
  per-day renormalization and coverage, two fail-closed checks (br002).
- `evaluation_engine.py`: `_heat_halted_advice` for halted rows (br005).
- `execution/rule_study_promotion.py::_apply`: `_baseline_reason` on the fresh view (br017).
- `pilots/rule_study_lab.py`: Σα capped at 1; webapp label/mock/type text (br018).
- `signals/news_catalyst.py`: cache only with a pipeline (br004).
- `pilots/lab_scoreboard.py`: `_control_label`, queue-state mapping, interpolated
  target; `webapp/src/components/LabScoreboard.tsx`: `summaryParts` (br007-br010).
- `cache/cache_store.py`: `EMPTY_RESULT_TTL`, `@cached` negative cache (br013).
- `engine/agent_sentiment.py`: `asyncio.to_thread` (br014).
- `pipeline/advisory_inputs.py`: batch read + one filter (br019).
- Tests: `test_evaluation_engine_review_fixes_2026_11_19.py` (br006),
  `test_rule_study_promotion_e2e.py` fixture (fresh baseline = its ".env" stand-ins).
- Docs: RUNBOOK (br016), known issue + README row, architecture docs, testing index.

## Fail-on-old proofs

Each new test was run with the old file restored (`git checkout origin/main -- <file>`,
then the new copy put back), or, for br006 (a test-only fix), under a mutation that
removes the dead-letter: the new test fails and the old test passes under it.
br008's old-code run used the old component with a shim `summaryParts` mirroring its
fixed seven-status list (the old component did not export one).

## Judgment calls

- br007: a sizing study's arm values are the identity-only ATR multiple, not the
  probe setting, so its label shows the live probe value labelled "live" instead of
  an arm value.
- br009: an unknown queue state is `unavailable`, not `not_started`.
- br013: negative TTL is 1 hour (capped at the cadence TTL). The empty cold-history
  marker was not done: `get_history_incremental` was off limits for this PR.
- br002: thresholds 50% per-day coverage (the existing book minimum) and 80% of the
  window's business days.
- br017: the e2e fixture now patches `_baseline_settings` so the fresh view sees the
  same ".env" stand-ins as the process; without it the new re-check correctly
  refused on the default `MACRO_REGIME_GATE_ENABLED=True`.
- br012: the zero-trial harness fallback still records `n_trials=1`; its PBO is NaN,
  so the finiteness check already keeps it from being labelled single-trial.
