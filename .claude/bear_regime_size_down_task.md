# Bear-regime size-down: task tracker

Branch `bear-regime-size-down`. Plan: `.claude/bear_regime_size_down_implementation_plan.md`.

- [x] Settings: `HMM_REGIME_GATE_MODE` (size_down|block, DANGEROUS_KEYS), `HMM_BEAR_MIN_SIZE_MULTIPLIER` (0.25), `ADVISORY_MACRO_SCORE_PENALTY` (10); env_io ALLOWED_KEYS
- [x] C: `signals/regime_multiplier.py::bear_sizing_multiplier` floor (single formula)
- [x] B: `execution/risk_gate.py::hmm_regime_check` passes in size_down with an audit reason
- [x] A: `strategy_engine._kill_switch_forces_hold` honors `MACRO_REGIME_GATE_ENABLED` (fail closed on data_unavailable / RECESSION / CREDIT EVENT)
- [x] D: `engine/advisory.py` configurable penalty + bear size factor (hard gate and sector veto unchanged)
- [x] E: `execution/agentic_preflight.py` skips `REGIME_RISK_OFF` in size_down
- [x] Go-live disclosure row in `scripts/preflight_check.py`
- [x] Tests: `tests/test_bear_regime_size_down.py` (48) + existing suites pinned to block mode where they test the block behavior
- [x] Mutation checks (floor removed, risk-gate branch disabled, default flipped to block) each fail tests
- [x] Census / liveness artifacts regenerated
- [x] Docs: signals/regime_multiplier.md, architecture/execution.md, architecture/signal-engines.md, AGENTIC_TRADING_SAFETY_FRAMEWORK.md, RUNBOOK §3.6, HOW_TO_GUIDE, README, signals/timeseries_momentum.md
- [ ] Targeted tests + `make local-ci` (pr profile) green, table in PR
- [ ] Draft PR, merge
- [ ] Mac: what-if on the live snapshot, deploy, verify next cycle
