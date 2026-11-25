# Forecast scores: both conventions — walkthrough

## What main stored before this PR (after #1366, #1376 and #1412)
- `actual_price`: total return (#1376), with `squared_error` scored on it.
- `actual_price_raw`: the plain price (#1412), with no per-row score.
- The Forecasts screen showed skill on total return only, and MC coverage on the price with a
  total-return fallback.

## What changed
- New ledger column `squared_error_raw = (actual_price_raw - forecast_price)^2`:
  - written by the scorer, and by `apply_raw_rescore` with the price;
  - NULL on unscorable rows, and whenever no price is known;
  - backfilled on every writable open from rows that already have a price. That covers a deploy
    window where an older process still scores, and it is a no-op in steady state.
- `skill_vs_naive(convention=)` and `coverage_report(convention=)` score each convention strictly.
  Their defaults are unchanged.
- `get_error_by_model` reports `*_price_return` beside `rmse` / `mae`.
- `GET /symbols/{t}/forecast-summary` adds `skill_price_return(_reason)`,
  `mc_coverage_by_convention` and `scoring_conventions`. `GET /symbols/{t}/forecast` adds price
  fields to `error_by_model`. Nothing was removed or renamed.
- Forecasts screen ledger card:
  - "Total return (incl. dividends)" and "Price return" skill tables side by side;
  - one coverage line per convention under the existing coverage line;
  - the help note `FORECAST_CONVENTION_NOTE`.

## Band calibration (not changed)
`mc_band_calibration` reads `COALESCE(actual_price_raw, actual_price)`. Rows scored since #1412
use the price, which is the same quantity MC forecasts, so they add no dividend bias. A row
without a price score falls back to `actual_price`. On rows scored by the #1376 rule before
#1412, that is total return, so a dividend still counts as a miss there and the band is widened
to absorb it. Operator item: run `scripts/rescore_forecast_ledger.py --write`, then make
calibration read the price strictly.

## Known gaps (pre-existing, disclosed)
- With due-date lookup off (the legacy fallback) the passed live price is stored as both
  outcomes (#1412 behaviour), so both scores are equal there.
- Symbol Detail's forecast-error chart still plots total return only. The API now carries the
  price fields for it.

## Verification
- Targeted pytest: 526 + 144 passed.
- `npm run --prefix webapp typecheck`: clean.
- Vitest: ForecastViewer, SymbolDetail and help, 77 passed.
- Browser check on the mock app for AAPL and JNJ, plus phone width: no console errors, no
  horizontal scroll.
- Live uvicorn check that the fields match the TS types.
- `local_ci.py --profile quick`: the table is in the PR.
