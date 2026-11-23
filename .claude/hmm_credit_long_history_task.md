# HMM credit input with a long history — task tracker

- [x] `HMM_CREDIT_SPREAD_SERIES` setting (Literal BAA10Y | BAMLH0A0HYM2, default BAA10Y), env_io allowlist, Pilots tunables enum, mock parity
- [x] macro_engine fetches the configured series; sidecar records `credit_input`
- [x] `regime/hmm_regime.py::credit_input_id` (series id or "none")
- [x] PIT replay: `PitHmmConfig.credit_spread_series`, required series, cache v4
- [x] refresh_validations: paper_rules_family cell records `C` from shipped defaults
- [x] validation_owner: `C` vs live input, fail closed on unreadable values, missing `C` = HY
- [x] Tests (validation_owner, pit_hmm_regime, hmm_regime_calibration, keysets, tunables)
- [x] Generated census/liveness docs regenerated
- [x] Docs: tuning guide section, regime_multiplier note, signal-engines, testing, FEATURE_TIER_HISTORY
- [ ] Honesty audit, make local-ci, PR, merge
- [ ] Post-merge: daemon restart + cycle (sidecar credit_input = BAA10Y), paper_rules_family re-run, preflight, record results
