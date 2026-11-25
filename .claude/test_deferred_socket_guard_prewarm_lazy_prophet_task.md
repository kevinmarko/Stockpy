# Task tracker: deferred test-infrastructure items (follow-up to #1361)

Plan: `.claude/test_deferred_socket_guard_prewarm_lazy_prophet_implementation_plan.md` (approved 2026-11-25).
Walkthrough: `.claude/test_deferred_socket_guard_prewarm_lazy_prophet_walkthrough.md`.

- [x] WP1 socket + httpx layers of the offline network guard (proxy endpoint counts as external)
- [x] WP2 assertion-rewrite cache pre-warm: built, measured net CPU-negative on every cold run, NOT shipped
- [x] WP3 lazy Prophet import in `forecasting_engine.py`
- [x] Review each package, commit one per package
- [x] Docs: CLAUDE.md/AGENTS.md, conftest docstring, testing.md, known_issues hidden-network doc, signal-engines.md
      (webapp-and-gui.md / orchestration-entrypoints.md unchanged: WP2 not shipped)
- [ ] Full offline suite + `make local-ci`
- [ ] PR, self-review, merge, sync main

Not done, with numbers: lazy statsmodels (~0 s: `macro_engine.py` imports it anyway), lazy pandas_ta (0.09 s),
private-API pre-warm (needs an operator decision).
