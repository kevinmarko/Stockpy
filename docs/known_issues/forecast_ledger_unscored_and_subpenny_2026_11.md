# Forecast ledger: unscored departed symbols, sub-$1 rows, unmatched comparisons (2026-11)

**Status:** fixed in code; merged to `main` on 2026-11-20 as #1232 (branch `forecast-ledger-honesty`).
Code changes take effect on the next daemon restart. The one-off backfill
(`scripts/score_pending_forecasts.py --write`) has **not** been run against the
live ledger: the operator decides when.

## What was wrong

Three problems made the forecast ledger's (`forecast_errors`, written by
`forecasting/forecast_tracker.py::ForecastTracker`) skill statistics
misleading.

1. **Departed symbols were never scored.** `update_actuals` runs only inside
   `ForecastingEngine.generate_forecast`, i.e. only for symbols in the current
   cycle. When a symbol leaves the universe, its pending rows stay pending
   forever. On the live ledger (2026-11-20 dry run) 950 of 989 ledger symbols
   are no longer forecast, and they hold most of the 1.39M pending rows. Every
   skill number was computed only on the symbols that survived.
2. **Sub-$1 symbols were scored in dollars.** The log-error readers
   (`compute_skill_vs_naive`, `min_price=1.0`) already skipped forecasts whose
   origin price was under $1. The dollar readers did not: `get_skill_weights`
   (inverse MSE), `get_error_by_model` (RMSE/MAE), the reliability curve, the
   MC coverage/interval score, and `pilots/observability.py`'s bulk sums. A
   sub-penny OTC name has a squared error near 0. That gives it an inverse-MSE
   weight at the `_MIN_MSE` floor, and its relative errors run to thousands of
   percent.
3. **Models were compared on different rows.** `skill_vs_naive` pairs each
   model with naive on that model's own matured days. Two models' medians
   therefore came from different (symbol, day) sets. That produced the earlier
   reading "the blend is worse than its components". On matched rows it is not
   (see below).

## Fix

* **Minimum scorable price, at forecast ORIGIN.**
  `forecast_tracker.MIN_SCORABLE_ORIGIN_PRICE = 1.0` is a named module
  constant, not a setting. Two new nullable columns hold the rule, added by
  the usual additive `PRAGMA`-guarded migration in
  `_migrate_add_bound_columns`:
  * `origin_price` is the price when the forecast was made.
    `record_forecasts` writes the naive price (or an explicit
    `origin_price=`) on every row.
  * `unscorable_reason` is set to `origin_price_below_min` on a row that can
    never be scored.

  How each kind of row is handled:
  * A new row whose origin is below $1 is marked when it is recorded.
  * A legacy pending row is classified in `update_actuals` before scoring.
    The origin price is looked up in this order:
    1. its own `origin_price`;
    2. the naive row from the same cycle (same `forecast_ts`);
    3. the naive row from the same US/Eastern day;
    4. otherwise the last stored close STRICTLY BEFORE the forecast day, and
       only if that bar is at most `ORIGIN_PROXY_MAX_AGE_DAYS` (7) calendar
       days older. The forecast day's own close is never used, because it
       happened after an intraday forecast. This is a classification proxy
       only and is never written back.

    A row whose origin is unknown keeps today's treatment in the live
    pipeline. The backlog script leaves it pending instead (see below).
  * An unscorable row never gets an error: `squared_error` stays NULL, never
    0.0, and the row is never deleted. When it matures it still gets its real
    due-date close in `actual_price`.
  * Already-scored sub-$1 rows are marked by `ForecastTracker.mark_unscorable`
    (via the script). It sets the reason and NULLs `squared_error`. It keeps
    `actual_price` and `forecast_price`, so the error can be recomputed and
    the marking reversed:
    `UPDATE forecast_errors SET squared_error = (actual_price - forecast_price) * (actual_price - forecast_price), unscorable_reason = NULL WHERE unscorable_reason IS NOT NULL AND actual_price IS NOT NULL`.
* **Reporting aggregates exclude unscorable rows; published values do not
  change.** `forecast_tracker.scorable_rows_sql(columns)` returns the shared
  predicate
  (`unscorable_reason IS NULL AND (origin_price IS NULL OR origin_price >= 1)`).
  It returns `""` on a ledger that has not been migrated yet.
  * Readers that use it: `get_error_by_model`, `pending_count`,
    `completed_count`, the reliability curve, `coverage_report`,
    `interval_score_stats`, `skill_vs_naive`, `gate_side_by_side` and the new
    `matched_skill_vs_naive`.
  * `pilots/observability.py` uses it through `_scorable_expr` in the
    portfolio skill, by-symbol skill, decay and coverage sections. Those are
    display only.
  * **Not** used by the two reads that feed published values (2026-11
    review):
    * `get_skill_weights` (the live blend weights). Per-symbol weights
      compare models on one symbol's own price scale, so excluding a sub-$1
      symbol's rows would only switch it to cold-start equal weights and
      change its published blend. It keeps unscorable rows. Their
      `squared_error` is NULL, so it is recomputed from the kept prices with
      the exact expression `update_actuals` stores, and the weights come out
      byte-identical.
    * `naive_gate_stats` (the F3 gate). `compute_skill_vs_naive`'s
      `min_price` already drops sub-$1 pairs.

    Tests pin both reads for a sub-$1 symbol
    (`TestPublishedValuesUnchangedByUnscorableRule`).
* **Score any symbol from stored bars.**
  * `update_actuals` was split into a read-only `plan_actuals` (same rules)
    plus the write. It takes `bars=`: when bars are given, it scores from
    them and makes no live fetch, whatever
    `FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED` says.
  * `scripts/score_pending_forecasts.py` runs this over every symbol in the
    ledger, with bars from the new
    `HistoricalStore.read_stored_bars` (DB rows only, no network). It also
    marks already-scored sub-$1 rows.
  * It is a dry run by default (read-only tracker). `--write` applies it.
  * A row whose due-date bar is not stored stays pending, never fabricated.
  * **Scale check (vendor re-adjustment).** `HistoricalStore` rescales
    `price_bars` in place when the vendor re-adjusts a symbol (split or
    dividend). A ledger row's prices stay in the forecast day's scale.
    * The script scores with `check_scale=True`. When a row's exact origin
      price (its own column or naive) and a stored close around the forecast
      day both exist, they must agree within `ORIGIN_BAR_SCALE_TOLERANCE`
      (5%, relative). The stored close is the recent prior close or the
      day's own close.
    * Otherwise the row stays PENDING (`scale_mismatch`, counted per model):
      never scored, never marked.
    * A row whose origin is unknown also stays pending (`origin_unknown`).
      That means no naive row and no stored close in the 7 days before the
      forecast day.
    * Remaining gap: a row whose origin comes from the stored-close proxy
      cannot be scale-checked, since both prices come from the same rescaled
      series. The 7-day recency limit is its only guard.
  * **Write shortfalls are not hidden.** With `--write`, a symbol whose
    writes changed fewer rows than its plan is listed under `errors` and the
    exit code is 1. That covers a lock timeout, or the daemon scoring the
    same rows in the meantime. Every write is conditional on the row's
    current state, so rerunning is safe.
  * Synthetic-data gate: a symbol whose stored closes are all exactly the
    `MockDataEngine` $10.00 is skipped. If the check itself fails, the symbol
    is skipped too (fail closed). A merely flat series is not skipped,
    because real sub-penny names print flat.
* **Matched-subset comparison.**
  * `ForecastTracker.matched_skill_vs_naive` scores every compared model,
    through the same `compute_skill_vs_naive`, only on the (symbol, day)
    pairs where all of them and naive matured.
  * The common-days step is shared with `gate_side_by_side`
    (`_restrict_to_common_days`).
  * The default set leaves out a model with under half the best-covered
    model's days, and lists why. `--models` / `models=` override it.
  * It is shown in `scripts/forecast_skill_report.py` as the "MATCHED"
    table, and in `GET /symbols/{t}/forecast` as `matched_skill`. The webapp
    does not render that field yet.
* **`monte_carlo_median` ledger row (measurement only).**
  * `run_monte_carlo(..., return_median=True)` also returns the median of the
    same simulation. `generate_forecast` records it as its own model whenever
    the MC mean row is recorded.
  * It is in `NON_BLEND_MODEL_NAMES` and `_SKILL_ARITHMETIC_EXCLUDED`.
  * The published Monte Carlo forecast is still the mean, unchanged.

Not done here, on purpose: any change to the skill weights themselves
(inverse-error weights, shrinkage). That waits for 30 closed paper trades
(feature freeze).

## Live numbers (read-only dry run, 2026-11-20, after the review fixes)

`python scripts/score_pending_forecasts.py --db ~/.stockpy_local/quant_platform.db`
gave these results over 989 symbols (39 forecast in the last week, 950
departed), with 0 skipped as synthetic and 0 errors. The categories are
exclusive per pending row, except that "already scored, marked" counts
matured rows.

| outcome | rows |
|---|---|
| would be scored from stored bars | 17,750 |
| pending, marked unscorable (sub-$1 origin) | 30,067 |
| already scored, marked unscorable (error -> NULL) | 12,166 |
| scale mismatch: origin vs stored bars off by > 5%, stay pending | 5,913 |
| origin unknown (no naive, no stored close in the prior 7 days), stay pending | 29,235 |
| past due, due-date bar not stored, stay pending | 762,478 |
| not yet due | 544,799 |

Per model:

| model | score | unscorable (pending) | unscorable (scored) | scale mismatch | origin unknown | no bar |
|---|---|---|---|---|---|---|
| arima | 4,785 | 5,190 | 2,933 | 1,505 | 8,433 | 177,213 |
| holt_winters | 4,743 | 8,367 | 3,464 | 1,517 | 8,683 | 177,542 |
| monte_carlo | 4,512 | 8,807 | 3,465 | 1,504 | 9,696 | 177,820 |
| cnn_lstm | 2,554 | 5,340 | 1,982 | 1,095 | 0 | 141,057 |
| prophet | 520 | 2,363 | 322 | 2 | 2,423 | 73,281 |
| naive | 388 | 0 | 0 | 250 | 0 | 14,147 |
| blend | 124 | 0 | 0 | 20 | 0 | 709 |
| gated_blend | 124 | 0 | 0 | 20 | 0 | 709 |

The run before the review fixes counted 30,688 and 12,356 unscorable rows,
782,884 with no bar and 567,723 not yet due. That run used the same-day close
as the proxy and had no scale or unknown-origin categories.

* The sub-$1 rows come from 32 symbols.
  * All 42,233 were classified from the stored-close proxy. None of these
    symbols has a naive row: they were forecast before naive recording
    began.
  * The count of 32 is wider than the "11 sub-penny / OTC" names noted
    earlier. It is every symbol whose recent stored close before the
    forecast day was under $1. That includes exchange-listed names such as
    HAIN ($0.49-0.87 in stored bars since 2026-07) and NFE ($0.27-0.39), not
    only OTC sub-pennies.
* `scale_mismatch` rows are left for review. A naive price can differ by more
  than 5% from both the prior and the same-day close for two reasons: a
  re-adjusted series, or a large intraday move. The check cannot tell them
  apart, so both stay pending.
* Departed symbols hold almost all of the backlog. Their stored bars stop
  around the day they left the universe, so most of their due dates have no
  stored bar.
* Scoring that backlog needs those bars fetched first. That is a separate,
  network-using step, not done here. Without it the script honestly leaves
  those rows pending.

Matched comparison, h=10, 180-day window, on the 1,211 (symbol, day) pairs
where `arima`, `holt_winters`, `monte_carlo`, `blend`, `gated_blend` and naive
all matured:

| model | median abs log error |
|---|---|
| naive | 0.0441 |
| gated_blend | 0.0453 |
| monte_carlo | 0.0478 |
| arima | 0.0489 |
| blend | 0.0497 |
| holt_winters | 0.0513 |

The blend sits inside its components' range. Nothing beats naive.

## Operator steps

1. Merge, then restart the daemon so the migration and record-time marking
   run.
2. Review `python scripts/score_pending_forecasts.py` (dry run). Then, with a
   DB backup, run `python scripts/score_pending_forecasts.py --write`. It is
   idempotent, and running it again is safe.
3. Compare models with `python scripts/forecast_skill_report.py` (MATCHED
   tables; add `--models arima,holt_winters,monte_carlo,blend` to include the
   younger blend rows).
