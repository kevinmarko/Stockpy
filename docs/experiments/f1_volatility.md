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
