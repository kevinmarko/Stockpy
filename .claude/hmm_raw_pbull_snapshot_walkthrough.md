# HMM raw P(bull) in the snapshot — walkthrough (2026-11-20)

Follow-up disclosed by PR #1227 (calibrated HMM regime measure, `HMM_REGIME_CALIBRATION_ENABLED`,
default off). Branch `hmm-raw-pbull-snapshot`.

## Problem

With the flag on, `MacroEngine.compute_hmm_risk_on_probability` returns the calibrated value as
`risk_on_probability` and keeps the raw one as `raw_risk_on_probability` plus `calibrated_as_of`.
Only `risk_on_probability` reached `MacroEconomicDTO`, so `state_snapshot.json` showed only the
calibrated value (the raw one lived only in `OUTPUT_DIR/hmm_regime_calibration.json`), and the
DTO's `hmm_data_as_of` stayed on the SPY last-bar date.

## Change

- `macro_engine.hmm_calibration_dto_kwargs(hmm_result, *, calibration_enabled)` — `{}` with the
  flag off; with it on, `hmm_calibration_enabled=True`, `hmm_raw_risk_on_probability` (None when
  there was no reading, never 0.0) and `hmm_data_as_of=calibrated_as_of` (None when unknown).
- `MacroEconomicDTO` gains `hmm_raw_risk_on_probability` and `hmm_calibration_enabled`
  (reporting-only; nothing sizes or gates on them).
- Both DTO builders use the helper: `pipeline/production_steps.py::MacroStep` and
  `pipeline/advisory_inputs.py::build_macro_dto` (where the helper's date replaces the SPY bar).
- `StateSnapshotStep` passes the raw value and date to `main_orchestrator._write_state_snapshot`
  only when the DTO says the flag was on; the writer adds top-level `hmm_raw_risk_on_probability`
  and `hmm_data_as_of` only then. Flag off: no new kwargs, no new keys.

## Ownership check

The coordinating session's notes said `pipeline/production_steps.py` belonged to the
forecasting/data session that week. No open PR touched it (`gh pr list` empty) and that session's
work (#1232) had merged, so this PR edits it.

## Verification

- `tests/test_hmm_calibration_raw_pbull_snapshot.py` (21 tests): helper, DTO, MacroStep,
  StateSnapshotStep, writer (flag-off content identical, flag-on keys, null not 0.0, NaN -> null),
  `build_macro_dto` (flag-off SPY date, flag-on calibrated date, unknown when no reading).
- Related suites: snapshot parity, macro step, advisory inputs, calibration, input coverage,
  regime explainer, agentic preflight regime check — 310 passed.
- `make local-ci` (`PYTEST_XDIST_AUTO_NUM_WORKERS=3`): table in the PR.

## Docs

`docs/signals/regime_multiplier.md`, `docs/architecture/signal-engines.md`,
`docs/regime_model_tuning_guide.md` (two disclosed limits rewritten),
`docs/architecture/testing.md`, `.claude/regime_adaptive_operator_flip_note.md`.
