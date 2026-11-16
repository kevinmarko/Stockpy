# Agent tools: regime explainer + preflight regime check — task tracker

Plan: `.claude/agent_tools_regime_explainer_and_preflight_check_implementation_plan.md`.
Branch: `agent-tools-regime-explainer-and-preflight-check`.

- [x] Read the diagnosis (`docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md`),
      `execution/agentic_preflight.py`, `execution/risk_gate.py::hmm_regime_check`,
      `investyo_mcp_server.py::get_regime_status` (reads the snapshot only), and the daemon's live
      path (`pipeline/production_steps.py::MacroStep`, `pipeline/advisory_inputs.py::build_macro_dto`).
- [x] Implementation plan written first.
- [x] `settings.AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED` (default False) + `SAFETY_CRITICAL_KEY_REASONS`
      (`DANGEROUS_KEYS`) + `shared/env_io.py::ALLOWED_KEYS` + `.env.example`.
- [x] `execution/agentic_preflight.py`: `RegimeNow`, `REGIME_RANK`, `regime_level_reasons`,
      `regime_flip_reasons`, `regime_veto_reasons`, four reason codes, `IntentVerdict.regime_at_decision`,
      `preflight(regime_now=…)`, new `limits` keys, CLI wiring behind the setting.
- [x] `execution/regime_explainer.py` (CLI, `explain()`, `render_text()`, `live_regime_now()`).
- [x] `engine/advisory.py` verbose `[A]` wording: `risk-on p=` in all three branches; HOW_TO_GUIDE example.
- [x] Tests: `tests/test_agentic_preflight_regime_check.py` (39), `tests/test_regime_explainer.py` (23);
      `execution/regime_explainer.py` added to `tests/test_pipeline_smoke.py::_EXECUTION_ZONE_GUARDED_FILES`.
- [x] Regenerated `docs/settings_liveness.json`, `docs/settings_field_census.{json,md}`.
- [x] Docs: `docs/architecture/execution.md`, `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md`.
- [x] Live smoke run of the explainer against real FRED/FMP data (output in the walkthrough).
- [x] Targeted test run + `ruff --select=F821,F822,F823,E9`.
- [x] Walkthrough with MCP-wrapper and agent-procedure recommendations.
- [ ] Commit, push, PR (not merged — operator review).
