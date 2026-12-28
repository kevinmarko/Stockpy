# Meta-labelers: train on features the live row has, and refuse models that don't

## Context

A meta-labeler answers "is this signal's bet likely to win?" and can zero a position. It has 5 inputs.
PR 1820 made one of them (`primary_score`) the live number. The other four (`momentum`,
`realized_vol_20d`, `dist_sma_50`, `vol_ewma`) don't exist in the live row, so
`MetaLabeler._prepare_X` would feed the model 0.0 for each: a tree trained on "20-day vol is about 1.5%"
would always see "vol is 0". And nothing stops such a model going live, because
`bootstrap_meta_registry` checks features only on backfill models.

No live score changes today (every meta-labeler is `deployable: false`). This must be right before any
retrain. **No retraining, no `ml/registry.yaml` change, no new setting, no default changed.**

Base: `main`. (PR 1820 was open when this plan was written and merged before the build started.)

## Recommended approach: train on columns the live row already has

| Old training feature | New (live column) | Live definition |
|---|---|---|
| `momentum` (63-day return) | `ROC_6M` | `Close[t-1]/Close[t-127] - 1` |
| `dist_sma_50` | `ROC_20` | `Close[t-1]/Close[t-21] - 1` |
| `realized_vol_20d` | `Vol_20` | 20-day std of simple returns, annualized |
| `vol_ewma` (span 50) | `Vol_50` | 50-day std of simple returns, annualized |
| `primary_score` | unchanged | the live score (PR 1820) |

**Why this and not adding the four to the live row:** adding them touches `build_signal_row`,
`evaluate_security`, `_build_scoring_inputs`, the advisory path and the whitelist, all of it live
scoring plumbing, to carry columns that nearly duplicate ones already there.

**Why these four columns:** both live routes (per-ticker `build_signal_row` and the vectorized
`_build_scoring_inputs`) carry them and leave them NaN when unmeasured. They are scale-free, need only
closes (all the training panel has), and look back at most 128 bars, while a scored event always has
at least 254. Left out: `SMA_*`/`MACD`/`Close` are in dollars, so they identify the stock rather than
its state; `RSI_*` gets a made-up 50 when missing; `Vol_Ratio` needs volume; `GARCH_Vol` and
`ROC_12M` are already inside `primary_score`.

**The trade-off:** `ROC_6M` and `ROC_20` are stand-ins, not the same quantities as the old features.
Saved metrics (DSR 0.07 for time-series momentum) say nothing about the new set until a retrain.

## Changes

1. **`processing_engine.py`**: move the `Vol_20`, `Vol_50`, `ROC_5`, `ROC_20` formulas, unchanged, out of
   `calculate_technical_metrics` into one small function that both live and training call. Same numbers
   live. `ROC_6M` already comes from the reusable `calculate_momentum_metrics`.
2. **`scripts/train_meta_labelers.py`** (`_events_features_labels_for_symbol`): build X from those two
   functions, with the names in one constant. Drop `momentum_lookback`. The EWMA vol used for event
   sampling and barriers stays: it is not a feature.
3. **`ml/meta_bootstrap.py`**:
   - Run `check_feature_compatibility` on the primary meta-labelers, after the deployable check. An
     incompatible one is logged, not registered, and unregistered if an earlier cycle had it. A
     compatible, deployable backfill model may still take its place, as when the primary isn't deployable.
   - A model with an empty or missing feature list now counts as incompatible. Today it passes.
4. **Existing tests** that register primary labelers with invented feature names (`f_afml`, `real`) or none
   get real live column names. They pass today only because of the gap.

## Tests, written first and seen failing

Extend `tests/test_meta_labeler_primary_score_parity.py` (same pattern: rebuild live from the bars served
on the event date):
- All 5 trained features equal the live row's, for both signals, through both live routes.
- Every training feature is in `LIVE_ROW_FEATURE_WHITELIST` and in the vectorized frame.
- `MetaLabeler._prepare_X` on a live row returns the trained values, with nothing filled by 0.0.
- The existing perturbation test covers the new columns (it compares all of X bit for bit). I'll add a
  deliberate lookahead to confirm it goes red. A perturbation test also goes on the shared function.

In the bootstrap tests:
- `deployable: true` with the features of the currently saved models: refused, with a warning.
- One bad feature among good ones, an empty list, a missing list: refused.
- Registered earlier, now incompatible: unregistered.
- Compatible: still registered.

## `GARCH_Vol` in `ml/forecast_backfill.py`: checked, reported, not changed

**Yes, it is mismatched.** Training uses an EWMA (`alpha=0.06`, lagged one bar,
`ml/forecast_backfill.py:476-478`); live uses the GJR-GARCH day-ahead forecast. The names match, so
`check_feature_compatibility` can't see it. On 4 simulated series (100 dates) the correlation was 0.84 and
15% of dates differed by more than 20%; real prices were not tested. It also feeds the backfill's own
time-series momentum score. Second finding there: backfill `RSI_14`/`RSI_2` average with a simple mean,
live uses Wilder smoothing. The backfill bridge is off by default. I'll document both as a follow-up.

## Documentation

- `docs/architecture/ml-and-reports.md`: remove fixed items 1-3 from "Still mismatched", describe the new
  features, add the two backfill findings. Extend the partial-bar item: `Vol_20`/`Vol_50` include today's
  bar, so a cycle before the close sees a partial one.
- Comments and docstrings in the touched files. No CLAUDE.md change.
- `.claude/meta_labeler_live_features_{implementation_plan,task,walkthrough}.md`.
- Regenerate the settings census/liveness docs if line numbers move.

## Verification and delivery

1. Red, then green: the parity file, `test_train_meta_labelers.py`, both bootstrap test files,
   `test_meta_labeling.py`, `test_maths_review_training_2026_12.py`, `test_retrain_models.py`,
   `test_forecast_backfill*.py`, and the `processing_engine` tests.
2. Old vs new `calculate_technical_metrics` output compared bit for bit on the same bars.
3. Two independent reviews of the diff (your standing rule): Sonnet for a first pass, Opus for lookahead
   and parity. Every finding fixed or shown wrong.
4. `make local-ci ARGS="--profile quick"`, results pasted in the PR.
5. Push `goteamgo/nice-franklin-99sxl5` and open a PR against `main`.
