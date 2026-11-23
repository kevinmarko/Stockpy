# Paper outcome attribution (WS3) - implementation plan

Branch `paper-outcome-attribution`. Parent plan: spicy-sparking-cupcake (WS3). Closes the paper -> model
feedback loop: measure realized paper outcomes per strategy / module, and feed module-sleeve evidence
into the dynamic signal weights (shadow by default).

## Scope
1. `pilots/paper_outcomes.py::compute_paper_outcomes(since, db_url)` - fixed JSON contract (WS4 builds on it).
   Read-only via `db_config.create_readonly_db_engine`; below-min-n -> None + reason; never raises.
2. `execution/trade_context.py` - 8000-byte budget keeps `score_components` (trim rationale text first).
3. `signals/dynamic_weights.py` - third input `paper` (sleeve excess vs control), shrunk `n/(n+30)`,
   factor `1 + 0.25*clip(shrunk/0.01,-1,1)`, blended at weight 0.4, graduated degrade. Mode unchanged.
   New setting `DYNAMIC_WEIGHTS_PAPER_PRIOR_N=30`. Additive `paper` field in `/strategy/dynamic-weights`
   (`pilots/dynamic_weights.py`, optional in `webapp/src/api/types.ts` + `mock.ts`).
4. `scripts/paper_outcome_report.py` (`--json`, `--since`).
5. Tests: `tests/test_paper_outcomes.py`, `tests/test_dynamic_signal_weights_paper.py`,
   `tests/test_trade_context_score_components_budget.py`; AST-guard allowlist entry.
6. Docs: `docs/architecture/observability-and-apis.md`, `docs/architecture/validation-and-signals.md`,
   `docs/HOW_TO_GUIDE.md` section 23; regenerate settings census/liveness.

## Not touched (other workstreams)
`main_orchestrator.py`, `strategy_engine.py`, `pipeline/production_steps.py`, `api/pilots_api.py` routes,
webapp screens. Module sleeve ids (`module/<name>`, `module/control_random`) are a contract with WS1.

## Defaults changed
New setting `DYNAMIC_WEIGHTS_PAPER_PRIOR_N=30`. `DYNAMIC_SIGNAL_WEIGHTS_MODE` stays `shadow`, so no
score or paper behavior changes on pull.
