# F4 FMP run: skip the unused FRED-lag sensitivity, show HMM progress — walkthrough

## Problem
The operator's first `--source fmp` run of the F4 tail-attribution tool (2026-11-25) looked hung and was
stopped after about 8 minutes. Nothing was broken, but:
- Since 2026-11-23 the PIT HMM regime is a 6-fit ensemble (`HMM_ENSEMBLE_SEEDS` [42, 1, 2] ×
  `HMM_ENSEMBLE_WINDOW_DAYS` [504, 730]). Each fit is a weekly-refit walk-forward over 2005 → today,
  about 8 minutes on the Mac.
- `scripts/refresh_validations.py::_compute_paper_rules_family` then runs the FRED-lag sensitivity, two
  more full ensembles (lag 0 and lag 2), so 18 walk-forwards in all, about 2½ hours.
- F4 reads only `market`, `regimes` and `sim_kwargs` from the bundle, so it never uses the lag result.
- Between fits only HMM warnings were printed, so there was no way to tell progress from a hang.

## Change
- `_compute_paper_rules_family(..., lag_sensitivity=True)`: with `False`, the lag passes are skipped and
  `family_diagnostics.macro_lag_sensitivity` records `"skipped": "not run: ..."` (never invented lag rows).
  The default is unchanged, so the validation harness / `refresh_validations` keep measuring it.
- `validation/paper_rules_tail_attribution.py::fmp_bundle` passes `lag_sensitivity=False`.
- `validation/pit_hmm_regime.py::build_pit_hmm_ensemble_series` logs one INFO line when each member
  starts and one when it ends (`ensemble member i/n (seed, window, macro lag): start.` /
  `... done in N min.`).
- The F4 CLI (`--source fmp` only) sets up logging so those lines show (`basicConfig` at WARNING, a no-op
  if logging is already configured, plus INFO for `validation.pit_hmm_regime`).
- Docs: `docs/experiments/v3x_left_tail_attribution_2026_11.md` §5 now gives the real runtime, the
  progress lines and a pinned `--end` (the PIT cache is keyed on the data, so an end date that moves
  every day never reuses a finished fit).

No setting, default, study design, arm, adoption logic or planned n changed. Paper behaviour is unchanged.

## Tests
- `tests/test_refresh_validations.py::TestPaperRulesFamilyLagSensitivitySkip`: with the skip, the PIT
  builder runs once per ensemble member (versus 3× without it); regimes, returns, `sim_kwargs` and
  `selection_and_dsr` are identical with and without it. The regime stub depends on the macro lag, so a
  leak would show. The default path still produces `lag_0`/`lag_2`.
- `tests/test_paper_rules_tail_attribution.py::TestFmpBundleSkipsLagSensitivity`: `fmp_bundle` calls the
  family with `cache=True, lag_sensitivity=False`.
- `tests/test_pit_hmm_regime.py::TestEnsemble::test_logs_one_start_and_one_done_line_per_member`.

## Expected Mac runtime
About 6 × 8 ≈ 50 minutes the first time, then a few minutes for the 10-variant simulation and the toggle
table. A fit already cached from the stopped run is reused only if the cache key matches (same data,
config and `regime/hmm_regime.py` source).
