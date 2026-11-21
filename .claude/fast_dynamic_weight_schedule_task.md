# Fast dynamic-weight schedule — task tracker

- [x] Profile the 14:02 refresh from its job log (`signal_replay_weighting_dynamic_ic` 69+ min)
- [x] Extract `_rank_ic_rows`, `_fill_ic_record` and `_base_ic_record` in `signals/dynamic_weights.py` (live path unchanged)
- [x] `_precompute_daily_ic` + rewritten `build_dynamic_schedule` in `validation/dynamic_weights_replay.py`
- [x] Old loop kept verbatim as `_reference_schedule` in the tests; 10 equivalence tests, covering every status, thin_only, a date subset and late-starting closes
- [x] Benchmark: 1,000 dates × 60 names, 41.6 s → 0.38 s (108×), max |diff| 0
- [ ] ruff + make ci + local-ci quick; PR; merge
- [ ] End-to-end: the queued ablation run reproduces run 2's static/dynamic numbers
