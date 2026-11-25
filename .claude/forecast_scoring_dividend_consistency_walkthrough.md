# Forecast scoring dividend consistency: walkthrough (2026-11-25)

## What changed
- **Same-series scoring.** `ForecastTracker.plan_actuals` now scores
  `origin * close(due) / close(reference)`. The reference
  (`_reference_close`) is the stored close the origin corresponds to:
  - the forecast day's bar for a cycle at or after 16:00 ET;
  - the prior close for a pre-market cycle or a weekend/holiday stamp;
  - none for a mid-session cycle, which keeps the plain due close.

  `price_bars` is FMP's dividend-adjusted close and is rescaled after every ex-date, while
  origins stay raw. The old score therefore understated realized moves by the dividends paid
  after the due date whenever scoring ran late, which is always the case for the backlog.
  Unadjusted bars give identical results.
- **Re-score tool.** `ForecastTracker.plan_rescore` (read-only) and `apply_rescore` (actual and
  squared error of scored, scorable rows only), driven by `scripts/rescore_forecast_ledger.py`.
  It is a dry run by default, uses stored bars only, has the synthetic-data gate, and calls
  `bootstrap()`.
- **Prophet default weight 0.0.** It was 1.41x naive's 30-day error (Diebold-Mariano
  p about 0.001).
- Docs: the known-issue write-up with the scorecard evidence, the index row,
  `signal-engines.md`, `HOW_TO_GUIDE.md`, and the regenerated settings census and liveness
  files. Gravity suite fallback 0.25 -> 0.0.

## Verification (cloud sandbox, Python 3.12, `requirements.txt` installed)
- New tests: `tests/test_forecast_scoring_dividend_consistency.py`, 21 passing. Updated:
  `tests/test_forecasting_improvements.py::TestProphetEnsemble`, where the default is now 0.0
  and the old 0.25 math is kept as an explicit-weight test.
- `scripts/local_ci.py`:
  - lint, bandit, ml-audit, pip-audit, offline (18,984 passed), coverage and slow
    (56 passed) all PASS;
  - ml-lookahead FAIL: 6 of 90, all `network`-marked `tests/test_forecast_backfill.py`;
  - nightly (full suite) FAIL: 41 of 19,108, all `network`-marked.
- Unchanged `main`, same sandbox, full suite: 18 failed and 23 errors, the identical 41 test
  IDs. The sandbox cannot reach yfinance, Wikipedia or SEC EDGAR, so those tests could not be
  exercised here and still need a run on the Mac.

## Known trade-offs
- A mid-session cycle has no matching stored close, so a re-adjustment between its forecast
  and scoring is still not corrected. The F1 upsert keeps a day's last cycle, which is
  normally after the close.
- For dividend payers, `actual_price` is now the total-return-equivalent price. Skill and gate
  statistics computed on old rows mix definitions until `rescore_forecast_ledger.py --write`
  is run.
