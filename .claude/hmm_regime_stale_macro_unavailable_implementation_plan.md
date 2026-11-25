# HMM regime: stale macro history -> unavailable — implementation plan

**Approval:** operator explicitly approved this real-money change on 2026-11-25
("Fix the stale HMM one"), relayed by the coordinating session's brief. That
brief is the approved plan; this file records it per CLAUDE.md rule 6.

## §0 Dependency check
- `data_engine.FRED_MAX_OBSERVATION_AGE_DAYS` (VIXCLS/T10Y2Y/BAMLH0A0HYM2 = 10) exists; reused, no new threshold.
- `shared.market_hours.et_session_date` exists (used by `drop_partial_session_row`).
- `MacroEngine._calibration_unavailable` is the function's unavailable helper (returns None, writes the sidecar when calibration is on).
- Downstream None handling already exists: risk gate skip (#1414), NaN multiplier -> size 0 (#1371, `size_position`), preflight `REGIME_UNAVAILABLE`, paper probe `regime_multiplier_not_positive`.
- No new dependencies, settings or env vars.

## Scope
1. `macro_engine.py`: `hmm_macro_history_staleness()`; gate in `compute_hmm_risk_on_probability` on `fit_features` (covers raw + calibrated + ensemble members, which share the macro frame) returning `_unavailable("macro_history_stale", detail=...)`; `_calibration_unavailable` gains optional `detail`.
2. Tests: `tests/test_macro_engine_hmm_stale_macro.py` (perturbation, boundary, weekend/holiday, calibrated, bit-identical fresh, downstream chain).
3. Docs: `docs/known_issues/hmm_regime_stale_macro_history_2026_11.md` + README row; `docs/architecture/signal-engines.md`, `docs/architecture/testing.md`; sweep findings row O1 marked fixed. CLAUDE.md/AGENTS.md: no rule or command changed, so not touched.

Out of scope: risk-gate skip behaviour (operator decision), any sizing change (none was needed: no NaN size, no crash found).

## AGENT HANDOFF NOTES
- Draft PR only; the coordinating session reviews and merges.
