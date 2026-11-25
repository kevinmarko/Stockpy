# Forecast scoring dividend consistency: implementation plan (2026-11-25)

## Goal
Make forecast-ledger scoring independent of later vendor re-adjustments, give the ledger a way
to re-score rows that were scored under since-fixed rules, and stop Prophet entering the 30-day
blend by default. Source: the 2026-11-25 model scorecard (no model beats naive; Prophet 1.41x
naive's error; raw origins scored against dividend-rescaled bars).

## Changes
1. `forecasting/forecast_tracker.py`
   - `_reference_close(closes, forecast_ts, day)`: the stored close an exact origin corresponds
     to (forecast day's bar at/after 16:00 ET; prior close pre-market or on a non-session day;
     `None` mid-session).
   - `_consistent_due_price(due_close, origin, source, ref)`: `due_close * origin / ref` for exact
     origins with a reference; else the plain close.
   - `plan_actuals`: apply it to every resolved due-date price (lookup path only).
   - `plan_rescore` (read-only) / `apply_rescore` (writes `actual_price`, `squared_error` of
     scored, scorable rows only) and `RESCORE_REL_TOLERANCE = 1e-4`.
2. `scripts/rescore_forecast_ledger.py`: dry run by default, `--write`, `--symbol`, `--json`;
   reuses `score_pending_forecasts.py`'s stored-bars loader and synthetic gate.
3. `settings.py` / `forecasting_engine.py`: `FORECAST_PROPHET_WEIGHT` default 0.25 -> 0.0
   (and the getattr fallback).
4. Docs: new known-issue write-up + index row; `docs/architecture/signal-engines.md` sentence.
5. Tests: `tests/test_forecast_scoring_dividend_consistency.py`.

## Out of scope (stated in the PR)
CNN-LSTM (needs matured post-11-19 data), removing ARIMA, Monte Carlo direction as a signal,
the MC band (#1366), the backlog scale tolerance, running either `--write` script.
