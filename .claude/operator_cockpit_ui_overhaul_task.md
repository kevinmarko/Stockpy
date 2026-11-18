# Operator Cockpit & UI Overhaul — Task Tracker

Plan: `.claude/operator_cockpit_ui_overhaul_implementation_plan.md`. Walkthrough:
`.claude/operator_cockpit_ui_overhaul_walkthrough.md`.

## Phase 1 — A + B (PR kevinmarko/Stockpy#1188)
- [x] Survey: 4 read-only agents (endpoint gap, nav and stale UI, no-UI capabilities, workflow fit)
- [x] Plan + Fable advisor review (4 blockers folded in)
- [x] A: options→market auto-refresh rename + migration test; help guides; PilotsManager layout
- [x] B1: `GET /readiness`, `collect_status`, track_record bootstrap fix, `daemon_queue_mode`
- [x] Contract: types / client / mock with honest fixtures
- [x] B2: four cockpit widgets, Today home, set-as-home, Liquidate/Rebalance → Portfolio
- [x] Bug fix: `GET /data/account` could start a Robinhood login (cache only now; read failure 503)
- [x] Reviews: api-parity-reviewer (no type mismatches) + honesty-auditor (6 findings fixed)
- [x] Docs: observability-and-apis, webapp-and-gui, testing, HOW_TO_GUIDE, RUNBOOK §3.16
- [x] Lead browser check (9/9, 0 console errors, desktop + phone)
- [x] `make local-ci --profile pr` table in the PR → merged (#1188)

## Phase 2 — C (navigation)
- [x] C1: data-driven hubs from NAV_ITEMS, 5 workflow sections, redirect table, full settings rail
      (PR kevinmarko/Stockpy#1190, merged; local-ci all green: 14,129 offline / 53 slow / 2,072 webapp)
- [ ] C2: tab folds (Strategies hub, Pilots Manager → Pilots, Backfill → Forecasts)
- [x] Floating chat/settings buttons no longer overlap content (seen on Today) — done in C1

## Phase 3 — D (surface hidden capabilities)
- [ ] D1: wire `/data/account`, `/pilots/{id}/trades`, `/metrics/signals/registry`; render drift +
      HMM regime fields already in `/observability/summary`
- [x] D2 backend: `/risk/var-es` (readonly + 300 s TTL), `/validation/pit-coverage`, `/validation/pit-audit`,
      `/agentic/holdings` (branch `cockpit-d-surface-capabilities`, 931 targeted tests green)
- [x] D2 contract: types / client / mock with degraded fixtures + `riskValidationMock.test.ts`
- [ ] D UI wiring: Portfolio risk card + snapshot age, PilotDetail trades, Signals registry, Models drift,
      HMM regime, Mission Control data integrity, Agent tab holdings
- [ ] Deferred with reasons: lookahead check (writes to the DB), structured preflight (nothing
      persisted), models comparison (stub), `PUT /interval` (different origin and token)

## Known follow-ups (not in scope, recorded)
- `compute_gate_status` uses the server's local date (`date.today()`), so the day count can be
  off by one near midnight. Label or fix it in a later pass.
- Dashboard's account-performance chart renders an empty chart with no reason when the curve
  fetch fails (pre-existing).
- `/agentic/status` fabricates `mode:"off", n_intents:0` when the queue file is absent. The
  cockpit guards on `generated_at`; a `queue_present` flag would protect other consumers.
