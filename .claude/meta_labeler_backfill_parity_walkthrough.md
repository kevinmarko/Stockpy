# Meta-labelers: live formulas in the backfill trainer: walkthrough

Plan: `meta_labeler_backfill_parity_implementation_plan.md`. Builds on PR 1826 (missing inputs are unmeasured). No model
was retrained, `ml/registry.yaml` is untouched, no setting default changed.

## What was wrong

`ml/forecast_backfill.py` trained on different numbers from the ones live passes under the same names, and the
compatibility check compares names only.

| Feature | Training | Live | Now |
|---|---|---|---|
| `RSI_14`, `RSI_2` | simple rolling mean | Wilder (up to 14 and 37 points apart on simulated prices) | training uses Wilder |
| `GARCH_Vol` | EWMA | GJR-GARCH fit | not a model input |
| `Close`, `SMA_*`, `MACD*` | today's adjusted closes: after a later 10:1 split an old `SMA_200` reads 13.96 | 139.64 at the time | not a model input (it was a lookahead) |
| `Vol_Ratio` | full day, 1.28 | 0.14 with a tenth of the day traded | not a model input |

Left as inputs: `RSI_14`, `RSI_2`, `Vol_20`, `Vol_50`, `ROC_12M`, `ROC_6M`. The primary signals still read the columns
they always did. Price levels and `Vol_Ratio` were found in review and go beyond the approved plan.

## Also changed

- A missing `RSI_2`, and the RSI of a price that never moved, is NaN in the live row instead of 50 or 0. The `rsi` column
  that signals score on keeps PR 1826's 50 fill.
- `roc_5`, `roc_20`, `roc_6m`, `roc_12m`, `sma_200` and `rsi_2` are NaN, not 0.0 or 50.0, when a caller of
  `evaluate_security` omits them. Every production caller passes them.
- Backfill models carry `FEATURE_DEFINITIONS`; one without the current stamp is refused and revoked. A run whose RSI or
  volatility windows are not live's (`LIVE_FEATURE_WINDOWS`) registers nothing.
- Doc correction: the backfill trainer drops events with a zero score (`step_3` turns them into NaN).

## Evidence

- One `StrategyEvalStep` on the same bars, before (main with PR 1826) and after, no model registered: all decision
  columns identical (7 symbols, both scoring paths, both sizing modes, with inputs deliberately removed for some).
- Every feature declared by a backfill-eligible signal equals the live row to 1e-6 on all three live routes.
- Future prices do not change past features, and neither does a later split.

## Known limits

- One missing close leaves `Vol_50` unmeasured for 50 sessions (`Vol_20` for 20): no new entries in that name for as long
  once a model that reads it is live.
- Both trainers learn from a different set of bets than live asks about (CUSUM event days only; RSI(2) dips in regimes
  where live switches the module off).
- Paper module sleeves, near-impossible case: a name with no measured RSI(2) no longer has a 0 score row, so if every
  other name fires, the `rsi2_mean_reversion` sleeve keeps its holdings instead of picking its top names.
