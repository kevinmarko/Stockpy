# Forecast scoring mixed raw origins with re-adjusted bars; no model beats naive (2026-11-25)

**Status:** fixed in code on branch `forecast-scoring-dividend-consistency`. The scoring change
takes effect on the next daemon restart. The one-off re-score of already-scored rows
(`scripts/rescore_forecast_ledger.py --write`) and the pending backlog
(`scripts/score_pending_forecasts.py --write`) have **not** been run against the live ledger:
the operator decides when.

## What was wrong

### 1. Realized moves were measured across two price scales

`price_bars.close` is FMP's split- and dividend-adjusted close
(`settings.FMP_BARS_ADJUSTMENT = 'dividend-adjusted'`, on purpose: it matches the yfinance
convention every indicator and backtest uses). The vendor rescales the whole stored history
after every ex-date and split. A ledger row's `origin_price` (the naive price) and
`forecast_price` are the raw price the model saw and are never rescaled.

`ForecastTracker` scored a row as `actual_price = close(due date)` read from the bars **at
scoring time**. Once an ex-date passed between the due date and the scoring run, that close
had been lowered by the dividend, so the realized move came out too small by every dividend
paid since. That's always the case for the backlog (`score_pending_forecasts.py`), and for a
live row whose scoring was delayed past an ex-date.

Measured on the live DB (2026-11-25), same-day naive price divided by the stored close of
that day:

| Symbol | Jul | Aug | Sep | Oct | Nov |
|---|---|---|---|---|---|
| MFA | 1.049 | 1.049 | 1.050 | 1.000 | 1.000 |
| PSEC | 1.080 | 1.070 | 1.065 | 1.049 | 1.024 |
| AGNC | 1.038 | 1.038 | 1.027 | 1.014 | 1.000 |
| AAPL | 1.002 | 1.001 | 1.001 | 1.001 | 1.006 |

The backlog scorer's scale check (`ORIGIN_BAR_SCALE_TOLERANCE`, 5%) lets most of these
dividend gaps through, so the backlog would have been scored with the bias baked in.

### 2. Already-scored rows carry actuals from rules since fixed

No earlier fix went back over scored rows: the early-actualization bug
(`forecast_tracker_early_actualization.md`), the score-at-today's-price backlog bug (F5) and
the mix above. Example: AGNC's 30-day ARIMA rows from nine different forecast days
(2026-07-30 to 08-07) all carry the same stored actual, $10.65. The true due-date closes
are $9.61 to $9.93 in today's scale.

### 3. Prophet kept a 0.25 blend weight while losing to naive

`FORECAST_PROPHET_WEIGHT` defaulted to 0.25 at the 30-day horizon.

## Fix

* **Same-series realized move.** `plan_actuals` (so `update_actuals` and
  `score_pending_forecasts.py`) now scores
  `actual = origin * close(due) / close(reference)`.
  * `close(reference)` is the stored close the origin corresponds to, read from the same bar
    series as `close(due)` (`_reference_close`): the forecast day's own bar for a cycle at or
    after 16:00 ET, the prior close for a pre-market cycle or a weekend/holiday stamp.
  * A mid-session cycle (09:30 to 16:00 ET) has no matching close, so it keeps the plain
    due-date close, exactly as before.
  * Only exact origins are rescaled (`origin_price`, or the naive row of the same cycle or
    day). A `bar_close` proxy origin *is* the reference close.

  The result is the total-return equivalent price, in the forecast day's scale. No later
  re-adjustment can change it: a row scores the same today and in a year. On bars that were
  never re-adjusted, the result is identical to the old one (tested).
* **Re-score already-scored rows.**
  * `ForecastTracker.plan_rescore` is read-only. It recomputes every scored, scorable row
    with today's rule and lists those whose actual moves by more than
    `RESCORE_REL_TOLERANCE` (1e-4).
  * `apply_rescore` writes `actual_price` and the matching `squared_error`. It never touches
    pending or unscorable rows, keeps every other column, and never deletes.
  * A row whose due date has no stored bar is `unresolved` and keeps its value.
  * `scripts/rescore_forecast_ledger.py` drives it. It does a dry run by default, with no
    network, the same synthetic-data gate as `score_pending_forecasts.py`, and per-symbol
    isolation.
* **Prophet default weight 0.0.** It still runs and is still recorded, so its skill keeps
  being measured. An operator override in `runtime_flags.json` still wins.

## Follow-up: a price score beside total return (2026-11-25)

Merging this fix together with the Monte Carlo band fix (#1366) left one mismatch.
#1366 makes Monte Carlo forecast the **price** (its drift has the dividend yield taken
out) and widens each symbol's band from its past misses, read from `actual_price`. This fix
makes `actual_price` the **total-return** outcome. A band checked against total return
counts every dividend as a miss, so dividend payers' bands would be widened for no reason,
more so at long horizons.

So every scored row now keeps both outcomes:

| Column | What it is | Who reads it |
|---|---|---|
| `actual_price` | Total return: `origin * close(due) / close(reference)` | Point-forecast skill, blend weights, the naive gate, `squared_error` |
| `actual_price_raw` (new) | The plain share price on the due date | Monte Carlo band calibration (`mc_band_calibration`), `coverage_report`, `interval_score_stats`, the observability coverage aggregate |

* `_raw_due_price`: the `naive` row recorded on the due date (the live price the pipeline
  saw, never rescaled), else the stored due-date close. The stored close is the price when
  it is read soon after the due date, as the live scorer does; read after a later ex-date
  (a backlog for a symbol that has left the universe) it is lower by the dividends paid
  since.
* `band_actual_sql(cols)` is `COALESCE(actual_price_raw, actual_price)`. Rows scored before
  the column existed fall back to `actual_price`, which the scoring rule of that time
  recorded as the plain due-date close. Since 2026-12-30 a row whose two outcomes differ by more
  than 0.80-1.25 (a split) uses `actual_price` too: `review_wrong_numbers_2026_12.md`, section 2.
* `plan_actuals` returns `raw` and `update_actuals` writes it. `plan_rescore` returns
  `rescore_raw` (rows whose price score is missing or off) and `apply_raw_rescore` writes
  only that column. `scripts/rescore_forecast_ledger.py` reports `price score to fill`
  in its dry run and fills it with `--write` (operator's call).
* Additive migration (`ALTER TABLE ... ADD COLUMN actual_price_raw REAL`), no backfill on
  open.
* Monte Carlo itself was then aligned with the two scores (branch
  `mc-point-total-return-band-price`): its mean and median are back on the total-return
  drift, scored on `actual_price` like every other model, and only its band is moved down
  by the dividend yield over the horizon, scored on `actual_price_raw`. See
  `forecast_mc_band_undercoverage_2026_11.md`.

## Evidence: model scorecard (live ledger, 2026-07-10 to 11-24)

The scoring rule above was applied independently, from a read-only extract:
* one row per symbol, model, horizon and Eastern day (the day's last cycle);
* about 58,500 matured forecasts on 838 symbols, departed symbols included;
* realized prices recomputed from `price_bars`.

| Model | h | Rows | MAE vs naive | MSE skill vs naive | Diebold-Mariano p |
|---|---|---|---|---|---|
| Holt-Winters | 10 / 30 | 9,646 / 3,231 | 1.06 / 1.02 | -0.18 / -0.03 | 0.32 / 0.65 |
| Monte Carlo mean | 10 / 30 | 9,635 / 3,221 | 1.08 / 1.06 | -0.34 / -0.18 | 0.31 / 0.37 |
| ARIMA | 10 / 30 | 9,659 / 3,243 | 1.07 / 1.06 | -0.17 / -0.26 | 0.35 / 0.37 |
| Ungated blend | 10 / 30 | 1,479 / 487 | 1.08 / 1.13 | -0.14 / -0.09 | 0.34 / 0.08 |
| Prophet | 30 | 3,237 | 1.41 | -0.96 | 0.0009 |
| CNN-LSTM | 10 / 30 | 6,024 / 1,075 | 5.42 / 2.95 | -23.6 / -9.6 | <0.0001 / 0.002 |

* No model beats naive at any horizon. A random walk with drift (trailing 252-day mean) is
  worse than naive too.
* 60/90-day results agree but rest on one independent period.
* Turned into a daily long/short direction rule (5 bps per unit of turnover), no model clears
  DSR 0.95 (25 trials, `validation/metrics.py`). PBO by CSCV is 0.63 (market-neutral) and
  0.85 (absolute).
* Monte Carlo's direction is the best rule (market-neutral Sharpe 1.94 at h=10 over 81 days,
  DSR 0.22). It agrees with the sign of the 1-year drift 82% to 88% of the time.
* Every matured row predates the 2026-11-19 model fixes. The CNN-LSTM numbers in particular
  reflect the stale-scaler bug fixed then.

## Not changed (and why)

* **CNN-LSTM:** its losses are from before the 2026-11-19 scaler fix, and the fixed version
  has no matured forecast yet. It is already outside the published blend; re-score it once
  its h=10 forecasts mature (from about 2026-12-03).
* **Monte Carlo's point skill** is still measured on total return, like every model's, while
  its forecast is now a price forecast (#1366). Its MSE and the naive gate therefore see it
  low by about the dividend yield over the horizon (about 0.25% at 10 days for a 6% yielder,
  small next to its errors). Left as is: total return is the agreed basis for model weights.
* **ARIMA and the Monte Carlo mean:** no skill, but the naive gate
  (`FORECAST_NAIVE_GATE_ENABLED`, on since 2026-11-21) already keeps them out of the
  published forecast until they beat naive. Removing ARIMA, or using Monte Carlo's direction
  as a signal, are modelling decisions and are left to the operator. The Monte Carlo band is
  handled separately (#1366).
* **Mid-session forecasts** keep the plain due-date close (see above). The day's last cycle,
  which the F1 upsert keeps, is normally after the close.
* **The backlog scale check** (`ORIGIN_BAR_SCALE_TOLERANCE`) is unchanged. Rows above 5%
  (splits) still stay pending, though the same-series rule would score them correctly. That
  is a separate decision.

## Both conventions shown side by side (operator decision, 2026-11-25)

The operator's call on #1366 (Monte Carlo forecasts the price) vs #1376 (the ledger scores
total return) was "just show both". Every scored row now carries both scores, for every
forecaster:

| Convention | Outcome column | Error column | Shown as |
|---|---|---|---|
| Total return | `actual_price` | `squared_error` | "Total return (incl. dividends)" |
| Price return | `actual_price_raw` (#1412) | `squared_error_raw` (new) | "Price return" |

* `squared_error_raw` is written by the scorer with the price, by `apply_raw_rescore` (the
  re-score tool's `--write`) with the price, and NULLed with `squared_error` on unscorable
  rows. The additive migration backfills it once from rows that already carry
  `actual_price_raw` (pure arithmetic). It is NULL whenever the price is unknown, never the
  total-return error.
* Readers: `ForecastTracker.skill_vs_naive(convention=)` and
  `coverage_report(convention=)` score one outcome strictly (rows without it are left out);
  the default `coverage_report` (no convention) is unchanged and still falls back to
  `actual_price` on old rows. `get_error_by_model` adds `n_price_return`,
  `rmse_price_return`, `mae_price_return`.
* API: `GET /symbols/{t}/forecast-summary` adds `skill_price_return`,
  `skill_price_return_reason`, `mc_coverage_by_convention` and `scoring_conventions`;
  `GET /symbols/{t}/forecast` adds the price-return fields to `error_by_model`. No existing
  field was removed or renamed.
* Webapp: the Forecasts ledger card shows both skill tables side by side and both band
  coverages, with the note `FORECAST_CONVENTION_NOTE` (`webapp/src/help/helpContent.ts`).

**Band calibration is unchanged.** `mc_band_calibration` reads `band_actual_sql`
(`COALESCE(actual_price_raw, actual_price)`): the price, so a row scored since #1412 adds no
dividend miss. A row with no price score falls back to `actual_price`. On a row the #1376
rule scored before #1412 (or one re-scored with `--write` before the price column was
filled) that is total return, and the dividend counts as a band miss. Proposed (operator
item): run `scripts/rescore_forecast_ledger.py --write` to fill the price score, then make
calibration read `actual_price_raw` strictly.

## Tests

`tests/test_forecast_scoring_dividend_consistency.py`, `tests/test_forecast_price_score.py`,
`tests/test_forecast_scores_both_conventions.py`.
