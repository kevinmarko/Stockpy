# hmm-temperature-back-to-20 — walkthrough

## Why
`HMM_CALIBRATION_TEMPERATURE` shipped at 64 (2026-11-23), chosen from a saturation study. The
11-23 ensemble re-run of `paper_rules_family` then passed the pre-registered calibration test at
`{T: 20, k: 1}`, so V3X (the variant matching the shipped paper-rules defaults) was validated at
T = 20. T = 64 is not in the grid and was never validated. The operator chose (2026-11-25) to run
the validated value; validating T = 64 is deferred.

## What changed
- `settings.py`: default 64.0 -> 20.0, description updated (same line count, so the census pin holds).
- `tests/test_paper_rules_replay.py`, `tests/test_hmm_regime_calibration.py`: the two default pins.
- `webapp/src/api/mock.ts`, `api/pilots_api.py`: mock tunable value/default and a comment.
- Docs: `docs/regime_model_tuning_guide.md` (settings table, "Temperature back to 20" section with
  the measured comparison, stale "never passed" line), `docs/signals/regime_multiplier.md`,
  `docs/architecture/signal-engines.md`, `docs/VALIDATION_STRATEGY_FIX_LOG.md` (new entry).

## Evidence (measured, read-only)
Six cached ensemble members of the 11-23 run copied from the Mac's `~/.stockpy_local/cache/pit_hmm`
(seeds 42/1/2 x windows 504/730, BAA10Y, floor 0.03, cells incl. T20_k1 and T64_k1), combined with
`build_pit_hmm_ensemble_series`'s own rule (its per-member builder stubbed to return the cached
frames). 5,368 readings 2005-06-24..2026-11-23: corr 0.992; saturated 5.9% (T20) vs 2.0% (T64);
risk-on < 0.20 on 27.8% vs 25.3%; crossings of 0.20 3.85 vs 3.94 per year.

Live check (read-only, Mac, 2026-11-25): no `.env` or runtime-flags override of the temperature,
so live = code default; sidecar recorded temperature 64.0. Live paper-rules store values
(entry cap 0, run-up 0.0) match no variant, so main_pipeline stays unvalidated as a whole.

## Defaults changed
`HMM_CALIBRATION_TEMPERATURE` 64.0 -> 20.0. This moves every consumer of the calibrated reading
(paper sizing multiplier, RISK ON->NEUTRAL downgrade, RECESSION agreement, the `hmm_regime` check,
the advisory path's bear-size cut used by the Robinhood queue). Rollback: set the store override to
64 (hot-reloaded, no restart).

## Verification
- Targeted: test_hmm_regime_calibration, test_paper_rules_replay, test_validation_owner,
  test_pilots_api_tunables, test_measure_settings_census, test_pit_hmm_regime: 486 passed, 1 skipped.
- `make local-ci`: table in the PR.
