# Dynamic signal weights — task tracker (Workstream A)

Plan: `.claude/dynamic_signal_weights_implementation_plan.md`. Branch `dynamic-signal-weights`
(from `origin/main` + merged `origin/live-weight-deployability-check`, PR #1257).

- [x] §0 `data/signal_score_panel_store.py` (`signal_module_scores_daily`, first write per ET day wins)
- [x] §0 root `conftest.py` isolation (`_isolate_signal_score_panel_db_in_tests` + session baseline)
- [x] §0 `scripts/backfill_signal_score_panel.py` (dry run by default, `--write`, `--db-url`)
- [x] §1 `module_ic_stats` (matured-only Spearman IC, Newey-West lag h−1, n_eff, immature/undefined/unavailable)
- [x] §1 gate prior (`validation_runs` first, `reports/` fallback, proxy for blend-only modules)
- [x] §2 `compute_weight_multipliers` (decaying prior, bounds, no rescaling, pins)
- [x] §2 EMA + atomic state + reseed + once per ET day + stale/unavailable
- [x] §3 `resolve_effective_weights`; `SignalAggregator(weights=None)` uses it; `last_effective_weights`
- [x] §3 `strategy_engine.py` Score_Components from the applied weights (`signal_weights=` kwarg)
- [x] §3 `StrategyEvalStep`: decision before scoring, panel write (not synthetic / not fallback), attrs lift
- [x] §3 snapshot `signal_weights_used` + `dynamic_signal_weights` (orchestrator-only pins)
- [x] §3 `pilots/scoring.py` back-out uses recorded weights
- [x] §3 paper entry context `signal_weights_mode` + `signal_weight_multipliers_applied`
- [x] §3 preflight `dynamic_signal_weights` WARN
- [x] §3 settings (MODE default shadow, MIN_MULTIPLIER, IC_HORIZON_DAYS, IC_WINDOW_DAYS), DANGEROUS_KEYS, ALLOWED_KEYS, `.env.example`, census/liveness regenerated
- [x] Tests `tests/test_dynamic_signal_weights_{ic,multipliers,state,wiring}.py`
- [x] Docs: `docs/signals/README.md`, `docs/architecture/{validation-and-signals,signal-engines,data-layer,testing}.md`, `docs/RUNBOOK.md` §3.20, `docs/known_issues/score_rewards_extension_2026_11.md`
- [ ] `make local-ci` (lead runs it serially; not run by this agent)
- [ ] Workstream B (API + webapp panel) and C (point-in-time replay) — separate PRs
