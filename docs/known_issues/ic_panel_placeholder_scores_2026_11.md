# IC panel ranked missing-input placeholder scores as real scores (2026-11)

**Status: Fixed in code (2026-11-25, branch `ic-panel-skip-placeholder-scores`); live after the next
daemon restart. Rows already in `signal_module_scores_daily` are not rewritten.**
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

## Not covered (residual, disclosed)

These modules score threshold "points", where 0 also means "no condition met". With a missing input
they also return 0.0 with confidence 1.0, but their output carries no marker that tells the two
cases apart: `macd_momentum`, `aroon_trend`, `rsi_extremes`, `relative_strength`, `sortino_drawdown`,
`edge_garch`. The same goes for two edge branches: `graham_value` with a NaN price, and
`forecast_alignment` with a NaN current price. Marking them would mean new explanation text, which
shows up in the advisory's score log. That is left for a follow-up. Their rows are kept, as before.

## Tests

`tests/test_ic_panel_placeholder_scores.py` (15 tests). On untouched `main` all 15 fail; with the fix
all 15 pass. For each module, the test checks that the placeholder is flagged and that a real 0.0 is
not. It also checks that the panel write keeps a real median-rank 0.0 and drops the placeholders,
that a raising hook drops only its row, and the bit-identity property above.
