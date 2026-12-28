# Meta-labeler `primary_score`: train on the number the live pipeline passes

## Context

A meta-labeler answers "is the primary signal's bet likely to win?". One of its inputs is how strong
the bet is (`primary_score`). Live, the aggregator passes the module's real score
(`signals/aggregator.py:728`, `:954`). Training (`scripts/train_meta_labelers.py`) stores a different
number, so any split a tree learns on that feature means something else live (train/serve skew).

| Signal | Training today | Live |
|---|---|---|
| time-series momentum | `close.pct_change(252)`, including today's bar | `sign(ROC_12M - rf) * min(1, .10/GARCH) * tanh(3*abs(ROC_12M))`, ROC lagged one bar (`shift(1)/shift(253)`) |
| cross-sectional momentum | `rank(pct=True) - 0.5` | `2 * (unit_rank - 0.5)`, `unit_rank = (rank-1)/(N-1)`; names under 275 bars excluded |

The direction differs too, not only the scale: a 12-month return between 0 and the risk-free rate is
long in training and short live, and `rank/N - 0.5` is biased upward. So trained sides, barriers and
labels will change for those events, which is correct.

No model is retrained and `ml/registry.yaml` is untouched. Every meta-labeler is `deployable: false`,
so no live score changes.

## Approach (`scripts/train_meta_labelers.py`)

1. Pull event sampling out of `_events_features_labels_for_symbol` into `_sample_event_dates(close)`
   (same threshold and rules), so scores can be computed at event dates only.
2. `_build_primary_signal_series` calls the registered signal modules:
   - **Time-series:** `ProcessingEngine.calculate_momentum_metrics` for ROC_12M;
     `GarchVolatilityEstimator.estimate_gjr_garch_volatility` for GARCH_Vol, refitted at each event
     date on only the bars live would have had then (`data.bars_window.serving_lookback_days()`
     calendar days ending at that date); then `TimeSeriesMomentumSignal.compute_vectorized`.
   - **Cross-sectional:** 12-1m return with the live 275-bar floor (`XSEC_REQUIRED_BARS`), then
     `xsec_unit_ranks_wide` and `CrossSectionalMomentumSignal.compute_batch_xsec`.
   - **Unmeasured is NaN**, decided by the module's own `is_missing_input`, never its 0.0 placeholder.
     Such events are left out of training (existing `dropna`), and one log line per run gives the count.
   - An unknown `signal_id` raises instead of silently training the time-series definition.
3. Correct the docstrings that say only the sign matters.

**Why refit GARCH instead of using the repo's EWMA proxy:** the goal is the same number, and an EWMA
is a different estimator. Measured cost is about 23 ms per fit and 460 fits per name over 10 years,
so about 4-5 minutes for 25 names, once per monthly run. No new setting.

## Tests (written first, seen failing)

New `tests/test_meta_labeler_primary_score_parity.py`:
- Time-series: the trained `primary_score` at several event dates equals `compute()` on a row built by
  the live code from bars truncated at that date.
- Cross-sectional: equals `_compute_xsec_momentum` + `pre_compute()` + `compute()` on truncated bars,
  including a name under 275 bars.
- A return between 0 and the risk-free rate trains as a short, as it scores live.
- GARCH unmeasurable gives NaN and the event is not trained on.
- Perturbation, both signals: rewrite prices after a cut; events and all features up to it stay
  bit-identical.

Existing wiring tests in `tests/test_train_meta_labelers.py` do not assert volatility values; they get a
fast stand-in for the GARCH fit so the suite does not slow down. The parity file uses the real fit.

## Other training features vs the live row (reported, not changed)

- `momentum`, `realized_vol_20d`, `dist_sma_50` and `vol_ewma` do not exist in the live row
  (`LIVE_ROW_FEATURE_WHITELIST`). `MetaLabeler._prepare_X` would fill them with 0.0, so 4 of 5 inputs
  would be constants live.
- `bootstrap_meta_registry` runs `check_feature_compatibility` only for backfill models, not these.
  Harmless while `deployable: false`, but nothing would stop it on the day a model passes the gate.
- One-bar shift: live `ROC_*` are lagged one bar; training `momentum` (63 days) is not.
- Live ranks over the whole cycle universe, training over 25 names. Same formula, different N.
- `RISK_FREE_RATE` is today's setting applied to all history, in the module itself.
- Live passes 0.0 for an unmeasured score; training drops those events.

**Follow-up for you to decide:** fix the first two before any retrain. It changes the feature set, so it
is outside this request.

## Documentation

`docs/architecture/ml-and-reports.md`: new bullet (formula, point-in-time GARCH, NaN rule, open
mismatches, and that existing pickles/metrics predate this until retrained). No CLAUDE.md change.
Plan, task and walkthrough go to `.claude/meta_labeler_primary_score_parity_*.md`.

## Verification and delivery

1. Parity file red, then green; `tests/test_train_meta_labelers.py`,
   `test_maths_review_training_2026_12.py`, `test_retrain_models.py`, `test_meta_labeling.py`,
   `test_meta_labeler_uplift.py`; regenerate generated docs if they go stale.
2. Two independent reviews of the diff (your standing rule), Sonnet for the first pass and Opus for
   lookahead and parity; every finding fixed or shown wrong.
3. `make local-ci ARGS="--profile quick"`, results pasted in the PR.
4. Push `goteamgo/vigilant-fermi-dpwyqq` and open the PR. No retraining.
