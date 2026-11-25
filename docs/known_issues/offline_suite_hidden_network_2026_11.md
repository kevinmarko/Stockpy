# The offline test suite reached live vendors by accident (2026-11-24)

**Status: fixed (test-only, 2026-11-24).** Production code is unchanged except the lazy
imports and the lazy S&P 500 roster listed below.

## What was wrong
A sweep of the offline suite (`-m "not network and not slow"`) with a recording plugin
(every urllib / requests / httpx / curl_cffi / socket connect and model load, cross-checked
with `strace`) found ~125 live calls from tests that never meant to make them:

* SEC EDGAR, reached from `ProcessingEngine.calculate_fundamental_metrics` through the
  default-on `SNEQR_LIVE_QUALITY_FACTS_ENABLED`;
* Yahoo (`yfinance` on `curl_cffi`, which bypasses `socket`) through `HistoricalStore` and
  `data/market_data.py` (`ProcessingStep` ran with `HISTORICAL_STORE_ENABLED` on);
* a Wikipedia scrape at **import** time of `scripts/refresh_validations.py`;
* a real POST to ntfy.sh on every suite run, and a real 419 MB FinBERT load in tests that only
  handed the model to a stub.

Where the sandbox egress proxy let a host through, the tests read REAL data (EDGAR facts, a MSFT
quote, SPY returns): their results depended on the network and the clock (e.g. AAPL
`accrual_ratio` 0.0319 live vs NaN offline). Where it did not, every call cost a timeout. It
also made timings misleading: the slowest "compute" tests were mostly waiting on the network.
The EDGAR throttle (a real 0.15 s sleep per attempt plus a cross-worker `edgar.state` file lock)
made `tests/test_scoring_parity_diff.py::test_run_writes_nothing` flaky under xdist.

## Fix
* **#1354 / #1358**: the per-test costs (thread caps, hidden network in the production-steps
  tests, FinBERT stub, whole-repo AST scan, quadratic `mktemp`) and a first per-module opt-in guard.
* **This follow-up**: ONE root guard for every test (`tests/_offline_network_guard.py`, installed
  by `conftest.py::pytest_configure`, switched per test by a `tryfirst` setup hook and a teardown
  hookwrapper; `network`-marked tests exempt; loopback passes; EDGAR refused before its
  throttle). It replaces the 28 per-module opt-ins; `tests/test_offline_network_guard_pinned.py`
  pins it, including the rule that a module making a real vendor call is `network`-marked.
* `scripts/refresh_validations.py` resolves its roster lazily (`docs/architecture/webapp-and-gui.md`);
  `vectorbt`, `yfinance` and `MinMaxScaler` are imported function-locally
  (`tests/test_lazy_heavy_imports.py`).

## Still open / not covered
* Raw `socket.connect` is deliberately NOT blocked (it would turn a `ProxyError` into a
  `ConnectionRefusedError` wherever `HTTPS_PROXY` is set). httpx, aiohttp, `smtplib` and
  subprocess `curl` are therefore unguarded; none was an observed offender.
* The `slow` suite was not part of the sweep: a slow-only module that reaches a vendor without a
  `network` mark would now be blocked.
* Prophet / statsmodels / pandas_ta lazy imports were evaluated and deferred (tests patch
  `PROPHET_AVAILABLE` at ~20 sites; the saving is small once `arch` pulls statsmodels in).
