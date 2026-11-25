# Forecast scores: both conventions — implementation plan

Branch `forecast-scores-both-conventions`. Operator decision 2026-11-25 on the #1366 x #1376
conflict (`.claude/review_2026_11_25_merged_prs_findings.md`): "just show both". The brief
was approved by the coordinating session, so no plan mode was entered.

## What main stores today (after #1366, #1376, #1412)

| Column | Convention | Written by | Read by |
|---|---|---|---|
| `actual_price` | total return (`origin * close(due) / close(ref)`, #1376) | scorer, `apply_rescore` | skill, weights, naive gate, MSE/MAE, reliability |
| `squared_error` | total return | scorer, `apply_rescore` | skill weights, `get_error_by_model` |
| `actual_price_raw` | price (due-day naive row, else stored close; #1412) | scorer, `apply_raw_rescore` | `band_actual_sql` = `COALESCE(raw, actual_price)`: calibration, `coverage_report`, interval score, observability coverage |
| (none) | price-return error | — | — |

So both outcomes are stored, but only total return has a per-row score, and nothing shows
the operator price-return accuracy.

## Changes

1. `forecasting/forecast_tracker.py`
   - New `squared_error_raw REAL` column: in the DDL plus an additive migration with a one-time
     arithmetic backfill from rows that already carry `actual_price_raw`.
   - Scorer (`update_actuals`): writes `(raw - f)^2` beside `squared_error`, and NULL when raw
     is unknown. Unscorable actuals get NULL. `mark_unscorable` NULLs it. `apply_raw_rescore`
     writes it with the price.
   - `convention_actual_sql`, plus `convention=` on `skill_vs_naive` (default total return,
     unchanged) and `coverage_report` (default None = the unchanged COALESCE read). The two
     explicit conventions are strict: no fallback between them.
   - `get_error_by_model`: adds `n_price_return`, `rmse_price_return`, `mae_price_return`.
2. `pilots/forecasts.py::forecast_summary`: adds `skill_price_return`,
   `skill_price_return_reason`, `mc_coverage_by_convention` and `scoring_conventions`.
   `pilots/forecast_skill.py`: passes the new error fields through. No field is removed or
   renamed.
3. Webapp: `types.ts`, `mock.ts` (honest degraded fixture: JNJ has no price outcomes;
   SymbolDetail's mock has one model with null price errors), `ForecastViewer.tsx` (side by
   side, labelled), `helpContent.ts` (`FORECAST_CONVENTION_NOTE`, glossary
   `price vs total return`).
4. Not changed: forecasts, Monte Carlo drift, calibration behaviour, sizing, anything
   real-money.

## Documentation

`docs/known_issues/forecast_scoring_dividend_readjustment_2026_11.md` (new section),
`docs/architecture/signal-engines.md`, `observability-and-apis.md` and `webapp-and-gui.md`;
regenerated `docs/settings_liveness.json` and `docs/settings_field_census.*` (line numbers only).

## Verification

Targeted pytest; `npm run --prefix webapp typecheck`; vitest for ForecastViewer, SymbolDetail
and help; a browser check (mock), plus a live uvicorn check of field shapes;
`scripts/local_ci.py --profile quick`.
