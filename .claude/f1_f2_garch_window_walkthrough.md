# F1/F2 GJR window: walkthrough (2026-12-27)

**Problem.** The F1/F2 replays fitted "the live model" on 504 sessions; live serves 504 calendar days (344 to 351 sessions).

**Live callers of the estimator.**

| Caller | Window |
|---|---|
| `TrendVolatilityStep` (feeds `ForecastingStep`) | `serving_lookback_days()` calendar days |
| `engine/advisory.py` | the cycle's bars, else the same window from the store |
| `forecasting_engine.py` fallback fits | the frame its caller passes |
| `api/metrics_api.py` `/metrics/forecast` (read-only, unused by the webapp) | 504 calendar days |
| `HISTORICAL_STORE_ENABLED=False` (default True) | 504 bars from the provider chain (FMP, then yfinance) |
| advisory last-resort provider fetch (store failed or returned nothing) | 504 bars |

**Measurement (synthetic only).** 16 names per world, 2,100 weekdays, GJR(0.03, 0.08, 0.90) with Student-t(6) shocks;
world "constant" has a fixed volatility level, world "shifting" multiplies it by 0.4, 1 or 2.5 at random about once a year.
The study's own functions ran with a 504- and a 348-session window: F1 on every 10th session (registered: every 5th),
F2 as registered with no dividends. The Diebold-Mariano p-values here come from independent names.

| | constant, 504 sessions | constant, calendar | shifting, 504 sessions | shifting, calendar |
|---|---|---|---|---|
| GJR mean QLIKE | 0.4324 | 0.4471 | 0.4030 | 0.4141 |
| blend beats GJR, p | 0.016 | < 0.001 | 0.82 | 0.14 |
| HAR beats GJR, p | 0.71 | 0.034 | 1.00 | 0.99 |
| raw coverage | 90.7% | 90.4% | 89.8% | 89.3% |
| mc coverage | 91.9% | 91.4% | 91.5% | 91.3% |
| aci coverage | 89.6% | 89.5% | 89.8% | 89.9% |

No F1 fit fell back (F2's fallbacks were not counted). No real price was loaded or scored.
