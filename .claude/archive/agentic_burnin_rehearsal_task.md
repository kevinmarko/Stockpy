# Agentic burn-in rehearsal mode: task tracker

Plan: `.claude/agentic_burnin_rehearsal_implementation_plan.md` (operator-approved 2026-11-23).
Walkthrough: `.claude/agentic_burnin_rehearsal_walkthrough.md`.

## Code
- [x] `execution/agentic_preflight.py`: `REHEARSAL_WAIVABLE_GATE_CHECKS`, `NON_RISK_GATE_REASONS` (moved here,
      re-exported by the cycle), `gate_block_check_names`, `rehearsal_waivable`, `covered_verdicts`;
      `IntentVerdict.rehearsal_waived` / `rehearsal_selected`; `PreflightReport.rehearsal`;
      `preflight(..., rehearsal=)` (review only; honest `passed`); CLI `_cycle_is_rehearsal` from
      `<--queue>.parent/cycle.json`.
- [x] `execution/agentic_cycle.py`: `GateResult.rehearsal`; `gate(..., rehearsals_today=)`;
      `_rehearsal_eligible`; `rehearsals_today()`; new skips `rehearsal_done_today`,
      `rehearsal_attempts_exhausted`; `evaluate_gate` passes the count; `start_cycle` writes
      `rehearsal`; `preflight_passed` covers rehearsal-selected intents; `cycles.jsonl` records carry it;
      `build_summary` / `summary_for_run` rehearsal title and lines.
- [x] `execution/agentic_research.py`: `required_coverage` via `covered_verdicts`.
- [x] `execution/agentic_review.py`: `rehearsal_days`, `n_rehearsed`, `burnin.rehearsal_days`,
      `burnin.disclosures`, push title "(K rehearsal)".
- [x] `execution/agentic_order_guard.py`: unchanged (still requires `passed is True` and a live cycle).

## Agent docs
- [x] `.claude/commands/rh-agentic-cycle.md` (begin output, passed list, Trader unattended rules, push).
- [x] `.claude/skills/robinhood-execution/SKILL.md` + `.agents/` mirror (kept identical apart from the
      existing port note).
- [x] `.claude/agents/rh-trader.md`, `rh-risk-manager.md`, `rh-research-scout.md`, `rh-strategy-analyst.md`.

## Docs
- [x] `docs/RUNBOOK.md` (skip reasons + burn-in READY criteria).
- [x] `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md` (guardrail 9).
- [x] `docs/architecture/execution.md`, `docs/architecture/testing.md`.
- [x] Regenerated `docs/settings_field_census.{json,md}` and `docs/settings_liveness.json` (line shifts only).

## Tests
- [x] `tests/test_agentic_burnin_rehearsal.py` (51 tests).
- [x] Mutation check: rehearsal verdicts `passed=True` → 6 tests fail (preflight, CLI, 2 guard, 2 review); reverted.
- [x] `tests/test_agentic_*.py`, `tests/test_rh_agent_tool_allowlists.py`, `tests/test_agent_docs_sync.py`,
      `tests/test_pipeline_smoke.py`, `tests/test_measure_settings_census.py`, `tests/test_settings_liveness.py`.
- [ ] `python3 scripts/local_ci.py --profile pr` (coordinator, before the PR).

## Not in scope (follow-ups)
- The webapp burn-in widgets (`shared/agentic_approvals.py` passes through `review_days` only) do not show
  `rehearsal_days` / `disclosures` yet.
