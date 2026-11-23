# HMM risk-on ensemble: task tracker

- [x] Step 0: re-measure with the live 504-day window. Mean of 6 {504, 730}: Sharpe 0.660 / MaxDD −12.3%, against the single (42, 504) fit's 0.555 / −14.3%. The pre-registered rule passed, so {504, 730} ships.
- [x] `regime/hmm_regime.py`: `combine_calibrated`, `ensemble_id`, `ensemble_min_members`
- [x] `settings.py`: `HMM_ENSEMBLE_SEEDS` and `HMM_ENSEMBLE_WINDOW_DAYS`, with a validator; added to the `shared/env_io.py` allowlist and the JSON keys
- [x] `macro_engine.py`: one warm detector per member, a window per member, SPY top-up, ensemble record in the sidecar
- [x] `validation/pit_hmm_regime.py`: `build_pit_hmm_ensemble_series`, cache version 5
- [x] `scripts/refresh_validations.py`: the replay uses the ensemble and the calibration cell records `"E"`
- [x] `execution/validation_owner.py`: `E` mismatch check (missing = `s42|w504`, unreadable fails closed)
- [x] Tests in `test_hmm_regime_calibration`, `test_pit_hmm_regime` and `test_validation_owner`
- [x] Settings census and liveness docs regenerated
- [x] Docs: tuning guide, `regime_multiplier`, `signal-engines`, `testing`, `FEATURE_TIER_HISTORY`
- [ ] Honesty review, `make local-ci`, PR, merge
- [ ] Daemon restart, then check the sidecar
- [ ] Re-run `paper_rules_family` and the preflight, then a docs PR with the results
