# HMM stale macro -> unavailable — task tracker
- [x] Branch `hmm-regime-stale-macro-unavailable` from origin/main
- [x] Age bound in `compute_hmm_risk_on_probability` (raw + calibrated paths), reusing FRED_MAX_OBSERVATION_AGE_DAYS
- [x] As-of/age in log + calibration sidecar `detail`
- [x] Regression tests; ran before fix (12/21 fail) and after (25/25 pass)
- [x] Bit-identical fresh reading vs origin/main code (scratch worktree check)
- [x] Downstream trace (risk gate, regime multiplier/sizer, advisory/RH queue, preflight, paper probe, sleeves)
- [x] Known-issue write-up + README row, architecture docs
- [x] Targeted tests + local_ci quick
- [x] Draft PR
