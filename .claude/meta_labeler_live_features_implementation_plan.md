# Meta-labelers: train on features the live row really has

## Context

PR 1820 made `primary_score` the same number in training and live. The other four training features
(`momentum`, `realized_vol_20d`, `dist_sma_50`, `vol_ewma`) are not columns of the live row at all.
Live, `MetaLabeler._prepare_X` would silently fill each with 0.0, so a model would be judged in
training on inputs it never sees in production.

Nothing would stop that model either. `bootstrap_meta_registry` runs `check_feature_compatibility`
on backfill models only, not on these two. Today it is harmless because both are
`deployable: false`; it stops being harmless the day one passes the gate.

Outcome: every training feature is a live column computed by the same code, and a model with any
other feature can neither be saved nor registered. No retrain, `ml/registry.yaml` untouched, no live
score changes, no setting added.

## 1. New feature set

| Training today | Replaced by (live column) | Live formula |
|---|---|---|
| `momentum` (63-day, not lagged) | `ROC_20` and `ROC_6M` | 20- and 126-day return, lagged one bar |
| `realized_vol_20d` (log returns, daily) | `Vol_20` | 20-day std of simple returns, annualized |
| `vol_ewma` | `Vol_50` | same over 50 days |
| `dist_sma_50` | `RSI_14` | 0-100 measure of how stretched the price is |
| `primary_score` | unchanged | done in PR 1820 |

**Why switch training rather than add the old four to the live row:** these columns already flow
through both live paths and are tested, so the live pipeline gains no new inputs.

**Why not the modules' whole `meta_label_features` list:** `Close`, `SMA_*` and `MACD` are in
dollars, so one model across 25 names would learn which stock it is looking at. `Vol_Ratio` needs
volume the panel does not hold, and is distorted live by a partial day. `GARCH_Vol` is already inside
the time-series score and would add minutes of fitting to the cross-sectional run.

These replacements are close in meaning, not identical, so the first retrain is a new model. I make
no claim that it will score better.

## 2. One formula, not two copies

- `processing_engine.py`: move the existing `RSI`, `Vol_20`, `Vol_50`, `ROC_5` and `ROC_20` lines out
  of `calculate_technical_metrics` into a module-level `close_only_indicators(close)`, and call it
  there. Pure move: live values must stay bit-identical.
- `scripts/train_meta_labelers.py::_events_features_labels_for_symbol`: build features from that
  helper plus `calculate_momentum_metrics` (for `ROC_6M`). Drop `momentum_lookback` and the four old
  features; fix the docstring.
- An event is trained on only when its primary score is measured, which needs at least 254 served
  bars. All five indicators are measured by then, so live's fill values for missing inputs never
  enter training.

## 3. Refuse incompatible models, fail closed

- `ml/meta_bootstrap.py`: run `check_feature_compatibility` in the first loop too, after the
  deployable check. An incompatible model is logged and not registered, and an earlier registration
  is revoked, as for backfill models.
- `check_feature_compatibility([])` returns incompatible: a model that does not say what it was
  trained on cannot be checked.
- `train_signal` runs the same check before fitting and refuses to fit, save or write the registry,
  as the backfill bridge already does.

## Tests (written first, seen failing)

- **Parity** (new `tests/test_meta_labeler_feature_parity.py`): at several event dates, for both
  signals, the training row equals the row from live code on bars truncated at that date
  (`calculate_technical_metrics` → `_build_scoring_inputs`). A second check covers the
  per-ticker path (`build_signal_row`).
- **Every training column is live:** in the whitelist and in the `_build_scoring_inputs` frame.
- **No lookahead:** the existing perturbation test covers the new columns; also perturb
  `close_only_indicators` directly.
- **Pure move:** `calculate_technical_metrics` output compared with values computed by the old
  inline formulas, exact equality.
- **Gate:** a `deployable: true` model using `momentum` is not registered and an earlier registration
  is revoked; empty feature names are refused; the trainer refuses before writing anything.

## Reported, not fixed

- `ml/forecast_backfill.py:477` trains `GARCH_Vol` on an EWMA estimate while live passes the
  GJR-GARCH fit. The compatibility check compares names, so it cannot see this. The bridge that would
  use those models is off by default.
- Still open from PR 1820: live ranks a wider universe; `RISK_FREE_RATE` is today's value on all
  history; live passes 0.0 for an unmeasured score; training uses completed bars while live may see a
  partial one. That last one now applies to `RSI_14`, `Vol_20` and `Vol_50` too.

## Documentation

`docs/architecture/ml-and-reports.md`: rewrite the "Still mismatched" list and add the feature table
and the gate. Update the whitelist comment in `ml/meta_bootstrap.py`. No CLAUDE.md change.
Plan, task and walkthrough go to `.claude/meta_labeler_live_features_*.md`. Regenerate the settings
docs with their `--write` scripts.

## Verification and delivery

1. New tests red, then green. Also `test_train_meta_labelers.py`,
   `test_meta_labeler_primary_score_parity.py`, `test_audit_group_d_meta_bootstrap_unregister.py`,
   `test_meta_labeling.py`, `test_forecast_backfill.py` and the processing-engine tests.
2. Two independent reviews (your standing rule): Sonnet for the general pass, Opus for parity and
   lookahead. Every finding fixed or shown wrong.
3. `/verify` before the commit, then `make local-ci ARGS="--profile quick"`, results in the PR.
4. Push `goteamgo/vigilant-fermi-dpwyqq` (already restarted from merged main) and open a new PR.
   I will ask before merging. No retraining.
