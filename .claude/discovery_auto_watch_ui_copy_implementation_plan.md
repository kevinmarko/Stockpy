# Discovery auto-watch: webapp wording

Started stacked on `discovery-auto-watch` (PR 1603, since merged; this now targets `main`). Operator task, 2026-12-01: make the Agentic Trading
screen's Discovery wording accurate with `DISCOVERY_AUTO_WATCH_ENABLED` on or off.

## Plan
1. `GET /agentic/discovery` adds `auto_watch {enabled, watchlist_env_set, max_active, sell_days}`
   from live settings, so the screen never assumes the state or types a limit.
2. `GET /thresholds` adds the two limits for the help glossary.
3. Screen: new section subtitle, a state-dependent note (on or off, Watch blocked by `WATCHLIST`,
   unreported by an older backend), and a line under each Watch result.
4. Help: fix "never run automatically"; add a "discovery auto-watch" term.
5. Mock/live parity, tests.

## Documentation
`docs/RUNBOOK.md` section 3.36 gets one bullet. No CLAUDE.md/AGENTS.md rule changes.
