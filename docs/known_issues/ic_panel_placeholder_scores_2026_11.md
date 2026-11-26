# IC panel ranked missing-input placeholder scores as real scores (2026-11)

**Status: Fixed in code (2026-11-25, `ic-panel-skip-placeholder-scores` #1433; the six points modules
in `ic-panel-mark-points-modules-missing`); live after the next daemon restart. Rows already in `signal_module_scores_daily` are not rewritten.**
Source: improvement backlog 2026-11 items A2 + A3; signals bug sweep 2026-11 findings O1 / P7.

## What happened

When a signal module's input is missing, many modules return a finite neutral `score=0.0`. That is
the intended scoring behaviour: the aggregator adds `0.0 × weight`, which moves nothing.
`lgbm_ranker` does the same through its 0.5 rank fallback (`2 × (0.5 − 0.5) = 0.0`), and that
fallback is the shipped default while the model is non-deployable.

`pipeline/production_steps.py::_module_score_rows` writes every **finite** per-module score into
`signal_module_scores_daily`. `signals/dynamic_weights.py::_rank_ic_rows` then ranks each day's cross
section against forward returns. A placeholder 0.0 is finite, so it was written and ranked like a
measured score: a block of names tied at 0.0 that have nothing to do with the module's view.
The signals sweep reported a probe in which this pulled one module's live IC from **0.276 to 0.210**.
That figure is the sweep's measurement on the operator's data; it was not re-measured here (this
cloud container has no live DB).

The same rows feed the module paper sleeves (`ModuleSleeveStep` ranks the top-K names per module), so
a placeholder 0.0 could also outrank a real negative score there.

## Why the obvious fix was wrong

"Skip `confidence == 0.0`" is not a safe marker. In `cross_sectional_momentum`, `multifactor` and
`sector_quality_rank`, confidence is `|score|`, so a **real** median rank (score exactly 0.0) also has
confidence 0.0. Dropping it would bias the IC the other way. Each module has to answer from its own
missing-input branch.

## Fix

`SignalModule.is_missing_input(ticker, output) -> bool` (`signals/base.py`; default `False`: no known
marker, keep the row). `_module_score_rows` drops an output whose module answers `True`; if the hook
raises, the row is dropped too and a warning is logged (never record a value we can't vouch for).
The cycle never fails (CONSTRAINT #6).

| Module | Marker its missing-input branch already set |
|--------|----------------------------------------------|
| `macro_regime` | confidence 0.0 (only the no-macro branch emits it) |
| `timeseries_momentum` | confidence 0.0 (missing `ROC_12M`/`GARCH_Vol`; a measured row's confidence is its vol scalar, > 0) |
| `rsi2_mean_reversion` | confidence 0.0 (NaN inputs; every measured row is 1.0) |
| `cross_sectional_momentum`, `sector_quality_rank` | reason prefix `WARNING: … rank unavailable for` |
| `multifactor` | reason strings of its three no-score branches (unavailable, microcap-excluded, NaN composite) |
| `graham_value` | `UNAVAILABLE_EXPLANATION` (EPS/book not reported) |
| `dividend_quality` | `YIELD_NOT_REPORTED_EXPLANATION`, `UNKNOWN_SUSTAINABILITY_EXPLANATION` (a measured 0% yield stays) |
| `forecast_alignment` | `NO_USABLE_FORECAST_EXPLANATION` (missing or fallback forecast) |
| `lgbm_ranker` | none in the output. New narrow marker: `pre_compute` records the tickers a deployable model actually predicted (finite rank); every other ticker is the 0.5 fallback |
| `news_catalyst` | none in the output. Re-reads the same per-cycle state `compute()` uses (shared helper `_measured_inputs`): neither a real headline score nor a social reading |

No score, confidence or explanation text changes. The reason strings were moved into module
constants that produce the same bytes, so the check and the text can't drift apart.

## What stays the same

- **Final scores are bit-identical.** Scoring never calls the hook.
  `tests/test_ic_panel_placeholder_scores.py::test_final_scores_never_depend_on_the_hook` scores a
  fixture universe with every module's hook replaced by one that raises. The run succeeds, and every
  final score and per-module output is identical to the normal run. A fingerprint of
  `aggregate_vectorized`'s full output on that fixture was also identical before and after the
  change (sha256 `445d30cc…`).
- While `DYNAMIC_SIGNAL_WEIGHTS_MODE` is `shadow` (its default), the learned multipliers are recorded
  but not applied, so live scores don't move. In `on` they would.

## What changes

- From the next cycle, the panel holds fewer rows, and the dynamic-weight multipliers learned from it
  change. That is the point of the fix. A day whose cross section falls below
  `MIN_CROSS_SECTION` after placeholders are dropped gets no IC that day (an honest gap, already
  handled by `_rank_ic_rows`).
- The module paper sleeves no longer rank placeholder names. This is a paper-only behaviour change:
  the sleeves never count toward the freeze or Kelly.

## Follow-up: the six threshold "points" modules (2026-11-25, branch `ic-panel-mark-points-modules-missing`)

These modules score threshold "points", where 0 also means "no condition met": `macd_momentum`,
`aroon_trend`, `rsi_extremes`, `relative_strength`, `sortino_drawdown`, `edge_garch`. With a
missing input they returned 0.0, confidence 1.0 and an empty explanation, byte-identical to a
measured value that meets no threshold, so nothing in the output could mark them.

They now disclose it, as `graham_value` and `dividend_quality` already did: a `0pts: … not reported`
line (a module constant) on both scoring paths, emitted only when **no** input was measured, and
`is_missing_input` compares against it.

| Module | Disclosed when |
|--------|----------------|
| `rsi_extremes` | RSI missing (a measured RSI between 30 and 70 stays a silent, real 0.0) |
| `relative_strength` | RS vs SPY missing |
| `macd_momentum` | no Aroon Oscillator (MACD is gated on it), or a missing MACD line/signal |
| `aroon_trend` | neither the oscillator nor the trend-strength fallback |
| `sortino_drawdown` | neither Sortino nor max drawdown (one measured is a real partial reading) |
| `edge_garch` | neither a usable edge ratio (NaN or <= 0, the module's own test) nor GARCH vol |

- **Scores are unchanged.** A scores-only fingerprint (final score plus every module's score and
  confidence) on a fixture universe with fully-missing, partial and measured rows was `39910b48…`
  on `main` and on the branch. The explanation text is the one visible change: an affected
  ticker's score log gains one `0pts: … not reported` line per module.
- `sortino_drawdown`'s vectorized path read an **absent** column as `0.0` (a fabricated value,
  CONSTRAINT #4). It now reads NaN. Score-identical, because 0.0 fails both of its thresholds,
  the same argument `edge_garch` used in 2026-11.
- `graham_value` (positive Graham number, no price) and `forecast_alignment` (no usable price, NaN or
  0) are marked too, the same way: `PRICE_UNAVAILABLE_EXPLANATION` / `NO_USABLE_PRICE_EXPLANATION`.
  `forecast_alignment`'s vectorized path also read absent price columns as a fabricated 0.0; now NaN
  (score-identical). A scores-only fingerprint over NaN-price, zero-price and absent-column frames was
  `c4e0068c…` before and after.
- Every module whose missing input used to score a silent 0.0 is now marked.

## Tests

`tests/test_ic_panel_placeholder_scores.py`. First PR: 15 tests, all 15 failed on untouched `main`
and passed with the fix. Follow-up: 16 more (31 in all); on the follow-up's base `main` the 13 that
check a points-module placeholder fail and the 3 "partial input is kept" guards pass (the default
hook keeps every row); with the follow-up all 31 pass. Price follow-up: 5 more (36 in all); on the
previous commit the 4 price-placeholder tests fail and the guard for Graham's existing branches passes;
with the change all 36 pass. For each module, the test checks that the placeholder is flagged and that a real 0.0 is
not. It also checks that the panel write keeps a real median-rank 0.0 and drops the placeholders,
that a raising hook drops only its row, and the bit-identity property above.
