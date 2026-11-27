# Signals sweep operator decisions: walkthrough (2026-11-26)

## What changed
- `signals/multifactor.py`: `_zscore_stats` / `_apply_zscore` (same arithmetic as the old `_zscore_winsorize`, which now wraps them). `MultifactorSignal.pre_compute`: z-score population = known-cap, non-microcap names; no-cap names are z-scored against that population's mean/std for Value/Quality/LowVol, `Size_Z` NaN, composite = mean of available factors. `compute()`: the unknown-cap neutral branch is gone; the explanation gets "size factor unavailable ..." and `Size=n/a`. `is_missing_input` no longer flags them.
- `signals/aggregator.py::aggregate_vectorized`: hard gate only over modules with a registered labeler (`registered_mlp_names`), matching `aggregate()`.
- `signals/sentiment_index.py`: module docstring only.

## Evidence
- Bit-identical for names with a cap: 40-name fixture, 33 known-cap non-microcap names (two with a NaN `book_to_market`): sha256 of every factor Z, score and explanation is `fdb80b7c...` on origin/main code and on this branch (pinned in `test_names_with_a_market_cap_are_bit_identical_to_before`).
- No-cap names changing score: 6 of 6 in the fixture (0.0 -> 0.008, 0.042, 0.385, 0.370, 0.087, 0.501).
- New tests: 13; 4 fail on origin/main's three source files (no-cap scoring, composite mean, P5 placeholder gate, sentiment docstring), 9 pass on both (they pin what must not change).
- Required suites: 627 passed. `local_ci.py --profile quick`: lint, webapp-typecheck, webapp-test, webapp-build, bandit PASS; ml-audit / ml-lookahead SKIPPED (no watched path changed).
- Validation: `signal_replay_balanced_blend` / replay panel can change; `multifactor_lowvol_size` cannot. Not re-run.

## Defaults changed (paper behaviour)
No-cap names now contribute a multifactor score (weight 15.0 points scale) to paper scores.
