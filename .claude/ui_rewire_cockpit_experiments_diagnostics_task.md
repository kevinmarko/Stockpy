# UI rewire (Today cycle story · Experiments hub · Diagnostics bench) — task tracker

Plan: `.claude/ui_rewire_cockpit_experiments_diagnostics_implementation_plan.md`

## Phase 0 — research & plan
- [x] Gap analysis: backend capabilities vs webapp (which are surfaced / partial / missing)
- [x] Wireframe options A/B/C on the Design canvas; operator picked B → A → C2
- [x] Data-source survey: Today + Experiments
- [x] Data-source survey: diagnostics
- [x] Plan with API contracts C-1…C-6
- [ ] Fable advisor review of the plan; amendments applied

## Phase B — Today as a cycle story
- [ ] BE-1 runner step records + snapshot `cycle_steps` + `GET /pipeline/last-cycle`
- [ ] BE-2 `GET /pilots/paper-broker/corporate-actions`, `GET /today/changes`, `/readiness` TTL
- [ ] FE-1 cycle strip, change feed, expanded track-record card, Paper Broker corporate-actions tab

## Phase A — Experiments hub
- [ ] BE-3 `GET /strategy/experiments` + `/strategy/experiments/detail`
- [ ] FE-2 Strategies → Experiments tab + `<dialog>` sleeve drawer

## Phase C2 — Diagnostics bench
- [ ] BE-4 `GET /diagnostics`, `GET /diagnostics/{id}`, library moves, `--json-out` writer
- [ ] FE-2 Research → Diagnostics bench screen

## Integration & verification
- [ ] Merge agent worktrees; resolve append conflicts
- [ ] Targeted pytest files green
- [ ] `make local-ci ARGS="--profile quick"` green
- [ ] webapp typecheck / test / build green
- [ ] Browser check at 1280px and 390px (mock mode), no console errors
- [ ] Reviews: api-parity-reviewer, honesty-auditor, Fable final pass — findings addressed
- [ ] Docs updated (architecture, RUNBOOK, HOW_TO_GUIDE, help content, testing index)
- [ ] Walkthrough written; draft PR opened
