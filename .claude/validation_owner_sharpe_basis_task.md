# validation_owner_sharpe_basis — task tracker

- [x] Verify/refute the fat-tail hypothesis with per-path numbers (refuted: 28/45 NaN CPCV paths dropped by the nanmean)
- [x] Decide the honest gate basis (keep full-sample; reject CPCV mean-OOS) — `validation_owner_sharpe_basis_finding.md`
- [x] Plan reviewed and approved by the operator: Phase A + Phase B option 1 — `validation_owner_sharpe_basis_implementation_plan.md`
- [x] Phase A: `active_span_metrics`, `headline.active_span`, owner disclosure clause
- [x] Phase B1: `oos_paths_total` / `oos_paths_valid` in the harness, summary JSON, preflight research suffix
- [x] Fix found on the way: `_max_drawdown` peak anchored at the starting equity 1.0
- [x] Tests (targeted: 661 passed) and docs (fix log, architecture, runbook, testing index, FEATURE_TIER_HISTORY)
- [x] `make local-ci`: lint / slow / bandit / pip-audit PASS; offline: 3 stale generated-docs failures (settings liveness/census line numbers) regenerated and re-run green; webapp steps not runnable in a worktree without node_modules (no webapp file touched)
- [ ] After merge: re-run `python -m scripts.refresh_validations --strategies paper_rules_family,paper_rules_v3x_caps_stop_runup` so the live reports carry `active_span` / `oos_paths_*`
- [ ] Open operator decision: Phase B option 2 (fail closed on a minimum valid-path fraction)
