# Known issue (2026-11-18): FRED `limit=1` read the OLDEST observation, so the macro kill switch ran on decades-old data

**Status: fixed on branch `callingallships/amazing-hamilton-vov6af` (2026-11-18); pending merge and
daemon restart.** Found by the `/code-review` of commit `bad24fb` (#1184).

## What happened

`data_engine.py::DataEngine.fetch_macro_raw_detailed()` built the live macro snapshot with:

```python
self.fred.get_series('T10Y2Y', limit=1).iloc[-1]
self.fred.get_series('BAMLH0A0HYM2', limit=1).iloc[-1]
self.fred.get_series('UNRATE', limit=1).iloc[-1]
self.fred.get_series('VIXCLS', limit=5).dropna().iloc[-1]
```

and `macro_engine.py::MacroEngine._calculate_sahm_rule_detailed()` read
`get_series('SAHMREALTIME', limit=5)`.

`fredapi` 0.5.2's `get_series(series_id, observation_start=None, observation_end=None, **kwargs)`
URL-encodes `**kwargs` straight into FRED's `series/observations` request. FRED's `sort_order`
defaults to **`asc`**, so `limit=N` returns the **first N observations in the series' history**, not
the latest ones. Every value that fed `MacroEconomicDTO` — and so `killSwitch`, `market_regime`,
the macro risk gate and the regime explainer — was the start of the series:

| Series | What was read (approx.) |
|--------|-------------------------|
| T10Y2Y | 1976-06-01 (≈ +0.68, not inverted) |
| BAMLH0A0HYM2 | 1996-12-31 (≈ 3.1, calm credit) |
| UNRATE | 1948-01-01 (3.4%) |
| VIXCLS | early January 1990 (≈ 17–20) |
| SAHMREALTIME | 1959 values |

All of them are benign. The kill switch (`sahm >= 0.5 or vix > 30`, plus the curve and credit
conditions) therefore could not fire on current market stress through this path. The rules-based
regime read was frozen at decades-old benign values. (The HMM regime uses `fetch_macro_history()`,
which reads full series, and was not affected.)

### Why tests didn't catch it

Every FRED fake in the suite (`tests/test_data_engine_macro_raw_as_of.py`, `test_macro_engine.py`,
`test_macro_step.py`, `test_trend_volatility_step.py`, `test_fmp_macro.py`) ignored `limit` /
`sort_order` and returned a ready-made newest-last series. They could not reproduce the API's
ordering — the one behaviour the call depended on.

### A second, related fail-open: FRED's `"."` missing marker

FRED writes `"."` for a day with no value (for example bond-market holidays for T10Y2Y), and
`fredapi` turns it into NaN. T10Y2Y / BAMLH0A0HYM2 / UNRATE were not `dropna()`'d, so a NaN could go
straight into the snapshot without being marked fabricated. `macro_engine.macro_killswitch_data_unavailable`
only checked `is None`, so NaN read as "available", and every kill-switch comparison against NaN is
`False`, so the gate **failed open**. This was latent while the reads returned 1970s data, but would
have hit on the first holiday once the sort order was fixed.

## Fix

- `data_engine.py::latest_finite_fred_observation()` — `get_series(id, limit=10, sort_order="desc")`,
  coerce to numeric, keep finite values, `sort_index()`, take the newest. 10 rows is enough to step
  past holidays and skipped releases. The as-of date is the date of the value actually used.
  `SAHMREALTIME` uses the same helper.
- **Per-key degrade (second review, 2026-11-18):** each series is read on its own. A series with an error, no finite value, or a stale value loses only its own key: that key gets FMP (T10Y2Y / UNRATE, only when `FMP_MACRO_ENABLED`) or else its hardcoded placeholder, is marked fabricated with as-of None, and every other real reading is kept. (The first fix discarded the whole snapshot, so an UNRATE gap -- not a kill-switch input -- forced the kill switch on.) A total outage still gives exactly the old result.
- **Staleness bound (second review):** `data_engine.FRED_MAX_OBSERVATION_AGE_DAYS` -- 10 days for the daily series (T10Y2Y, BAMLH0A0HYM2, VIXCLS: FRED posts 1-2 business days late, the longest normal gap is about 5-6 days), 100 days for the monthly ones (UNRATE, SAHMREALTIME: dated the 1st, published about 5 weeks later, so the newest is normally 65-68 days old just before a release; 100 tolerates a one-month release slip). An older or undated reading counts as no reading (fail closed), with a WARNING. A module constant, not a settings flag: an opt-in bound would leave the fail-open in place. A BLS delay longer than about a month forces the kill switch on, by design.
- **Timeout everywhere:** `_bounded_fred_timeout` now sits inside `latest_finite_fred_observation`, so the SAHMREALTIME read is bounded, and the manual UNRATE Sahm path is bounded too (they were unbounded).
- `macro_engine.is_finite_macro_value()` — `macro_killswitch_data_unavailable` and
  `run_macro_killswitch` treat None / NaN / ±inf / bool / non-numeric the same as missing, so they
  fail closed (`data_unavailable=True`).
- Race-free snapshot: `DataEngine.fetch_macro_raw_snapshot()` returns a frozen
  `MacroRawSnapshot(values, fabricated_keys, as_of)`. `pipeline/advisory_inputs.py::build_macro_dto`
  reads all three from that one object instead of from the shared `last_macro_raw_*` attributes. The
  attributes and `fetch_macro_raw()` / `fetch_macro_raw_detailed()` keep their old shapes for
  existing callers.
- The FRED test fakes now store full ascending history and honour `sort_order` / `limit`, like the
  real API. One test proves a bare `limit=1` against the fake returns the 1976 value.

## Still open

- `pipeline/production_steps.py`, `main_orchestrator.py` and `investyo_mcp_server.py` still call
  `fetch_macro_raw()` and then read `last_macro_raw_fabricated_keys` (the old side-channel). They
  should move to `fetch_macro_raw_snapshot()`.
- Kill-switch / regime decisions made before this fix ran on the old values. Nothing in the paper
  ledger records which macro inputs each decision used, so the effect can't be replayed exactly.

## Tests

`tests/test_data_engine_macro_raw_as_of.py` (API-faithful fake, newest-not-oldest, trailing-NaN,
all-NaN → fabricated, NaN → kill switch fails closed, snapshot race),
`tests/test_macro_engine.py` (SAHMREALTIME newest value, NaN / inf / "n/a" in
`run_macro_killswitch`).
