# Plan: make the six network-only forecast-backfill tests offline

**Problem.** `scripts/local_ci.py --profile quick` runs `ml-lookahead` over
`tests/test_forecast_backfill.py` with no marker filter. Six tests in it were `@pytest.mark.network`
and downloaded real Yahoo bars in `step_1_fetch_data()` (one also called live SEC EDGAR). In any
session where Yahoo is unreachable (cloud sessions: the proxy returns 403) they fail with
"Insufficient history across tickers", so the quick gate is red for every PR there. The code
under test was not broken.

**Options considered (operator chose 3, 2026-11-25).**
1. Run the gate step with `-m "not network"` and leave these tests to nightly. Rejected: it
   stops running tests in the PR gate.
2. Allow Yahoo hosts in the cloud environment. Leaves the gate flaky on Yahoo uptime.
3. **Rewrite the six tests on synthetic data**, keeping them in the PR gate.

**Change (test-only).** `tests/test_forecast_backfill.py`:
- `_synthetic_engine` gains `horizons=` and engine kwargs (existing callers unchanged).
- New `_synthetic_bars`, `_StubCompositeProvider` (known tickers get synthetic OHLCV, any other
  raises `MarketDataError`) and a `stub_provider` fixture patching
  `data.market_data.CompositeProvider` (imported inside `step_1_fetch_data`).
- end-to-end, step-6 NaN, CPCV embargo: `_synthetic_engine(..., n_days=1000)`.
- dropped-ticker and 3-strike: the real `step_1_fetch_data()` against the stub provider.
- SNEQR end-to-end: synthetic quarterly facts patched over
  `data.sneqr_quality_facts.fetch_sneqr_quality_facts`; real Technology tickers so the repo's
  `ticker_sectors.csv` still supplies the sector.
- Every assertion kept; markers removed; docstrings say what is now synthetic.

**Lost coverage, disclosed.** No test in this file now downloads real Yahoo bars or real EDGAR
facts end to end. Provider and EDGAR parsing have their own tests.

**Docs.** None describe these as network tests; no doc change.

**Verification.** The six tests; `local_ci.py --only lint,ml-audit,ml-lookahead --all-paths`.
