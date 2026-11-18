# FRED macro snapshot read each series' oldest observation (2026-11)

**Status:** Fixed in code (2026-11-18, PR #1185). Needs a daemon restart. Expect the macro kill switch
and regime to change on the first cycle after deploy, because they now see real current readings.

## Symptom
Nothing looked wrong. The macro snapshot behind `MacroEconomicDTO` (kill switch, rules-based regime,
Data Explorer, regime explainer) carried plausible numbers that never moved: T10Y2Y ≈ 0.68,
UNRATE ≈ 3.4, VIX ≈ 20, a Sahm reading near 0. The `last_macro_raw_as_of` dates added in #1184 would
have shown 1976, 1948 and 1990 had anyone looked.

## Root cause
`DataEngine.fetch_macro_raw_detailed` called `fred.get_series('T10Y2Y', limit=1)`. The same pattern
was used for BAMLH0A0HYM2 and UNRATE, VIXCLS used `limit=5`, and
`MacroEngine._calculate_sahm_rule_detailed` read SAHMREALTIME the same way with `limit=5`.
fredapi 0.5.2 url-encodes extra keyword arguments straight into `fred/series/observations`, and the
FRED API documents `sort_order` as "optional, default: asc". So `limit=1` returned the **first**
observation in each series' history. Each value was therefore a frozen constant: T10Y2Y from 1976,
UNRATE from 1948, the 5th trading day of January 1990 for VIX, and the first day of FRED's trailing
window for the HY OAS. The VIX > 30 kill switch and the Sahm ≥ 0.5 / ≥ 0.6 branches could never fire
on live data. The SAHMREALTIME read always succeeded, so the UNRATE-based fallback below it
was never reached (that fallback had its own off-by-one window; see Fix).

The test suite could not see the bug, because every fake `get_series` ignored `limit` and
`sort_order` and returned a fixed "latest" series.

Found by: the 2026-11-18 xhigh data-pipeline review. The bug was confirmed against the pinned
fredapi source and the FRED API documentation.

## Fix
- `data_engine.fred_series(fred, id, **kw)` runs `get_series` inside
  `_bounded_fred_timeout(settings.FRED_REQUEST_TIMEOUT_SECONDS)` and returns the series sorted by
  date.
- `data_engine.fred_latest_observation(fred, id, n)` asks for `sort_order='desc', limit=n`. It drops
  non-finite values, which is how fredapi decodes FRED's `'.'` holiday rows, and returns
  `(value, iso_date)`. It raises when the window holds no finite value.
- The snapshot (T10Y2Y, BAMLH0A0HYM2, UNRATE, VIXCLS) and the Sahm read use these helpers.
  - The Sahm read was the one FRED call outside the 2026-08 timeout fix (see
    `data_pipeline_fred_unbounded_timeout_stall.md`). A hang there used to stall the cycle until
    `PIPELINE_STEP_TIMEOUT_SECONDS` (30 min); it is now bounded too.
  - The UNRATE-based Sahm fallback now reports "unavailable" when its result is NaN. FRED's UNRATE
    has no 2025-10 value, so this fallback fails closed until about 2027-01 (the window spans 15
    monthly rows). The primary SAHMREALTIME read is unaffected.
  - Review round: the fallback's minimum now covers the **previous** 12 months
    (`ma3.shift(1).rolling(12).min()`), as SAHMREALTIME defines it. The old window (t-11..t)
    included the current month, so the fallback could never go negative and missed a low exactly
    12 months back: a reading that should be 0.733 came out 0.367, below the 0.6 RECESSION line.
    Tests: `tests/test_macro_fundamentals_review_fixes_2026_11_18.py` (values computed by hand from
    the definition). Follow-up (PR #1187): the backtests now use the same window through one helper,
    `scripts/refresh_validations.py::_sahm_from_unrate`, at both sites (`macro_regime_pit` and
    `signal_replay_balanced_blend`). The signal-replay site also lacked the 1-month UNRATE publication
    lag (about a month of lookahead); it has it now. Both strategies' recorded validation numbers came
    from the old formula and are **pending a harness re-run on the operator's machine**; the measured
    input impact and the command are in `docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-18 entry).
    Tests: `tests/test_refresh_validations_sahm_window_2026_11.py`.
- `macro_killswitch_data_unavailable` treats a NaN or non-numeric value as unavailable, so the regime
  fails closed. Before, NaN compared False everywhere and fell through to "RISK ON".
  `run_macro_killswitch` treats such a value like a missing key rather than raising a schema error.
- The `sahm_rule_indicator` schema bound `ge=0.0` was removed. The real-time Sahm indicator compares
  the current 3-month average with the *prior* 12-month minimum, so it is legitimately negative:
  265 of 802 FRED readings are, including 2026-07 and 2026-08. Once the latest value was read, the
  bound would have raised on every cycle. NaN is still rejected.
- The fabricated-keys flag now travels with this cycle's data (`fetch_all_data_async(macro_report=…)`
  → `context_extras` → `run_pipeline(macro_raw_fabricated_keys=…)` → `MacroStep`). Before, it was a
  mutable attribute on the long-lived engine, which a late-finishing fetch thread could overwrite.
- `GET /data/macro` returns fabricated keys as `null`.
- Test fakes now model FRED's ordering; regression tests are in
  `tests/test_fred_latest_observation_order.py`.

## Follow-up (PR #1189): the cached macro snapshot could never be built
Confirmed. `execution/macro_snapshot.py::load_cached_macro_dto` needs VIXCLS, T10Y2Y, BAMLH0A0HYM2 and
SAHMREALTIME from the `HistoricalStore` macro cache, whose only writer (`get_macro()`'s top-up, from
`DataEngine.fetch_macro_history`) fetched eight series without SAHMREALTIME, and `get_macro` has no
per-series fetch. So the loader returned None on every call, and its consumers (`execution/compose.py`'s
fallback when the cycle's live macro DTO is missing, `execution/flatten_proposal.py`, `execution/kill_switch.py`
activation) always ran with `RiskContext.macro=None`: the macro kill-switch, stress-scenario and HMM-regime
checks were skipped there. `tests/test_macro_snapshot.py` hid it by seeding a hand-built frame that already
had the column.

- `fetch_macro_history` now also fetches SAHMREALTIME, inside the same `_bounded_fred_timeout` block and
  client, in its own try/except: a failure drops only that column (WARNING) instead of the other eight.
- The cache is topped up only by `get_macro()` callers (the data API's macro chart, `refresh_validations`),
  never by the daemon, so a cached value can be months old. The loader now also returns None (WARNING naming
  the series and its last observation) when a daily series' latest real observation is more than 7 days old
  or SAHMREALTIME's is more than 70 (`_MAX_OBS_AGE_DAYS`), measured against its `now` argument. A stale value
  is never presented as current. In practice the loader therefore still returns None unless the cache was
  refreshed within the last week.
- Tests: `tests/test_macro_snapshot_sahm_source.py` (the real writer against a fake FRED client, the
  isolated SAHMREALTIME failure, the age limits and boundaries).
