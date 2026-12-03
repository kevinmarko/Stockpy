# Log hygiene, SEC 404 negative cache, FMP quote pass, hourly-bar alignment (2026-12-03)

Branch `log-hygiene-kelly-edgar-entryprice`. Five findings from two live cycles of the daemon log.
None changes a trading decision; two remove wasted requests, one fixes a real bar-alignment bug in
the hourly excursion path.

## 1. Kelly "stable estimate" warning, 261x per cycle

**Evidence.** 522 `estimate_win_rate_and_payoff: only 30 closed trades available (< 50 for a stable
estimate)` lines across two cycles. `sizing/kelly.py` used plain `logger.warning` for the 30..49-trade
band while its sibling branch (< 30) already used `warn_once_per_cycle`. Separately,
`engine/advisory.py` (`RATIONALE_VERBOSITY == "verbose"`) re-read, re-filtered and re-estimated the
identical model-trade sample once per symbol.

**Fix.** The band now logs through `warn_once_per_cycle`. The verbose rationale's `(p, b, n)` is
memoized per `(store, since, lookback)` for the duration of a `sizing_cycle_cache()` block
(`sizing/kelly.py::cached_cycle_value`, state cleared with the other cycle state). Outside a cycle
nothing is cached, and a raising compute is never cached. The rationale text is unchanged.

## 2. SEC companyfacts 404 re-requested every cycle

**Evidence.** 20 `HTTP 404` lines for two CIKs (IBN `CIK0001103838`, TXR `CIK0001561540`), about two
requests per cycle. `fetch_companyfacts` returned `{}` on any failure, so a 404 (a definite "this
company has no companyfacts") looked the same as a timeout and was never cached.

**Fix.** `data/edgar_fundamentals.py::fetch_companyfacts_status(cik) -> (facts, not_found)`;
`fetch_companyfacts` is now a thin wrapper with the old return contract (its other callers are
unchanged). `data/sneqr_live_quality_facts.py` writes a negative cache entry (`not_found: true`,
same file, same schema) on a 404 and honors it for `NOT_FOUND_TTL_SECONDS` (30 days), returning
`None, "unavailable: no XBRL companyfacts (404)"` with one INFO line. Timeouts, 5xx and an open
breaker are still retried every cycle and cache nothing. A negative entry is never read as facts
(`_read_cache` returns None for it); old entries without the marker read as before; values stay NaN
(CONSTRAINT #4). A stale real entry is never overwritten by a negative one. The three tests that
patched `fetch_companyfacts` for the SNEQR path now patch `fetch_companyfacts_status`.

## 3. "Entry price N not measurable" with no symbol, every cycle

**Evidence.** 20 lines for PRAX and ARR, with no symbol in the text. `calculate_edge_ratio` already
receives `symbol`; the message just did not use it, and the same trade was re-evaluated each cycle.

**Fix.** The message names the symbol and the entry stamp. It warns once per process per
`(symbol, entry_ts, price, reason)` under a lock (`evaluation_engine._ENTRY_UNMEASURABLE_WARNED`,
registered in `tests/_process_global_caches.py`), DEBUG on repeats. MFE/MAE stay NaN.

## 3b. PRAX root cause: hourly bars are ET-naive, the engine read them as UTC

**Question.** PRAX (main_pipeline, entry 2026-11-27 15:35 UTC = 10:35 ET on the half-day session,
fill 352.665): the stored daily bar (low 347.5, high 360.9) contains the fill, yet the check failed
every cycle.

**Cause (established from code and an offline synthetic repro).** The check ran on the
`bars_used == "intraday"` branch (`EXCURSION_INTRADAY_ENABLED`). Both providers return hourly bars
with a timezone-naive index in America/New_York wall time (`FMPProvider` /historical-chart/1hour
dates are Eastern, `scripts/paper_cost_calibration.py --bars-tz` defaults to that for FMP;
`YFinanceProvider` strips an ET-aware index with `tz_localize(None)`). `EvaluationEngine
._maybe_fetch_intraday_hold_period` sliced them as naive UTC. So a 10:35 ET entry (15:35 "UTC")
was later than every bar of its own session (09:30..15:30, and on the half day 09:30..12:30), the
slice started at the NEXT session's open, and the fill was compared with Monday's first bar: far
outside +/-2%, hence `fill_outside_entry_bar` each cycle. Every other intraday trade with an entry
after ~10:30 ET and an exit later in the day was measured on a window shifted by 4-5 hours
(entry skipped to the next session, exit bound 4-5 h too late); it only escaped the warning when
the next session happened to open within 2% of the fill. The MFE/MAE shown for those trades was
measured on the wrong bars.

**Fix.** Naive hourly stamps are localized to America/New_York and converted to naive UTC before
slicing (an aware index is converted as before; a repeated DST hour is dropped).
`data/hold_window_bars.py::_FORMAT_VERSION` 1 -> 2 so every hold stored from the misaligned slice
is re-fetched once, not served. Existing fixtures that built hourly frames as naive UTC now build
the same instants as ET-naive stamps (`tests/test_fmp_pr4_hold_window_bars.py`,
`tests/test_batch_review_14_hold_window.py`, `tests/test_evaluation_engine.py`). Not verified: the
live FMP response for PRAX itself (no FMP access from this session); the repro uses the frame shape
above. After deploy, PRAX's line should disappear or, if it persists, be a genuine split/price gap.

## 4. "paper marking: no live mark" logged 2-3x per pipeline step

`get_account()` and `get_open_positions()` each call `_resolve_position_prices`.
`data/paper_account_store.py::_warn_unpriced_once` logs the warning once per
`(ET date, frozenset(symbols))` per process under a lock (`_UNPRICED_WARNED`, registered in
`tests/_process_global_caches.py`), DEBUG on repeats. Valuation is unchanged: cost basis plus the
unpriced flag, never a stale price.

## 5. `_quotes_one_by_one` budget message and docstring were wrong

With `/batch-quote` out of plan, `FMPProvider._quotes_one_by_one` stopped after 20 s and logged
"N left for the next provider". `CompositeProvider.get_quotes_batch` sets `include_fmp =
bool(fetched)`, so the leftovers were re-quoted on FMP `/quote` one at a time anyway (measured: 369
leftovers, 147 s, all FMP 200s): the budget only split one serial FMP pass in two and logged a
WARNING that promised yfinance. The budget (`_ONE_BY_ONE_BUDGET_SECONDS`) is removed, so one pass
covers every symbol; the per-symbol `FMPQuoteUnusable` handling stays; the whole-batch-failure to
yfinance path is untouched. Wall time per call is not newly unbounded: the total FMP work was
already N serial requests. Tests: the FMP-level test now pins "no budget"; the composite test pins
one `/quote` per symbol, yfinance untouched, no budget warning.

## Verification

See `.claude/log_hygiene_kelly_edgar_entryprice_walkthrough.md` (failing-first record, test counts,
`local_ci` table).
