# HMM transition floor + tempering — task tracker

- [x] `regime/hmm_regime.py`: `transition_floor` in `filtered_posteriors` / `calibrated_regime` (local copy, validated 0..0.5)
- [x] `settings.py`: `HMM_CALIBRATION_TEMPERATURE` 1 → 64; new `HMM_CALIBRATION_TRANSITION_FLOOR` = 0.03
- [x] `shared/env_io.py` allowlist, `api/pilots_api.py` Regime Model tunables, `webapp/src/api/mock.ts` parity
- [x] `macro_engine.py::_apply_hmm_calibration` passes and records the floor
- [x] `validation/pit_hmm_regime.py` (cache v3, memo keyed by (T, floor)), `scripts/refresh_validations.py` (cell `F`)
- [x] `execution/validation_owner.py` compares `F` (missing = 0.0)
- [x] Tests: calibration, PIT replay, validation owner, settings keysets, tunables, paper-rules replay
- [x] Docs: tuning guide, signal-engines, regime_multiplier, testing, FEATURE_TIER_HISTORY, census/liveness regen
- [ ] `make local-ci`, PR, merge, main sync
- [ ] Post-merge: daemon restart, sidecar check, `refresh_validations --strategies paper_rules_family`, preflight
