# Live-weight deployability check: implementation plan

Observability only (feature freeze: measurement of existing behavior). No weight, module or scoring change.

Problem: `cross_sectional_momentum` fails its gate (PBO 0.867) since 2026-11-15 yet keeps weight 15; nothing flags a live-weighted, non-deployable module.

Design
1. `shared/live_weight_deployability.py`: modules with non-zero weight (SIGNAL_WEIGHTS minus DISABLED_SIGNAL_MODULES, registered only). Module -> strategy from single-module Pilots in `pilots/catalog.py` (reviewed join; never guessed). Verdicts: deployable / failed / unknown (summary missing, unreadable or no boolean) / never_validated (no join, including blend-only modules). Never raises; missing numbers stay None.
2. `scripts/preflight_check.py::check_live_weight_deployability`: WARN (passed=True, warning=True), module, weight, verdict, PBO/DSR/Sharpe/MaxDD, run date. In ALL_CHECKS, not advisory-skipped.
3. `main_orchestrator._write_state_snapshot`: orchestrator-only top-level `live_weight_deployability` (null when unavailable); pinned in `tests/test_state_snapshot_parity.py::ORCHESTRATOR_ONLY_TOP_LEVEL_FIELDS`.
4. Tests: `tests/test_live_weight_deployability_check.py` (offline, tmp reports dir).
5. Docs: `docs/known_issues/score_rewards_extension_2026_11.md`, `docs/architecture/validation-and-signals.md`, `docs/RUNBOOK.md` pre-market checklist.

Out of scope: changing weights, disabling modules, REGIME_SIGNAL_WEIGHTS folding, webapp screen.
