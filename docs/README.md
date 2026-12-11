# Documentation Library — Index

This is the table of contents for everything under `docs/`. Start here if you're
looking for a specific doc and don't already know its path.

For the standing architecture/conventions reference agents follow when working in
this repo, see [`../CLAUDE.md`](../CLAUDE.md) (mirrored to `../AGENTS.md`) — this
index covers the same core docs plus the ~55 supplementary ones CLAUDE.md's own
table doesn't enumerate individually.

## Core reference

The load-bearing docs also listed in CLAUDE.md's "Key documentation files" table.

| File | Purpose |
|------|---------|
| [`architecture.md`](architecture.md) | Mermaid data-flow diagram (Engines → DTOs → Signals → Strategy → Advisory → Broker [quarantined]) |
| [`architecture/`](architecture/) | Per-module architecture reference, split by subsystem — see its own files below |
| [`signals/README.md`](signals/README.md) | Index of all 18 registered `SignalModule` implementations, plus related non-module docs |
| [`known_issues/README.md`](known_issues/README.md) | Index of dated production-issue write-ups (fixed / resolved / mitigated / diagnosed) |
| [`incident_log.md`](incident_log.md) | Template + log for production incidents (referenced by RUNBOOK.md §6) |
| [`HOW_TO_GUIDE.md`](HOW_TO_GUIDE.md) | End-user guide for every platform feature |
| [`RUNBOOK.md`](RUNBOOK.md) | Operational runbook — pre-market checklist, incident playbooks, advisory pause procedure |
| [`GO_LIVE_CHECKLIST.md`](GO_LIVE_CHECKLIST.md) | Pre-live checklist (all automatable items covered by `preflight_check.py`) |
| [`FEATURE_TIER_HISTORY.md`](FEATURE_TIER_HISTORY.md) | Detailed dated changelog for every Tier/Task/Scope feature shipped since 2026-06 |
| [`test_coverage_analysis.md`](test_coverage_analysis.md) | Test-coverage audit — suite inventory, module-level gap table, prioritized roadmap |
| [`AGENTIC_TRADING_SAFETY_FRAMEWORK.md`](AGENTIC_TRADING_SAFETY_FRAMEWORK.md) | Capability map, guardrail status, and structural gaps for the agentic trading surface |
| [`BUG_HUNTING_PROCESS.md`](BUG_HUNTING_PROCESS.md) | Bug hunting SOP, 4-tier severity model, 5-phase workflow, domain checklists |
| [`VALIDATION_STRATEGY_FIX_LOG.md`](VALIDATION_STRATEGY_FIX_LOG.md) | Dated rollup of `STRATEGY_REGISTRY` deployability-gate fix attempts |
| [`skill_evals/stockpy_gate_audit/README.md`](skill_evals/stockpy_gate_audit/README.md) | Eval iterations, description-trigger optimization and pointer test behind the `stockpy-gate-audit` skill |

### `docs/architecture/` — one file per subsystem

| File | Covers |
|------|--------|
| [`data-layer.md`](architecture/data-layer.md) | `config.py`, `dto_models.py`, `data_engine.py`, market data, Robinhood client/portfolio/orders, historical store, brokerage credentials |
| [`signal-engines.md`](architecture/signal-engines.md) | `processing_engine.py`, `macro_engine.py`, HMM regime, `technical_options_engine.py`, `forecasting_engine.py`, `strategy_engine.py`, `sizing/` |
| [`simulation-eval-reporting.md`](architecture/simulation-eval-reporting.md) | `simulation_engine.py`, `universe_engine.py`, `research_engine.py`, `evaluation_engine.py`, `transactions_store.py`, reporting |
| [`execution.md`](architecture/execution.md) | `execution/cost_model.py`, `broker_base.py`, `fmp_paper_broker.py`, `broker_selection.py`, `kill_switch.py`, `risk_gate.py`, `order_manager.py`, `queue_builder.py`, `compose.py` — plus the full options-desk `pilots/*.py` block (13+ modules: risk/Greeks, delta hedging, vol surface, scenario matrix, earnings crush, unusual options flow, alerts, HAR-RV, vol mispricing, gamma scalping, dispersion, 0DTE, VPIN, SOR, LOB, GEX, copula stat-arb) and `ml/drl_market_maker.py` |
| [`observability-and-apis.md`](architecture/observability-and-apis.md) | `observability/*`, `api/state_api.py`, `api/control_api.py`, `api/pilots_api.py`, `llm/status_store.py`, `investyo_mcp_server.py` |
| [`webapp-and-gui.md`](architecture/webapp-and-gui.md) | `webapp/` (Pilots PWA), `api/data_api.py`, `api/metrics_api.py`, the daemon runtime, `shared/` (live backend modules); notes the Streamlit desktop app's deletion (2026-09) |
| [`validation-and-signals.md`](architecture/validation-and-signals.md) | `validation/purged_cv.py`, `metrics.py`, `harness.py`, `stress_scenarios.py`, the `signals/` package |
| [`ml-and-reports.md`](architecture/ml-and-reports.md) | `ml/` pipeline, `reports/*.html.j2` templates, `ai_verification_prompts.py` |
| [`testing.md`](architecture/testing.md) | Index of every file under `tests/` and what each covers |
| [`orchestration-entrypoints.md`](architecture/orchestration-entrypoints.md) | `engine/__init__.py`, `engine/advisory.py`, `.env` loading, `alerting.py`, `main_orchestrator.py`, and the archived `main.py` (now `legacy/main.py`) |

## Integration references

Active, current reference docs for a specific third-party integration — not one-off
plans; kept up to date as each integration evolves.

| File | Covers |
|------|--------|
| [`FMP_INTEGRATION.md`](FMP_INTEGRATION.md) | Financial Modeling Prep data layer — 28-setting reference, adjustment-mode gotchas, verification checklist |
| [`FMP_API_USAGE_GUIDE.md`](FMP_API_USAGE_GUIDE.md) | How to call FMP inside the plan's 30-day bandwidth limit: plan limits, every endpoint we call with FMP's refresh cycle and the recommended cadence, mistakes found, bar-history rules, unused Starter data, review checklist |
| [`JULES_INTEGRATION.md`](JULES_INTEGRATION.md) | Google Jules autonomous coding-agent integration |
| [`GOOGLE_NOTEBOOK_INTEGRATION.md`](GOOGLE_NOTEBOOK_INTEGRATION.md) | Google NotebookLM modular knowledge-pack export (`scripts/export_notebooklm.py`) — 5 topic-scoped Markdown sources plus a consolidated file, for grounding NotebookLM's AI analysis/Audio Overview in the operator's live platform state; includes the mandatory privacy/data-handling disclosure |

## Settings census (generated + hand-maintained pair)

`settings_field_census.md`/`.json` are **regenerated by `scripts/measure_settings_census.py --write`**
— do not hand-edit. They (and `settings_liveness.json`) are refreshed on main by the nightly
job (`scripts/regenerate_settings_artifacts.py`, RUNBOOK §5.1b); a PR leaves them alone. `settings_partition_notes.md` is hand-written prose triaging a
specific historical census run and relative-links back to the generated file, so all
three stay co-located at `docs/` root rather than moving into `plans/`.

| File | Purpose |
|------|---------|
| [`settings_field_census.md`](settings_field_census.md) | Generated: every `Settings` field, measured usage, classification |
| `settings_field_census.json` | Same data, machine-readable |
| [`settings_partition_notes.md`](settings_partition_notes.md) | Hand-written plain-English triage of a specific census run |

## `docs/plans/` — implementation plans

One doc per feature design/implementation plan, shipped or in-progress — the
artifact of this repo's "plan before building" workflow (see CLAUDE.md's Agent
Workflow section). Kept as a historical record of *why* a feature was built the way
it was, not just *what* shipped (that's `FEATURE_TIER_HISTORY.md`'s job).

| File |
|------|
| [`AGENT_WORKFLOW_HARDENING_PLAN.md`](plans/AGENT_WORKFLOW_HARDENING_PLAN.md) |
| [`AUDIT_RUNTIME_TUNABLES_SUBROUTES.md`](plans/AUDIT_RUNTIME_TUNABLES_SUBROUTES.md) |
| [`AUTOPILOT_PLAN.md`](plans/AUTOPILOT_PLAN.md) — the Pilots marketplace layer (`pilots/`, the Pilots PWA) |
| [`CONFIG_SCHEMA_PLAN.md`](plans/CONFIG_SCHEMA_PLAN.md) |
| [`DATA_LAYER_PLAN.md`](plans/DATA_LAYER_PLAN.md) |
| [`FORECAST_BACKFILL_PLAN.md`](plans/FORECAST_BACKFILL_PLAN.md) |
| [`GUI_OPERATIONAL_IMPROVEMENTS_PLAN.md`](plans/GUI_OPERATIONAL_IMPROVEMENTS_PLAN.md) |
| [`IMPLEMENTATION_PLAN_pilot_marketplace_tools.md`](plans/IMPLEMENTATION_PLAN_pilot_marketplace_tools.md) |
| [`IMPROVEMENT_PLAN.md`](plans/IMPROVEMENT_PLAN.md) |
| [`MCP_EXPANSION_PLAN.md`](plans/MCP_EXPANSION_PLAN.md) |
| [`MCP_EXPANSION_WALKTHROUGH.md`](plans/MCP_EXPANSION_WALKTHROUGH.md) |
| [`ML_PIPELINE_PLAN.md`](plans/ML_PIPELINE_PLAN.md) |
| [`OBSERVABILITY_PLAN.md`](plans/OBSERVABILITY_PLAN.md) |
| [`OPAL_BUILD_SPEC.md`](plans/OPAL_BUILD_SPEC.md) — the Opal (OpenAI) research agent |
| [`PROMPT_REGISTRY_PLAN.md`](plans/PROMPT_REGISTRY_PLAN.md) |
| [`PYTEST_XDIST_SPEEDUP_PLAN.md`](plans/PYTEST_XDIST_SPEEDUP_PLAN.md) |
| [`RLHF_Calibration_Plan.md`](plans/RLHF_Calibration_Plan.md) |
| [`TIER_2_3_HISTORICAL_PERSISTENCE.md`](plans/TIER_2_3_HISTORICAL_PERSISTENCE.md) |
| [`oauth_multi_user_plan.md`](plans/oauth_multi_user_plan.md) |

## `docs/handovers/` — agent handover, synthesis & audit-report docs

Session-to-session context handoffs and standalone audit/gap-analysis reports —
useful background, not standing instructions.

| File |
|------|
| [`agentic_trading_handover.md`](handovers/agentic_trading_handover.md) |
| [`agentic_trading_synthesis.md`](handovers/agentic_trading_synthesis.md) |
| [`dashboard_handover.md`](handovers/dashboard_handover.md) |
| [`mcp_server_split_brain.md`](handovers/mcp_server_split_brain.md) — `investyo-platform` local vs. GCP-VM MCP server drift |
| [`project_review_and_gap_analysis.md`](handovers/project_review_and_gap_analysis.md) |

## Root-level docs (outside `docs/`)

| File | Purpose |
|------|---------|
| [`../README.md`](../README.md) | Repo README |
| [`../CLAUDE.md`](../CLAUDE.md) / [`../AGENTS.md`](../AGENTS.md) | Standing agent instructions — byte-identical, kept in sync by `.claude/hooks/sync_agent_docs.sh` |
