# Data-layer sweep: store, sync and throttle fixes (2026-11)

**Status:** Fixed (2026-11-25), all latent. Found by the T4 `data/` bug sweep
(`.claude/bug_sweep_data_layer_2026_11_findings.md`, findings P2, P12, P14, P16, P17; all S4). No
setting or default changed. Paper/live trading behavior is unchanged; nothing here touches orders,
Robinhood login or execution.

Each fix has a regression test that was run against the unfixed code first and failed as shown.

## P2: `get_macro()` re-fetched all of FRED on every call for a series with no rows

**Symptom.** On a write-mode `HistoricalStore`, `get_macro(X)` for a series with no rows (an unknown
id, or an optional series FRED keeps failing) ran `DataEngine.fetch_macro_history()` (every
configured FRED series, full history) on every call. Reproduced: 4 calls for `NOTASERIES` meant 4
full fetches.

**Root cause.** "No rows" always meant `needs_topup = True`, and nothing recorded "a top-up ran and
this id still has nothing". The read-only case was fixed earlier
(`get_macro_readonly_futile_fred_refetch_2026_11.md`); a write-mode store could still repeat it.

**Fix.** Each store instance keeps a small locked memory, series id to the monotonic time of the last
top-up that ran (data engine resolved, fetch returned or raised) and still left that id empty.
While that entry is younger than `MACRO_REFRESH_HOURS`, an empty-cache call skips the top-up and
returns the empty Series. The memory is consulted only when the cache is empty, so series that have
rows keep the normal `fetched_at` staleness refresh. An entry is cleared once the id has rows.
`MACRO_REFRESH_HOURS=0` ("always refetch") suppresses nothing. A failed top-up (FRED down) counts
too, so an outage costs one attempt per window per id instead of one per call. The memory is per
instance (the production write-mode caller, `scripts/refresh_validations.py`, builds one store per
run), so a new process always tries again.

**Tests** (`tests/test_historical_store.py::TestMacroHistory`):
`test_macro_write_mode_empty_series_topup_is_bounded` (before: `AssertionError: assert 4 == 1` on
`fetch_macro_history.call_count`) and `test_macro_empty_series_memory_expires_and_spares_real_series`
(stale real series still refreshed; memory expires after the window; `MACRO_REFRESH_HOURS=0` never
suppresses).

## P12: a held position with an unknown share count was valued at $0.00

**Symptom.** `HistoricalStore.latest_account_snapshot()` reads a NULL `qty` as 0 shares, and the live
fetch (`data/robinhood_portfolio.py`) does the same for a holding Robinhood gave no quantity for.
`data/portfolio_sync.py::build_sync_report` then marked the symbol `held=True` with
`market_value = 0 * price = 0.0` whenever a live quote existed, discarding even a real
Robinhood-reported value (its `equity` field). `held_total_equity()` added that 0.0 and never fell
back, because 0.0 is finite.

**Root cause.** 0 shares is `PortfolioPosition`'s documented "not held" sentinel for a missing
quantity: `engine/advisory.py` reads `quantity > 0` and `RobinhoodPositionDTO.shares` takes it as-is,
and the safe direction there is "not held". The sync report kept the symbol held (correctly, so it
stays tracked) but treated the sentinel as a real count.

**Fix.** The fix is in the consumer, so the `PortfolioPosition` contract (`quantity` is always a real
number) and its other readers stay as they are. In `build_sync_report`, a held position with no
positive share count has an unknown count: `quantity` is NaN, and `market_value` is the
Robinhood-reported value when that is strictly positive, otherwise NaN. A real Robinhood holding is
never 0 shares, so nothing real is lost. `held_total_equity()` now needs a finite quantity before it
uses the cost-basis fallback, so an unknown count contributes nothing (it is not NaN-poisoned and
not $0). Readers: `GET /data/sync-report` and `POST /data/sync` send it as `null` (`_clean_nan`);
`SyncReportSymbol.quantity` in `webapp/src/api/types.ts` is now `number | null`, and both screens
already render it with `fmtNum`, which shows "—" for null. `GET /data/explain/{symbol}` printed
"0.0 shares" for an unknown quantity and now prints "unknown shares". Its test
(`tests/test_data_api.py`) had pinned the old text.

**Tests** (`tests/test_portfolio_sync.py`):
`test_held_position_with_null_stored_qty_has_unknown_market_value`, end to end through a real
tmp-path store row with `qty = NULL` (before: `assert 0.0 != 0.0`, market value fabricated as 0.0),
and `test_held_position_with_unknown_qty_keeps_robinhood_reported_value` (before:
`assert 0.0 == 180.0`, the reported $180 was thrown away).

## P14: `get_sentiment_daily_by_source_class` returned `{}` for a large universe

**Symptom.** The symbol filter was one unchunked `IN (?, …)`. Above SQLite's bound-variable limit
(999 in older builds, 32766 since 3.32; this machine's Python build allows 250000) the query raised
`too many SQL variables`. The method's `except` logged a WARNING and returned `{}`, which reads as
"no coverage" to Sector Heat and the sentiment index.

**Fix.** The read now runs in chunks of 500 sorted, de-duplicated, upper-cased symbols, one
statement per chunk, and merges the rows before the same vectorized groupby. This is the
`next_earnings_by_symbol` pattern.

**Test** (`tests/test_historical_store_sentiment_audit.py`):
`test_universe_above_sqlite_variable_limit_is_chunked`, which lowers the connection's
`SQLITE_LIMIT_VARIABLE_NUMBER` to 999 so it is deterministic on any build and queries 1502 symbols.
Before: `assert set() == {'AAPL', 'ZZZZ'}` with `WARNING … too many SQL variables`.

## P16: `cross_process_throttle.wait_turn` with a NaN or +inf interval

**Symptom.** `NaN` passed the `min_interval <= 0` no-op check, and then every `elapsed < nan` was
False, so spacing was silently off for every process. `+inf` reached `time.sleep(inf)` while
holding the exclusive cross-process lock. CPython raises `OverflowError: timestamp out of range for
platform time_t` there, which is not an `OSError`, so it escaped this "never raises" function. (A
platform that accepted it would sleep forever and block every process queued on the lock.)

**Fix.** A non-finite positive interval (NaN or +inf) logs one WARNING per process and spaces by
`_NONFINITE_INTERVAL_FALLBACK_SECONDS = 5.0`. That is the strictest default any caller uses (GDELT's
one request per 5 s), so the throttle fails closed: no host is pushed past its limit, and nothing
waits without bound. `-inf` and other negative values stay no-ops (the codebase's "`<= 0`
disables" convention). Finite values behave exactly as before. The warn-once flag is registered in
`tests/_process_global_caches.py` (`_WARN_ONCE`).

**Tests** (`tests/test_cross_process_throttle.py::TestNonFiniteInterval`):
`test_non_finite_interval_spaces_by_the_bounded_fallback[nan|inf]` (before: NaN `assert [] ==
[4.0]`, no spacing at all; inf `assert [inf] == [4.0]`, an unbounded sleep requested; with the real
clock, `OverflowError`) and `test_negative_infinity_is_a_no_op_like_any_negative`.

**Not changed.** The callers' own in-process throttles (`data/fmp_client.py::_fmp_throttle`, GDELT's,
EDGAR's) have the same arithmetic. `FMP_MIN_REQUEST_INTERVAL_SECONDS=inf` would still raise
`OverflowError` from FMP's in-process `time.sleep` before it reaches `wait_turn`. No production
setting produces these values, so this is left as a follow-up.

## P17: a `.env` write of `DEFAULT_TICKERS` was shadowed by a stored runtime-flags override

**Symptom.** `_persist_sync_report` (`POST /data/sync`) and `PUT /data/universe` wrote
`DEFAULT_TICKERS` to `.env` only. Precedence is shell env > runtime-flags store > `.env`, so a
stored `DEFAULT_TICKERS` override kept winning, and the endpoint still reported success.

**Can it be in the store?** Yes. `DEFAULT_TICKERS` is in neither `env_io.SECRET_KEYS` nor
`settings_keysets.BOOTSTRAP_KEYS`, so `runtime_flags_writer.write_override("DEFAULT_TICKERS", …)`
returns `ok`, and `runtime_flags.apply_overrides` applies it (the test seeds it this way). No
in-repo writer stores it today: the Settings Tunables screen excludes it, and execution mode,
agentic timers and rule-study promotion write other keys. A hand edit or a future writer could,
though, and the CLAUDE.md rule applies to every `.env` write of a key.

**Fix.** A new `runtime_flags_writer.sync_override_after_env_write(key, value, actor=…)` runs after
such a write. If the store holds an override for the key, it rewrites it through `write_override`
(same gates, audit log and live apply), so the store, `.env` and the running process agree. If the
store holds none, it writes nothing and returns `None`, so no store entry is created. It never
raises. Both `DEFAULT_TICKERS` writers call it, best-effort, and log a WARNING when an existing
override could not be updated.

**Tests:** `tests/test_portfolio_sync.py::test_persist_default_tickers_updates_a_stored_runtime_flags_override`
(before: `assert ['OLD', 'STALE'] == ['AAPL', 'MSFT']`),
`test_persist_default_tickers_creates_no_store_entry_when_none_existed`, and
`tests/test_data_api.py::test_put_universe_updates_a_stored_runtime_flags_override` (before:
`assert ['OLD'] == ['AAPL']`).
