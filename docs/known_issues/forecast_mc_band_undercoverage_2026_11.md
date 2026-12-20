# Monte Carlo 90% band under-covers, worst on high-dividend names (2026-11)

**Status: fixed. #1366 merged 2026-11-25; the band is scored on price since #1412; the Monte Carlo point is back on total return in the follow-up on branch `mc-point-total-return-band-price`.**

## Symptom

`run_monte_carlo` publishes the 5th/95th percentiles of its simulated paths as a
90% prediction band (`Forecast_{h}_Lower/_Upper`, `MC_Lower/MC_Upper`, and the
`forecast_lower/forecast_upper` ledger columns behind `ForecastTracker.coverage_report`).
Read-only measurement of the live `forecast_errors` ledger on 2026-11-25, F1 rows
only (one row per symbol and day; origins 2026-09-28 to 2026-11-06), each row scored
against its own due-date close:

| Horizon | Rows | Symbols | Held | Below the band | Above the band |
|---|---|---|---|---|---|
| 10 days | 1,462 | 86 | 78.9% | 18.0% | 3.1% |
| 30 days | 454 | 53 | 68.1% | 28.6% | 3.3% |

Split by trailing dividend yield (`fundamentals_history.dividend_yield`, ETFs by
their known yield):

| Yield | Held, 10 d | Held, 30 d | Spread of errors vs the band (sd of z, 10 d / 30 d) |
|---|---|---|---|
| 6% or more (19 names: mREITs, BDCs, ARR, AGNC, PSEC, MPT, RWT ...) | 72.2% | 62.3% | 1.74 / 2.12 |
| 1–6% (24 names) | 89.1% | 86.9% | 0.96 / 0.89 |
| under 1% (43 names, mostly tech) | 78.1% | 54.5% | 1.21 / 1.55 |

`z` is the realized log error divided by the band's own implied sigma
(`(ln upper - ln lower) / (2 * 1.645)`); a calibrated band gives sd(z) = 1.

**Caveat.** These origins span ~6 weeks of one market: a sell-off in mortgage
REITs/BDCs (MPT $3.50 → $1.50, ABR $4.08 → $1.60) and in tech (NVDA, GOOG,
LITE, FIX down 20–50%). Overlapping daily rows of an h-day forecast share h-1
days, so the ledger holds only a few independent outcomes per symbol. The long
backtest below is what separates the systematic part from that one episode.

## Causes

1. **Dividend drift (systematic, small).** Bars are FMP *dividend-adjusted*
   (`FMP_BARS_ADJUSTMENT`), i.e. a total-return series, so the drift Monte Carlo
   measures includes the dividend. The forecast and its scored outcome are the
   *price* on the due date, which drops on every ex-dividend date between origin
   and due date. The band therefore sits too high by roughly the dividend paid
   over the horizon (`ln(1+y) * h / 252`: ~2.2% over 30 days at a 20% yield).
   On the ledger, adding the window's dividends back (scoring on total return)
   lifts high-yield coverage only +1.3 points at 10 d and +4.5 at 30 d.
2. **Band too thin for high-yield names (the bigger part).** The Gaussian GBM
   band misses on BOTH sides for high-yield names (6.5% above vs 1.4% for
   growth names at 10 d), with errors spreading ~1.7–2.1x wider than the band
   implies: vol jumps and credit events the volatility estimate does not see
   coming.

## Long backtest (2016-01 to 2026-11, 5 high-yield vs 5 other names)

FMP dividend-adjusted and split-only closes for AGNC, ARR, MPT, PSEC, T vs SPY,
MSFT, NVDA, JPM, AMZN; daily rolling origins with the production math (GBM,
`shrink_drift` on a 347-bar adjusted history), scored on the raw price like the
ledger. `arch` was not available in the sandbox, so the GJR-GARCH sigma was
approximated by EWMA(0.94); the dividend effect does not depend on the sigma
model.

| Variant (EWMA sigma) | High-yield 10 d | High-yield 30 d | Others 10 d | Others 30 d |
|---|---|---|---|---|
| Today's band | 87.5% (8.8 below / 3.7 above) | 85.7% (10.7 / 3.6) | 88.9% | 88.7% |
| + dividend drift | 87.5% (7.8 / 4.7) | 86.1% (8.8 / 5.1) | 88.8% | 88.7% |
| + dividend drift + calibration | 89.9% (6.5 / 3.6) | 88.7% (7.4 / 3.9) | 90.4% | 90.4% |

The dividend fix balances the misses; the calibration closes the coverage gap.

## Fix (#1366, then #1412 and the follow-up)

* `ForecastingEngine.dividend_daily_log_drift(y) = ln(1+y)/252`, from the row's
  `Div Yield` (the dashboard column from `FundamentalDataDTO.dividend_yield`;
  the advisory path now puts it on its row too). Unknown yield (NaN, missing,
  negative, `>= 1.0`) changes nothing. Module flag
  `forecasting_engine.MC_DIVIDEND_DRIFT_ENABLED` (default True).
  * As merged in #1366 it was subtracted from the Monte Carlo drift, which made
    the whole Monte Carlo forecast (mean, median and band) a price forecast.
  * Follow-up (branch `mc-point-total-return-band-price`): since #1376 the
    point forecast is scored on total return (`actual_price`), like every other
    model, the blend weights and the naive gate, and the Monte Carlo mean is
    blended with models that also extrapolate the dividend-adjusted series. A
    price mean read low by the dividend there (about 1.7% at 30 days for a 15%
    yielder) and pulled the blend down with it. So the drift is the
    total-return drift again, and only the band moves:
    `run_monte_carlo(band_log_shift=-ln(1+y)*h/252)` multiplies p5/p95 by
    `exp(band_log_shift)`. Under GBM that is exactly the band of the same paths
    with the price drift (tested draw for draw), so the band, scored on the
    price since #1412, is unchanged from #1366. On the dashboard a dividend
    payer's `Forecast_{h}` (total-return target) therefore sits a little above
    the middle of its `Forecast_{h}_Lower/_Upper` price range.
* `ForecastTracker.mc_band_calibration(symbol, horizons, as_of)` and the pure
  `compute_band_scale(rows)`: the 90% quantile of the symbol's past
  standardized errors divided by 1.645, from matured `monte_carlo` F1 rows only
  (due date strictly before `as_of`'s US/Eastern day: no lookahead), needing
  40 rows and 3 non-overlapping outcomes in 180 days, floored at 1.0 (never
  narrower than the model) and capped at 3.0 (`MC_BAND_CALIBRATION_*`
  constants). `run_monte_carlo(band_scale=k)` widens p5/p95 around the
  simulated median; the mean, the median and the blend do not move. Module flag
  `forecasting_engine.MC_BAND_CALIBRATION_ENABLED` (default True).
* New ledger column `band_scale` (additive migration; NULL = raw band) so the
  next calibration measures errors against the RAW band (`z_raw = k * z_published`)
  instead of the already widened one, which would oscillate.
* Since the total-return scoring fix (#1376) and its follow-up, the band's outcome is the
  ledger's **price score** `actual_price_raw` (`band_actual_sql`), not the total-return
  `actual_price`, for calibration and coverage alike. See
  `forecast_scoring_dividend_readjustment_2026_11.md`.

## Adaptive Conformal Inference, reported alongside (2026-12, report-only)

Split-conformal assumes past errors are exchangeable with today's; under a
regime change it covers the past. `scripts/forecast_skill_report.py --aci`
(`forecasting/forecast_band_aci.py`) now reports, per horizon and pooled
across symbols, the realized coverage of the raw band, the band as published
(this split-conformal factor) and the band Adaptive Conformal Inference
(Gibbs & Candès 2021; gamma 0.005, target 90%, delayed feedback at each row's
due day) would have produced. It is measurement only: no forecast, band,
`band_scale` or ledger row changes. Whether to publish the ACI band instead is
a later decision, to be taken on that report once h=30 has enough matured rows.
Detail: `docs/architecture/signal-engines.md` (forecasting_engine.py section).

## Not done / open

* The other models (ARIMA, Holt-Winters, Prophet, CNN-LSTM) also extrapolate the
  dividend-adjusted series, so their point forecasts carry the same total-return
  bias; only Monte Carlo is changed here.
* ETFs and any symbol whose vendor yield is NaN get no dividend correction.
* No pooled (cross-symbol) fallback: a symbol is calibrated only once its own
  ledger holds enough matured rows (h=10 within days of deploy; h=30 needs
  ~60 sessions of matured rows, so early 2027).
* The flags are module constants, not `settings` fields, because adding settings
  fields means regenerating `docs/settings_field_census.*` and
  `docs/settings_liveness.json`, which this sandbox could not run.

## 2026-12 follow-up: per-horizon calibration window

`mc_band_calibration_many` read matured rows from one fixed window
(`MC_BAND_CALIBRATION_WINDOW_DAYS`, 180 days). With one row per ET day that holds at most
~69 matured h=60 rows (n_eff 2) and ~39 h=90 rows (n_eff 1), so the h=60/h=90 bands could never
reach `MC_BAND_CALIBRATION_MIN_ROWS` (40) / `MC_BAND_CALIBRATION_MIN_INDEPENDENT` (3) and stayed
uncalibrated. `forecast_tracker.band_calibration_lookback_days` now gives each horizon
`max(window_days, ceil((min_independent + 1) * h * 365.25/252), ceil((min_rows + h) * 365.25/252))`
calendar days (h=10: 180, h=30: 180, h=60: 348, h=90: 522 with the defaults); `window_days` stays a
floor. The read queries once from the widest horizon's start and filters each horizon's rows by
`forecast_ts` in Python (the same comparison the SQL used); the `forecast_ts <= as_of` bound and the
`day + BDay(h) < as_of day` maturity check are unchanged, so it is still lookahead-free and h=10/h=30
results are identical. A young ledger simply reads what it holds.

