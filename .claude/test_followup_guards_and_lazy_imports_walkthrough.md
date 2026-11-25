# Test-infrastructure follow-up: walkthrough (2026-11-25)

Follow-up to #1354 (thread caps, hooks, slow tests) and #1358 (hermetic tests, O(1) per-test dirs,
duplicates). Closes the items those PRs left open.

## What changed (one commit per package)
1. **Root offline network guard** (`conftest.py`, `tests/_offline_network_guard.py`,
   `tests/test_offline_network_guard_pinned.py`). `pytest_configure` installs the guard once per process;
   a `tryfirst` `pytest_runtest_setup` hook sets a global flag before any fixture is built (ON unless the
   closest marker is `network`); a teardown hookwrapper turns it back ON. A hook, not an autouse fixture,
   because a `network` test's module-scoped fixture is built before any function-scoped autouse fixture
   (the first version broke two network modules). 28 per-module opt-ins removed. Raw `socket.connect` is
   deliberately not blocked.
2. **Lazy S&P 500 roster** in `scripts/refresh_validations.py`: named zero-arg universe callables, one
   `lru_cache` keyed by the scrape callable, honest legacy-30 fallback reported by
   `_describe_universe_coverage`, old constants kept via module `__getattr__`. Importing the script makes no
   network call (pinned in a subprocess).
3. **Lazy `vectorbt` / `yfinance` / `MinMaxScaler`** + `tests/test_lazy_heavy_imports.py` (which also closes
   a gap: nothing called `DataEngine.fetch_options_chain`, so a broken lazy import was swallowed into `[]`).
4. **HMM lookahead guards** in `tests/test_pit_hmm_regime.py`: an input-side recorder test that sees a
   +1/+3/+10-row future peek no output-side test could (the feature matrix is an inner join with the lagged
   macro series, so extra Close rows are dropped), a positive control, all-column comparisons.

## Measured (4 cores / 15 GB; nothing exported)
| Measure | Before (4e215dd9) | After (HEAD) |
|---|---|---|
| Full offline suite, `-n 4` | 18,865 tests, 4m57s (merged state of #1358 + #1359) | **18,905 passed, 0 failed, 4m26s** |
| `--collect-only`, per process (3 runs) | 17.7-18.0 s user / 18.5-18.8 s wall | 16.9-17.0 s user / 17.7-17.8 s wall |
| First test of a trivial file (process start) | ~3.9 s user | ~3.8 s user (flat) |
| Import `simulation_engine` (CPU, pristine copies) | 3384 ms | 807 ms |
| Collected tests | 18,898 | 18,938 (+40: the new pins and HMM cases) |
Honest reading: the saving is real but modest (~0.9 s per collecting process, ~5%); the guard's own imports
(requests, curl_cffi, EDGAR) are paid inside that figure. `simulation_engine` is not on the conftest startup
path, so its large saving only reaches collection of two test files and the MCP server. The scrape cost
~0.25-0.5 s here (a local universe cache), not the ~1.9 s profiled earlier.

## `make local-ci` (run here with `scripts/local_ci.py`, scratch venv interpreter)
`lint` PASS, `offline` PASS (584 s, branch coverage), `coverage` PASS (83% vs the 74% floor), `slow` PASS,
`ml-audit` PASS, `ml-lookahead` PASS, `webapp-typecheck` PASS, `webapp-test` PASS, `webapp-build` PASS,
`bandit` PASS, `pip-audit` PASS ("No known vulnerabilities found"; needed a temporary `.venv` symlink to the
scratch venv, removed afterwards). Not run: `nightly` (hits live upstreams) and CodeQL (no local form).

## Deliberately not done, and why
- Prophet / statsmodels (`ARIMA`, `ExponentialSmoothing`) lazy imports: tests patch `PROPHET_AVAILABLE` at ~20
  sites and the module attributes at ~10 more; `arch` pulls statsmodels in anyway; a lazy ImportError inside
  the existing `except Exception` would become a silent NaN forecast (CONSTRAINT #6).
- `pandas_ta` lazy import: the daemon uses it every cycle (the cost just moves) and it changes `df.ta` import order.
- Assertion-rewrite cache pre-warm: measured compile cost 18.7 s serial; a serial pre-step is a net loss, the
  parallel form needs pytest private APIs (pinned 9.1.0) and saves ~3% on a fresh worktree only.
- Raw `socket.connect` blocking: would turn `ProxyError` into `ConnectionRefusedError` under `HTTPS_PROXY`.

## Follow-ups
- `Gravity AI Review Suite.py` check #3 requires every registry universe to be a `list`; it was already false
  for `forecast_direction_arima_hw` (a callable) and is now false for the cross-sectional entries too.
- The fallback-universe note appears in the empty-frame error text only, not as a saved-report field.
- Hooks not exercised under real macOS bash 3.2.
