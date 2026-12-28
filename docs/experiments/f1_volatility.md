# F1: better volatility forecasts

Status: registered 2026-11-25. Replay read 2027-01-15; live shadow from
phase 3. Shared lab rules: [lab_README.md](lab_README.md). Template:
[README.md](README.md).

## Question

Does HAR, GJR-GARCH(1,1) or an inverse-loss blend of the two forecast a
stock's next-5-day variance better than the EWMA estimate Stockpy uses
today?

## Evidence source

(e) A replay over 2015 to 2026 daily bars in `price_bars`, which is the
main evidence, and a live shadow table `vol_forecasts` (symbol, origin,
horizon, model, forecast, realized when matured) written beside
`forecasting_engine.py::_estimate_daily_sigma` from phase 3. Nothing reads
`vol_forecasts` for sizing or trading.

Symbols: the lab universe, rebuilt each January from the price_bars
snapshot for that date, so the replay never uses a symbol chosen with later
information.

## Compared forecasters

| Forecaster | Rule | Role |
|------------|------|------|
| ewma | RiskMetrics EWMA of squared daily log returns, λ = 0.94 | baseline |
| har | Corsi (2009) HAR: OLS of next-5-day realized variance on the last 1-day, 5-day and 22-day realized variance, refit monthly on an expanding window per symbol | candidate |
| gjr | GJR-GARCH(1,1) with Student-t errors, refit monthly per symbol | candidate |
| blend | Weights on har and gjr proportional to 1 ÷ each one's mean QLIKE over the previous 250 days | candidate |

Realized variance is the sum of squared daily log returns over the 5 days
after the origin (only daily bars are stored; no intraday data). Every
forecast at origin t uses bars up to and including t only.

## Primary metric

QLIKE loss, L = RV / F − ln(RV / F) − 1, where F is the forecast and RV the
realized 5-day variance. QLIKE is one of the losses that still rank forecasts
correctly when RV is only a noisy proxy for true variance (Patton 2011), and
it is less dominated by the few largest realized moves than squared error.

For each candidate c: Δ_c,t = mean over symbols of (L_ewma − L_c) on origin
day t. Positive means c is better.

Exploratory: MSE, the same test at a 10-day horizon, and results by
volatility bucket.

## Unit of analysis and inference

One origin day, using only non-overlapping 5-day windows (every 5th trading
day), and averaging across symbols first so cross-sectional correlation is
inside one number per day. Test: Diebold-Mariano on Δ_c,t with Newey-West
(HAC) variance and the Harvey-Leybourne-Newbold small-sample correction,
one-sided. Three candidates are tested, so each uses α = 0.05 ÷ 3 ≈ 0.0167
(Bonferroni).

## Minimum n, with the power math

2015 to 2026 gives about 11.5 × 50 ≈ 575 non-overlapping origins. With a
standardized loss differential of effect size e (mean ÷ sd of Δ), power
80% at one-sided α = 0.0167 needs n ≈ ((2.13 + 0.84) / e)². At n = 575 that
detects e ≈ 0.12, a small effect. Hansen and Lunde (2005) found GARCH(1,1)
hard to beat across 330 models, so a null result is a live possibility and
would be informative.

**Planned n: every non-overlapping origin from 2015-03 (after the 22-day HAR
warm-up and the first monthly fit) to 2026-12.**

## One fixed-horizon read

- Replay read: 2027-01-15, written here as a dated note.
- Live shadow: confirmation only. After 60 non-overlapping live windows per
  symbol (about 15 months), `scripts/lab_report.py` checks that each
  candidate's live mean Δ has the same sign as in the replay. A sign flip
  is a reason to look for a bug, not a new verdict.

## Decision rule

Recommend candidate c as the volatility input to `_estimate_daily_sigma` only
if its Diebold-Mariano one-sided p < 0.0167 and its mean Δ_c is positive. If
more than one passes, recommend the one with the larger mean Δ. A
recommendation is a PR for the operator's review, never an automatic change.

## What counts as inconclusive

No candidate passing. EWMA stays, and the shadow keeps running so a later
re-read (with its own dated registration) has live data.

## Dated notes

- 2026-11-25: registered.
- 2026-12-23 (before any data was read; operator decision of 2026-12-23): the
  table above calls EWMA the estimate Stockpy uses today. It is not. The live
  Monte Carlo sigma is GJR-GARCH(1,1) with Student-t errors
  (`volatility/garch.py`, `FORECAST_USE_GARCH_SIGMA` on), and was already so at
  registration. **The baseline is `gjr`**, the live estimate. The candidates are
  `har`, `ewma` and `blend` (still weights on `har` and `gjr`), and
  Δ_c = mean(L_gjr − L_c). The question, the metric, the inference, α = 0.05 ÷ 3
  and the read date are unchanged.
- 2026-12-23 (before any data was read; method choices the text above leaves
  open; code `validation/lab_forecast.py`, runner
  `scripts/lab_forecast_replay.py`):
  - **Bars** come from the FMP daily-bar store (`data/eod_bar_store.py`, the only
    store a study may use: `docs/FMP_INTEGRATION.md` §14), not `price_bars`.
    Returns are dividend-adjusted. Data ends 2026-12-31.
  - **Universe**: the lab universe (rule version 1, as-traded price and dollar
    volume) as of the last session of each December, used for the next year.
    Candidates are the symbols `price_bars` holds on the run day, less the
    exclusion file. That list is today's, so names that have since disappeared
    are under-represented (survivorship bias).
  - **Origins**: the first session on or after 2015-03-01, then every 5th
    session; the window must end by the data end and have a bar on each of its
    sessions.
  - **gjr**: the live model on the last 504 closes, refitted at the first
    session of each month, held for the month and updated daily; the live
    bounds (2% to 300% a year) and the live 20-day fallback when a fit fails
    (counted in the result).
  - **ewma**: seeded with the mean of the first 20 squared returns.
  - **har**: with an intercept, on every earlier day whose target window had
    ended by the refit day; a forecast outside the range of the training targets
    is replaced by their mean (Bollerslev, Patton and Quaedvlieg 2016).
  - **blend**: weights proportional to 1 ÷ mean QLIKE over the name's origins in
    the previous 250 sessions whose windows had ended; equal until there is one.
  - A name's origin counts only if all four forecasts exist, RV ≥ 1e-12 and 252
    earlier returns exist.
  - **Test**: Newey-West lag floor(4(n/100)^(2/9)), the HLN factor
    √((n−1)/n), Student t with n−1 degrees of freedom.
  - **Exploratory**: the 10-day horizon on every 10th session; volatility
    buckets are terciles, within each origin day, of the trailing 22-day
    realized variance; MSE.
  - The result is written once to
    `OUTPUT_DIR/lab_studies/f1_volatility_replay.json`. The runner refuses to
    score anything before 2027-01-15, and refuses to write when more than 2% of
    names fail to compute.
- 2026-12-23, later (before any data was read; the runner's safety rules and the live shadow; no metric, test or
  threshold changes):
  - **One stock list.** The first study to be written also writes its candidate list once
    (`OUTPUT_DIR/lab_studies/f1_f2_candidates.json`); a later read of the other study uses the same list and the
    same exclusions.
  - **A broken run is not written.** Refused, on counts alone and never on a result: more than 20% of the GJR fits on
    the 20-day fallback, or fewer than 90% of the origin days scored. Names with no bars and names that were never
    scored are listed in the result.
  - **Live shadow** (`validation/lab_vol_shadow.py`, table `vol_forecasts` in `LOCAL_DATA_ROOT/lab_forecast_shadow.db`).
    It is written by the nightly lab pass, not beside `_estimate_daily_sigma` as the text above says: the live forecast
    has no 5-day sigma, no HAR and no EWMA. The rows are the replay's own rules on the FMP bar store's final bars, for
    the year's lab universe, on the replay's origin grid from 2027-01-01, 5-day horizon only. They are written before
    the next session opens or not at all; nothing is backfilled. When the window has ended, the row gets the realized
    variance and the same forecast recomputed from that night's bars, which shows whether later data changes moved it.
  - On its origin nights the shadow tops up its universe's bars with one admitted FMP job (total-return closes). A
    refused job means no rows that night. The same holds when more than 2% of names lack a bar for that day; names that
    stopped trading are counted apart.
  - `scripts/lab_report.py --study f1` prints counts and the largest recomputation gap only, never a comparison between
    models.
- 2026-12-23, method amendment (before any data was read; operator decision of 2026-12-23). **`gjr` is refitted at every
  origin**, on the 504 closes ending that day, and no longer held for a month. The live estimator refits every cycle. On
  synthetic data a fresh GJR fit beat the month-old one at p < 0.002, so a candidate could have passed only because the
  baseline was stale. `blend` uses the same fresh fits. HAR's monthly refit, the metric, the test, α and the read date
  are unchanged. When reading the result: the test's true false-positive rate is about 2% to 2.5% with the
  autocorrelation seen in simulation, so treat a p between 0.005 and 0.0167 as weak. The blend also won in simulation
  when GJR was the true model, because averaging reduces estimation noise. A win does not show that GJR is wrong.
- 2026-12-27, method amendment (before any data was read; operator decision of 2026-12-27: match the live window).
  **`gjr` is fitted on the last 504 CALENDAR days of closes, the origin day included (344 to 351 sessions), and no longer
  on the last 504 closes.** Where the notes of 2026-12-23 say "504 closes", read this.
  - **Why.** The baseline is meant to be the live estimate. The daemon and the advisory path both fit GJR on the bars
    `data/bars_window.py::serving_lookback_days` serves, which is `BARS_BACKFILL_DAYS` = 504 calendar days (the live
    setting since 2026-12-21; 400 before). The code comment "the daemon fetches two years" was wrong. Live reads a longer
    history (504 bars) only as a fallback: with the bar store switched off, or on the advisory path when the store fails or
    returns nothing.
  - **What it changes.** `gjr`, and `blend` through it, in the replay and in the live shadow (which has written no row).
    `har`, `ewma`, the metric, the test, α, the origins and the read date are unchanged. The window is a constant of the
    study: a later settings change does not move it.
  - **Measured on synthetic data only** (16 simulated names in each of two worlds, 149 origins, every 10th session, a
    fixed 348 sessions standing in for the calendar window). The
    two windows' 5-day variance forecasts differ by a median of 10% with constant GJR parameters and 9% with shifting
    volatility levels. The longer window was the more accurate one: mean QLIKE 0.432 against 0.447, and 0.403 against 0.414.
  - **When reading the result.** The live baseline is therefore easier to beat than the old one. In the constant world
    `blend` beat it at p < 0.001, against p = 0.016 with 504 sessions, although GJR was the true model. A win may come
    from the live window being short, not from GJR being the wrong model. Test a longer live window before replacing GJR.
