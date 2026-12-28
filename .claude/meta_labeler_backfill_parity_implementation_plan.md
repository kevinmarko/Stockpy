# Meta-labelers: no invented inputs live, and same formulas in the backfill trainer

> **Narrowed before merge.** PR 1826 landed the missing-input half of this plan first (`predict_proba`/`fit`, both
> aggregator paths, `RSI_14`). This branch was rebased onto it and keeps its code; what it adds is in
> `meta_labeler_backfill_parity_walkthrough.md`.

## Context

A meta-labeler answers "is this signal's bet likely to win?". Below 0.4 it zeroes the position. Two
mismatches documented in `docs/architecture/ml-and-reports.md` must go before anyone retrains:

1. **Missing inputs become real-looking numbers.** `MetaLabeler._prepare_X` turns NaN into 0, so "volatility
   unknown" reads as "volatility zero". A missing RSI is 50 on the batch path and 0 on the advisory path. A
   signal with no data scores 0, a value training always drops.
2. **`ml/forecast_backfill.py` uses other formulas under the same names.** Measured on simulated prices, 13
   features against live: 11 match to 1e-9 or better; `RSI_14` is up to 14 points off, `RSI_2` up to 37.
   `GARCH_Vol` (EWMA in training, GJR-GARCH live) was already known to differ.

No live score or size changes today: every meta-labeler is `deployable: false` and the backfill bridge is off.
**No retraining, no `ml/registry.yaml` change, no new setting, no default changed.**

## Two behaviours to approve

**A. What happens when an input is missing (once a model is live)**

| Case | Result | Why |
|---|---|---|
| The signal made no bet (score 0 or unmeasured) | Model not asked; neutral 1.0 | Nothing to judge. Training drops these too. A young stock isn't blocked by a momentum model that has no view on it |
| The signal made a bet, but a model input is missing | NaN, so new entries are sized at 0 | Your 2026-11 rule for a registered model with no usable probability |

Side effect: one missing close in the yfinance fallback leaves `Vol_50` unmeasured for 50 sessions, so that
name gets no new entries until it clears. FMP bars skip null prices, so this should be rare.

**B. Drop `GARCH_Vol` from the backfill models' inputs, rather than compute it exactly.** An exact refit took
43 ms per stock per day here: about 6 hours for 500 names over 4 years, against the job's 90-minute limit.
`Vol_20` and `Vol_50` stay and match live exactly. Cost: those models lose the GARCH view of volatility.

## Changes

**1. Missing stays missing**
- `ml/meta_labeling.py`: `predict_proba` returns NaN for any row with a missing or non-finite trained feature
  and scores the rest. `predict_proba_scalar`/`get_proba` pass NaN on. `predict` returns NaN for those rows
  too. `fit` drops rows with any missing feature instead of filling 0.
- `signals/aggregator.py`, both `aggregate` and `aggregate_vectorized`: ask the model only where the score is
  finite and non-zero; otherwise 1.0. The existing NaN handling and warning line do the rest.
- RSI: `RSI`/`RSI_14`/`RSI_2` stay NaN when unmeasured in `pipeline/production_steps.py::_build_scoring_inputs`,
  `engine/advisory.py::security_inputs_from_technicals` and `processing_engine.py`. The 50 fill existed only
  because the model turned NaN into 0. Scores don't change: both RSI modules give 0 for 50 and for NaN. The
  output does say "not reported", and those placeholder rows leave the per-module score history.
- `SMA_5` keeps its price fill (the RSI(2) guard needs it). When it is missing, `Vol_20` is too, so the model
  is still not asked. A test pins this.

**2. Backfill trainer**
- `RSI_14` and `RSI_2` use the live `ta.rsi` (Wilder). This also corrects the RSI(2) signal it trains on.
- `GARCH_Vol` leaves `meta_label_features` in `timeseries_momentum`, `cross_sectional_momentum` and
  `sector_quality_rank`. The EWMA column stays only as an input to the momentum signal, where just its sign is
  used and volatility can't change the sign.
- **Old backfill models can't slip through.** The compatibility check sees names only, so a model trained on the
  old RSI would pass. `MetaLabeler.from_fitted` stamps a feature-definition version, and the bootstrap's
  backfill loop refuses (and revokes) a model without the current one.

## Tests, written first and seen failing

- **Model:** NaN, infinite or absent feature gives NaN, and other rows in the batch are unchanged; `fit` ignores
  incomplete rows.
- **Aggregator, both paths agree:** no bet gives 1.0 and the model is never called; bet plus gap gives a NaN
  composite; `size_position` turns that into 0; complete rows give the same number as before.
- **Live rows:** short history and an interior missing close, through batch, per-ticker and advisory routes: no
  model input is an invented number. Final scores are identical with the RSI fill at 50 and at NaN.
- **Backfill parity:** every feature declared by every eligible signal equals the live row, to 1e-6. This
  catches a future same-name mismatch, including `GARCH_Vol` being added back.
- **Lookahead:** change future prices, past backfill features stay bit-identical.
- **Bootstrap:** an unstamped backfill model marked `deployable: true` is refused and revoked.
- Existing tests that pin the 0 or 50 fill are updated, each listed in the PR.

## Documentation

- `docs/architecture/ml-and-reports.md`: remove fixed items from "Still mismatched"; state rules A and B. Still
  listed: backfill parity holds only at the default window settings.
- `docs/architecture/signal-engines.md`, `docs/signals/{timeseries_momentum,cross_sectional_momentum,sector_quality_rank,rsi2_mean_reversion}.md`
  where they mention the fills or features; comments and docstrings in touched files. No CLAUDE.md change.
- `.claude/meta_labeler_backfill_parity_{implementation_plan,task,walkthrough}.md`.
- Regenerate the settings census and liveness docs.

## Verification and delivery

1. Before and after on the same bars: final scores and sizes identical with no model registered.
2. Targeted tests for every touched module, then `make local-ci ARGS="--profile quick"`, results in the PR.
3. Two independent reviews (your standing rule): Sonnet for a first pass, Opus for sizing and parity. Every
   finding fixed or shown wrong.
4. Before pushing and again before merging: check for another session's overlapping PR, as happened with 1823.
5. Push `goteamgo/nice-franklin-99sxl5` (restarted from current main) and open a new PR. I'll merge it myself
   once everything is green, per CLAUDE.md, unless you say otherwise.
