# UI rewire (Today cycle story · Experiments hub · Diagnostics bench) — task tracker

Plan: `.claude/ui_rewire_cockpit_experiments_diagnostics_implementation_plan.md`

## Phase 0 — research & plan
- [x] Gap analysis: backend capabilities vs webapp (which are surfaced / partial / missing)
- [x] Wireframe options A/B/C on the Design canvas; operator picked B → A → C2
- [x] Data-source survey: Today + Experiments
- [x] Data-source survey: diagnostics
- [x] Plan with API contracts C-1…C-6
- [x] Fable advisor review of the plan; amendments applied

## Phase B — Today as a cycle story
- [x] BE-1 runner step records + snapshot `cycle_steps` + `GET /pipeline/last-cycle`
- [x] BE-2 `GET /pilots/paper-broker/corporate-actions`, `GET /today/changes`, `/readiness` TTL
- [x] FE-1 cycle strip, change feed, expanded track-record card, Paper Broker corporate-actions tab

## Phase A — Experiments hub
- [x] BE-3 `GET /strategy/experiments` + `/strategy/experiments/detail`
- [x] FE-2 Strategies → Experiments tab + `<dialog>` sleeve drawer

## Phase C2 — Diagnostics bench
- [x] BE-4 `GET /diagnostics`, `GET /diagnostics/{id}`, library moves, `--json-out` writer
- [x] FE-2 Research → Diagnostics bench screen

## Integration & verification
- [x] Merge agent worktrees; resolve append conflicts
- [x] Targeted pytest files green
- [x] Full `make local-ci` green (required: the PR touches shared test infrastructure, `tests/_process_global_caches.py`)
- [x] webapp typecheck / test / build green
- [x] Browser check at 1280px and 390px (mock mode), no console errors
- [x] Reviews: api-parity-reviewer, honesty-auditor, Fable final pass — findings addressed
- [x] Docs updated (architecture, RUNBOOK, HOW_TO_GUIDE, help content, testing index)
- [x] Walkthrough written; draft PR opened (#1490)
