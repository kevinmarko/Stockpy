# Score module ablation replay — task tracker

- [x] Add pre-registered ablation trials (`WEIGHTING_ABLATION_TRIALS`, `_ablated_weights`) to `_compute_weighting_family`
- [x] Single-trial registry entries `signal_replay_weighting_ablate_xsec`, `_ablate_xsec_rs`, `_half_xsec`
- [x] Fail closed when an ablated module is missing from the panel
- [x] Tests in `tests/test_signal_replay_weighting_family.py` (27 pass)
- [x] Regenerate `cli_introspect/command_manifest.json` and `completions/investyo.zsh`
- [x] Docs: known issue (decision rule and command), signal docs, architecture, fix log, stale status lines
- [ ] `make local-ci --profile quick` green; PR opened and merged
- [ ] Real run on the main checkout (~1 h), results recorded
- [ ] Apply the decision rule; present any live weight change to the operator
