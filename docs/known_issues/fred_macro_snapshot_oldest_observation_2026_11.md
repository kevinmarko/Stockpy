# FRED macro snapshot read each series' oldest observation (2026-11)

**Status:** Fixed and live (PR #1185, review follow-up #1186, merged 2026-11-18; running since the 2026-11-19 13:21 ET daemon restart). Expect the macro kill switch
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
    lag (about a month of lookahead); it has it now. PR #1186 (merged after) kept that helper name with
    a stricter body: `macro_engine.sahm_series_from_unrate` (rounded to FRED's 2 decimals, contiguous
    month grid) indexed by release date (month M visible from the last day of M+1), plus a BAA10Y
    fallback and fail-closed DTOs in the signal replay. Both strategies' earlier validation numbers came
    from the old formula; they were re-run on the operator's machine on 2026-11-18 and again on
    2026-11-21 (`macro_regime_pit` Sharpe 0.739, PBO 0.000, DSR 0.9997, MaxDD 13.7%, coverage 504/504;
    `signal_replay_balanced_blend` Sharpe 0.863, PBO 0.000, DSR 0.9999, MaxDD 15.9%, coverage 101/101):
    both `deployable=True`, no verdict flip. See `docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-18
    re-run and 2026-11-21 entries).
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

## Follow-up (PR #1186, 2026-11-18)
A second session fixed the same bug independently on PR #1186 (branch
`callingallships/amazing-hamilton-vov6af`, from the `/code-review` of #1184, with a second review
round). The merge with #1185 kept **one** helper, `fred_latest_observation`, with #1185's name and
raise-on-no-reading contract, and folded #1186's extra behaviour into it and around it. Its own
write-up (`fred_limit_one_oldest_observation_2026_11.md`) was folded in here and deleted.

- **Staleness bound.** A paused or discontinued series keeps serving its last value forever, and the
  newest-finite read would hand that value to the kill switch as current.
  `fred_latest_observation(fred, id, n=FRED_SNAPSHOT_WINDOW, *, now=None, max_age_days=None)` now
  also raises `FredNoCurrentObservation` (a `ValueError`, so every #1185 caller fails closed the
  same way) when the newest finite observation is older than
  `data_engine.FRED_MAX_OBSERVATION_AGE_DAYS[id]` calendar days, compared as UTC dates against `now`
  (default `_utc_now()`, which tests pin). With a bound, an undated observation counts as stale. A
  series with no bound (anything not listed) is never stale. The bounds:
  - **Daily series (T10Y2Y, BAMLH0A0HYM2, VIXCLS): 10 days.** FRED posts them one to two business
    days late. The longest normal gap is a holiday weekend (a Friday or Monday holiday, 3 missing
    days) read before the next post, about 5–6 days. Christmas and New Year are a week apart, so
    they never stack. 10 days leaves several days of margin and still catches a series that stopped
    within two weeks.
  - **Monthly series (UNRATE, SAHMREALTIME): 100 days.** The observation is dated the 1st of its
    reference month and published about 5 weeks later, so just before the next release the newest
    value is normally 65–67 days old (worst case about 68). A 75-day bound would leave only about
    8 days of margin, and one delayed BLS release (the October 2025 shutdown skip) would force the
    kill switch on for weeks over data a few weeks late. 100 days (about 68 plus a one-month slip)
    tolerates that and still rejects a series that has stopped. A BLS delay longer than about a
    month forces the kill switch on, by design.
  - A module constant, not a settings flag: an opt-in bound would leave the fail-open in place.
- **Per-key degrade.** #1185 kept the old whole-snapshot fallback: a raise on T10Y2Y, OAS or UNRATE
  threw all four real readings away (only VIX had its own sub-fallback). Now each series is read on
  its own. A series that errors, has no finite value, or is stale costs only its own key: FMP for
  T10Y2Y / UNRATE when `FMP_MACRO_ENABLED`, else its `_MACRO_HARDCODED_FALLBACK` placeholder,
  reported fabricated with as-of None. The other keys keep their real, dated readings.
  (2026-11-30, Opus API audit f0036: the FMP fallback is held to the same
  `FRED_MAX_OBSERVATION_AGE_DAYS` bound, on its newest dated row; before, any row in its 45-day
  request window counted as current, so a weeks-old T10Y2Y could clear the kill switch's
  data-unavailable check. A stale FMP row leaves the key fabricated.) An UNRATE
  gap (not a kill-switch input) no longer forces the kill switch on. A total outage still gives
  exactly the old all-placeholder result.
- **`MacroRawSnapshot`.** `DataEngine.fetch_macro_raw_snapshot()` returns a frozen
  `MacroRawSnapshot(values, fabricated_keys, as_of)` from one read. `IDataProvider` has a default
  (reads the optional attributes right after `fetch_macro_raw()`), and `MockDataEngine` overrides
  it. `fetch_macro_raw()` and `fetch_macro_raw_detailed()` delegate to it and still set the
  `last_macro_raw_*` attributes. `pipeline/advisory_inputs.build_macro_dto` reads it through
  `_read_macro_snapshot` (duck-typed, checked with `inspect.getattr_static`, fails closed on a
  malformed snapshot, never a second fetch).
- **Sahm.** SAHMREALTIME reads through the same helper, so a stale SAHMREALTIME falls to the UNRATE
  computation. That manual UNRATE path (bounded by #1185's `fred_series`) now applies the same
  staleness bound to its newest observation and returns the flagged fallback when it is stale or
  undated.
- **NaN.** Both PRs added NaN fail-closed handling to `macro_killswitch_data_unavailable` and
  `run_macro_killswitch`. One implementation is kept, `macro_engine.is_finite_macro_value` (it also
  rejects bools and `±inf`), and it passes both PRs' test cases.
- **Tests.** The FRED fakes in `tests/test_fred_latest_observation_order.py`,
  `test_macro_fundamentals_review_fixes_2026_11_18.py` and
  `test_pipeline_stale_bars_and_macro_report.py` now pin `data_engine._utc_now`, so their fixed
  2026-09..11 fixture dates do not go stale as the calendar moves. `test_fmp_macro.py`'s fake dates
  its newest row yesterday (UTC). #1186's helper tests (`test_data_engine_macro_raw_as_of.py`)
  expect a raise rather than `(None, None)`, and #1185's whole-snapshot test now expects the
  per-key result.

## Follow-up: the cached macro snapshot was always empty (PR #1186 review, 2026-11-18)

**Confirmed and fixed.** `execution/macro_snapshot.py::load_cached_macro_dto` (the zero-network
macro DTO used by the kill-switch flatten proposal and by `compose_and_emit` when no live DTO is
passed) required SAHMREALTIME from the `HistoricalStore` macro cache. The cache's only writer,
`HistoricalStore._upsert_macro` (via `get_macro`), stores `DataEngine.fetch_macro_history()`'s
columns, which never include SAHMREALTIME. So in production it always logged a warning and returned
`None`, and `risk_gate.py` skipped its macro kill-switch and stress checks, passing silently.
`tests/test_macro_snapshot.py` hid this by seeding SAHMREALTIME rows by hand.

- **Sahm from cached UNRATE.** The Sahm math is now one pure function,
  `macro_engine.sahm_from_unrate` (3-month average minus the minimum 3-month average over the
  previous 12 months; NaN with fewer than 15 monthly rows or a non-finite month in the window).
  `MacroEngine._calculate_sahm_rule_detailed`'s UNRATE fallback and the cache reader both call it.
  The reader puts cached UNRATE on a one-row-per-month grid first, so a month FRED never published
  (stored as NULL, dropped by `_read_macro_series`) stays a gap, as on the live path.
- **Staleness.** Each series' newest cached observation must pass `fred_observation_is_stale`
  against `now` (default `data_engine._utc_now()`): 10 days daily, 100 days UNRATE. Rows dated after
  `now` are ignored.
- **Fail closed.** No cached rows for any required series (a fresh install) still returns `None`
  with a warning. A cache that exists but has a required series missing, stale or non-finite, or no
  computable Sahm, returns a DTO with `data_unavailable=True` and NaN for each unusable value, so the
  macro kill switch is on and BUYs and premium selling are blocked. An unexpected error after the
  cache was read gives an all-NaN `data_unavailable` DTO, not `None`.
- **Contract.** `data_engine.FRED_MACRO_HISTORY_SERIES` drives `fetch_macro_history()`, and
  the series the reader reads (`execution.macro_snapshot.CACHE_SERIES`, alias
  `REQUIRED_CACHE_SERIES`; SAHMREALTIME joined both in the second review below) must be a
  subset of it. `tests/test_macro_snapshot.py` pins that and now seeds the cache only through the
  real `fetch_macro_history()` and `get_macro()` writer.
- **Superseded the same day (second review, below):** the UNRATE-only derivation made the cached
  path report `data_unavailable` for every read while the October 2025 gap sat in the 15-month
  window (through the December 2026 reading).

## Follow-up: second review of the cached snapshot (PR #1186, 2026-11-18)

An independent review of the fix above, checked against FRED's public UNRATE, SAHMREALTIME and
SAHMCURRENT CSVs, found the following. All are fixed.

- **F1 (high): float error failed the Sahm thresholds open.** UNRATE has one decimal, so a true Sahm
  of 0.50 computed as 0.49999999999999956 (2001-06, 2003-07, 2024-07, all published 0.50) and
  `>= 0.5` (kill switch) / `>= 0.6` (RECESSION) read it as below the line. The computed Sahm is now
  rounded to FRED's two decimals (`macro_engine.SAHM_DECIMALS`). The true value is always k/30, never
  within float error of a rounding midpoint, so the rounding is unambiguous; on 1985-2026 the
  rounded series equals FRED's SAHMCURRENT wherever it is computable. This also applies to the live
  UNRATE fallback in `_calculate_sahm_rule_detailed`.
- **F8: the monthly grid lives in the helper.** New `macro_engine.sahm_series_from_unrate(unrate)`
  returns the full rolling indicator, rounded and lookahead-free (perturbation test). A
  `DatetimeIndex` input is reindexed onto a contiguous month-start grid first, so an absent month is
  a NaN row instead of stretching the window (the grid used to live only in the cache reader);
  a month observed twice is NaN for that month only. `sahm_from_unrate` is its last value. A NaN
  month inside the 15-row window still gives NaN.
- **F2: the publisher's Sahm first.** `data_engine.FRED_MACRO_HISTORY_SERIES` now includes
  SAHMREALTIME, so the cache stores FRED's published value, which FRED publishes around the 2025-10
  gap. `load_cached_macro_dto` uses the newest cached SAHMREALTIME when it passes the 100-day bound,
  else derives Sahm from cached UNRATE; with neither usable the DTO is `data_unavailable`. UNRATE is
  only needed in that fallback: the DTO carries no UNRATE value, so requiring it beside a fresh
  published Sahm would add nothing. The source used is the dated key in `macro_data_as_of` (the other
  maps to None) and is logged at INFO; `sahm_used_fallback` keeps its meaning (False for a real
  reading from either source).
  - **Harmless to other consumers.** SAHMREALTIME is an optional column
    (`FRED_MACRO_HISTORY_OPTIONAL_SERIES`): its fetch failing leaves it out of the frame (no NaN
    column, so cached rows are not overwritten with NULL) instead of emptying the whole frame as a
    core series failure does. Every consumer selects columns by name (the HMM features in
    `macro_engine.compute_hmm_risk_on_probability`, `HistoricalStore.get_macro`,
    `scripts/refresh_validations.py`, `scripts/export_notebooklm.py`, `api/data_api.py`), and its
    dates are UNRATE's, so no rows are added.
    `tests/test_data_engine_macro_history.py::TestSahmRealtimeInMacroHistory` shows the other
    columns, the HMM feature matrix and the cached series are bit-identical with or without it.
  - The cache's SAHMREALTIME rows appear after the next `get_macro` top-up
    (`MACRO_REFRESH_HOURS`); until then the cached path behaves as before (UNRATE-derived, so
    `data_unavailable` while the gap is in the window).
  - `fetch_macro_history()` now makes 9 FRED calls, so its worst case is 9x
    `FRED_REQUEST_TIMEOUT_SECONDS`. The `settings.py` field description still says 8; it is left
    for whoever next regenerates the settings census.
- **F5: a read error is not an empty cache.** Only a genuinely absent cache is `None`: the SQLite DB
  file does not exist yet (checked against the same `resolve_database_url()` the store uses, before
  opening it), there is no `macro_history` table, or it has no row for any cached series. A store
  that cannot be opened although its file exists (or a non-SQLite backend that fails), a failed
  table check, or any series read that raises or returns unparseable rows now gives the all-NaN
  `data_unavailable` DTO (fail closed). Before, a read error on every series returned `None`, and
  the gate skipped its macro checks.
- **D3: `run_macro_killswitch(macro_raw, sahm_rule_val, fabricated_keys=None, *,
  sahm_used_fallback=False)`.** True folds into the frame's `data_unavailable` and forces
  RECESSION, the conservative answer `MacroEconomicDTO` gives (the Sahm >= 0.6 branch cannot be
  evaluated); a non-finite fallback value is written as the 0.0 placeholder so the schema validates.
  Default False is byte-identical. The second parameter keeps its name `sahm_rule_val` because
  existing callers and tests pass it by keyword. `calculate_sahm_rule()` is marked deprecated (no
  production caller; tests still pin it).
- **D5: the masking test.** `tests/test_flatten_proposal.py`'s self-sourcing test hand-seeded a
  SAHMREALTIME-only frame with an unpinned `pd.Timestamp.now()`, so it passed on a "macro data
  unavailable" block as easily as on a measured one. It is now three pinned-clock tests seeded
  through the real writer: a measured kill (VIX 35, with gapless UNRATE or with the real gapped
  UNRATE plus published SAHMREALTIME) whose reason says `vix=35.0` and "inputs measured", a
  measured calm with no `macro_kill_switch` reason (and a spy proving a real DTO was loaded), and a
  partial cache with the "macro data unavailable" wording.
- **Tests:** `tests/test_macro_snapshot.py` (real FRED shape at `now=2026-11-18`: measured, Sahm
  equal to the published value; no SAHMREALTIME plus gapped UNRATE: `data_unavailable`; stale
  SAHMREALTIME falls back to UNRATE; F5 cases), `tests/test_macro_engine.py` (F1 with real UNRATE
  slices, grid, perturbation, D3), `tests/test_data_engine_macro_history.py`.

## Open (both items closed 2026-11-21)
- ~~`pipeline/production_steps.py`, `main_orchestrator.py` and `investyo_mcp_server.py` still call
  `fetch_macro_raw()` and the `last_macro_raw_*` attributes.~~ **Already closed in code**, and the
  note was stale. The daemon path is `AsyncDataFetchStep` → `fetch_all_data_async(macro_report=...)`
  → `_fetch_macro_with_report` → `pipeline/advisory_inputs.py::read_macro_snapshot`, which calls
  `fetch_macro_raw_snapshot()` whenever the engine defines it, so values, fabricated keys and dates
  come from one read. `investyo_mcp_server.py` calls the snapshot directly. `fetch_macro_raw()` plus
  the attributes remains only as the fallback for test doubles without the snapshot method, and for
  `fetch_all_data_async(macro_report=None)` callers.
- ~~Nothing in the paper ledger records which macro inputs each decision used.~~ **Fixed
  forward-only (branch `paper-decision-macro-inputs`, 2026-11-21).** Pipeline paper entries,
  signal exits and ATR-stop exits now carry `macro_inputs` in `key_indicators_json` /
  `exit_context_json` (`execution/trade_context.py::macro_inputs_snapshot`, context schema v2).
  It holds the readings, per-key observation dates (`None` = placeholder), `data_unavailable`,
  the HMM probability/state/as-of, and the DTO's own `kill_switch` / `market_regime`, all taken
  from the same `MacroEconomicDTO` `PreTradeRiskGate`'s macro check sees. Decisions made before it
  are not backfilled and still cannot be replayed exactly.
