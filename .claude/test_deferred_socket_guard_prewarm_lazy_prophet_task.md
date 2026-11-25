# Task tracker: deferred test-infrastructure items (follow-up to #1361)

Plan: `.claude/test_deferred_socket_guard_prewarm_lazy_prophet_implementation_plan.md` (approved 2026-11-25).

- [ ] WP1 socket + httpx layers of the offline network guard (proxy endpoint counts as external)
- [ ] WP2 assertion-rewrite cache pre-warm (`scripts/prewarm_pytest_cache.py`, local_ci `prewarm` step, `make ci`)
- [ ] WP3 lazy Prophet import in `forecasting_engine.py`
- [ ] Review each package, commit one per package
- [ ] Docs: CLAUDE.md/AGENTS.md, testing.md, known_issues hidden-network doc, signal-engines.md, webapp-and-gui.md, orchestration-entrypoints.md
- [ ] Full offline suite + `make local-ci`; fresh-clone timing
- [ ] PR, self-review, merge, sync main

Not done, with numbers: lazy statsmodels (~0 s: `macro_engine.py` imports it anyway), lazy pandas_ta (0.09 s).
