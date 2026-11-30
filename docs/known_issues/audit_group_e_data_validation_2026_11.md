# Audit group E: data and validation correctness (2026-11-30)

Six findings from the API wiring audit (confirmed by a second verification pass), each re-verified against
`origin/main` (`bd10ac1d`) on 2026-11-30. Five were open and are fixed here with a regression test that fails
on the old code; one (w133) had already been fixed by audit group C. No validation, backfill or network call
was run: the gate re-runs and the EDGAR backfill are commands for the operator's Mac, listed below.

Tests: `tests/test_cache_store.py` (w214), `tests/test_market_data_fundamentals_outage_fallback.py` and
`tests/test_fmp_provider.py` (w336), `tests/test_edgar_fundamentals.py` and
`tests/test_backfill_edgar_fundamentals.py` (w318), `tests/test_stress_scenarios_first_day_drawdown.py`
(w043), `tests/test_refresh_validations_fred_release_lag.py` (w013).

## w133 - the delta fetch never re-fetched the last cached bar (already fixed)

* **Status.** Refuted as an open bug: audit group C (#1563, finding f0334) already changed
  `cache/cache_store.py::Cache.get_history_incremental` to start the delta AT the last cached bar, so a bar
  cached while its session was still forming is replaced (`keep="last"`). The w214 fix below keeps that
  property (the window now starts five bars earlier, still inclusive of the last bar).
* **Not done.** Refusing to persist a bar for a session that has not closed (holiday-aware, via
  `shared/market_hours`) was the brief's preferred option; the "always refetch the last bar" minimum is in
  place and nothing in production calls the method (see w214), so the extra rule was not added.

## w214 - incremental history stitched two adjustment bases together

* **Root cause.** `get_history_incremental` concatenated the delta onto the cached frame with no overlap
  check. A dividend- or split-adjusted series is restated backwards on every ex-date or split, so after one
  the cache and the delta are on different bases, and the merged series shows a fake return at the seam
  (a 2:1 split reads as -50%).
* **Fix.** The delta is fetched from `HISTORY_OVERLAP_BARS` (5) bars before the last cached bar. The
  settled overlap bars (every overlapping date except the last cached one, which may have been partial) are
  compared with the cache on the price columns (`Open/High/Low/Close/Adj Close`, case-insensitive; every
  shared numeric column if there are none) at relative tolerance 1e-6. Any difference: the cache is
  discarded and the full history re-fetched (reusing the delta when `fetch_fn` took no `start` and already
  returned the full history). A failed full re-fetch returns the cached series and persists nothing, so the
  next call retries. A clean overlap merges as before.
* **Consumers.** None in production. `cache/__init__.py` re-exports the module; the only importers are
  `tests/test_cache_store.py` and the root conftest's cache-reset registry
  (`tests/_process_global_caches.py`). `signals/credibility.py::_get_verification_cache_store` and the
  `cache.db` names in `tests/test_news_catalyst.py` are unrelated stores.
* **Test changed.** `test_expired_cache_triggers_delta_fetch_with_log` now expects the delta start
  `2024-01-01` (five bars back) instead of the last bar `2024-01-05`.

## w336 - an FMP outage was cached as a positive fundamentals hit

* **Root cause.** With FMP failing, every `_safe` fetch in `FMPProvider.get_fundamentals` returned None,
  but `map_fundamentals` still built a non-empty dict (`shortName`, `sector` 'N/A', NaN metrics, `_source`,
  plus anything the static profile/dividends cache held). `_get_fundamentals_via_fmp_chain`'s `if fund:`
  accepted it, so Yahoo was never tried; the shell was cached under the positive TTL, written to the disk
  cache, and upserted into `fundamentals_history` (`HistoricalStore` guarded only `if not raw`). There was
  no NaN-share threshold to reuse; the existing majority-NaN check only logged a warning.
* **Fix.** `FMPProvider.get_fundamentals` returns `{}` when the quote, key-metrics-TTM and ratios-TTM
  fetches all failed (a successful empty response is not a failure). New
  `data.market_data.fundamentals_payload_is_all_nan` (numeric fields under non-`_` keys, none
  finite; bools and strings are not numbers, so a text-only payload is not "all NaN") is applied by the chain (skip to the next provider), `_FundamentalsCache.put`
  (negative TTL), `_fund_disk_put` (never written) and `HistoricalStore.get_fundamentals` /
  `get_fundamentals_raw` (never upserted; `get_fundamentals_raw` returns `{}` for it).
* **Tests changed.** `tests/test_fmp_provider.py`: the total-outage test now expects `{}` (it pinned the
  shell), and the majority-NaN warning test uses a partial outage (quote up, the rest down).

## w318 - `extract_shares` kept one share class of a multi-class issuer

* **Root cause.** `edgar_fundamentals.extract_shares` read `dei:EntityCommonStockSharesOutstanding` through
  `edgar_latest_instant`, which keeps one point per `end` date, so an issuer whose cover page lists one
  record per class (same date, same accession) kept one class. `compute_pit_ratios` then persisted a
  `market_cap` that was too low, a `pb_ratio` too low and a `dividend_yield` too high into
  `fundamentals_history` (`source='edgar'`). `fundamentals_crosscheck.edgar_shares` already documented this
  halving and summed the classes.
* **Fix.** The dei leg reads `edgar_shares` (latest filing on or before the report date, classes in that
  filing summed); us-gaap `CommonStockSharesOutstanding` stays the fallback; 0.0 still means missing.
* **Stored rows are not rewritten by this PR.** The backfill skipped report dates already stored, so a plain
  re-run would change nothing. New flag `--recompute` re-processes them (same primary key, rewritten in
  place). Command for the operator (network: SEC EDGAR and bars):
  `python scripts/backfill_edgar_fundamentals.py --tickers all --recompute`
  (or `--tickers <multi-class symbols>`; which symbols are multi-class is in the data, not known here).

## w043 - `compute_max_drawdown` missed a first-day loss

* **Root cause.** `validation/stress_scenarios.py::compute_max_drawdown` used `equity.cummax()` as the
  running peak, so the peak started at the first day's equity, not at the starting capital 1.0. Returns
  `[-0.60, 0.0, 0.001]` gave a 0.0 drawdown. Readers: the stress windows (`StressResult.max_drawdown`,
  `passes_stress_gate`), the harness MaxDD < 30% gate (`validation/harness.py`), CPCV `mean_oos_max_dd`
  (`validation/metrics.py`), `validation/walk_forward.py` and `numba_backtest_loop.py`.
* **Fix.** `running_max = equity.cummax().clip(lower=1.0)`, as `validation/paper_rules_replay._max_drawdown`
  already did. The zero-peak guard stays (now unreachable for finite input).
* **Verdicts.** Only a series whose drawdown starts on its first day can change, and only upward. Which
  `STRATEGY_REGISTRY` strategies have a losing first OOS day is not knowable without the data, so a full
  re-run is recommended (`docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-11-30).

## w013 - one-day FRED lookahead in the macro replays

* **Root cause.** `scripts/refresh_validations.py`'s `_reconstruct_macro_regime_series` (`macro_regime_pit`)
  and `_build_replay_macro_dtos` (the signal-replay panel) as-of aligned VIXCLS, T10Y2Y, BAMLH0A0HYM2 and
  BAA10Y on their own observation date. FRED posts a value dated t after t's close, so the replayed regime,
  kill switch and aggregator context on t used data the live pipeline could not have had. Only UNRATE/Sahm
  had a release lag. The point-in-time HMM replay and the paper-rules replay already lag macro by one
  session (`validation/pit_hmm_regime.py::DEFAULT_MACRO_LAG_SESSIONS`).
* **Fix.** `FRED_DAILY_RELEASE_LAG_SESSIONS = 1` (pinned equal to `DEFAULT_MACRO_LAG_SESSIONS`) and
  `_asof_align_released`, which makes each observation visible one business day after its date (Monday
  reads Friday's value) before the as-of alignment. Both builders use it for the four daily series; Sahm
  keeps its release-date index.
* **Judgment call: two DTO maps in the signal-replay panel.** `SignalReplayPanel.macro_dtos` is also read by
  `validation/paper_rules_replay.py::regime_inputs`, which applies its own `macro_lag_sessions` lag; lagging
  the panel's map too would have lagged the paper-rules kill switch twice (and turned its lag-0 sensitivity
  into lag 1). So the panel builds the release-lagged map for the aggregator loop (the lookahead fix) and
  keeps an observation-dated map (`release_lag_sessions=0`) in `panel.macro_dtos` for the paper-rules
  replay, whose behaviour is unchanged. A source test pins which map the loop reads.
* **Tests changed.** Three tests in `tests/test_validation_macro_regime.py` now give the daily series a
  month of history before the first decision date (with the lag the first date reads the previous
  session), and `test_reuses_real_macro_economic_dto` builds its expected DTO from the lagged values.
  `tests/test_refresh_validations_sahm_window_2026_11.py` now expects two `_sahm_from_unrate` calls (one
  per DTO map), each with the raw UNRATE series.

## Paper lab (not changed here)

Lab files were not edited (two other agents are working on lab branches).

* **w318 / L8.** `validation/lab_value.py::share_count` calls `extract_shares`, so L8 picks the fix up
  through the import. Today L8 marks multi-class filers `multi_class` and does not rank them, so for ranked
  names the value only changes if the latest dei filing differs from the latest-`end` instant
  `edgar_latest_instant` returned (`share_count` still reads `filed`/`namespace` from
  `edgar_latest_instant`, so those two can disagree with the value in that rare case).
* **w318 / L3 (frozen read).** L3 does not call `extract_shares` (`data/sneqr_quality_facts.py` reads
  `Assets` via `edgar_latest_instant`, which is unchanged). But L3's multifactor control reads
  `market_cap` from `fundamentals_history` (`scripts/lab_backtest.py::read_fundamentals`,
  `validation/lab_quality.py::multifactor_inputs_asof`, size = minus log market cap). Rows written by the
  EDGAR backfill used the one-class share count, so **a multi-class issuer's size input in L3's frozen read
  understated its market cap**. Disclosed limitation of the frozen read; it is not re-run.
* **w043.** The lab gate (`scripts/lab_backtest.py::gate_book` -> `StrategyValidationHarness`) reads the
  harness MaxDD, which is `compute_max_drawdown`, so its absolute drawdown leg had the first-day blind spot
  (frozen reads are not re-run; any L3 arm whose window opened on a loss could have under-read its MaxDD).
  `validation/lab_stats.py::max_drawdown` (the relative drawdown leg and the book summaries) has the same
  unseeded `cummax()` and is NOT fixed here; it needs a lab-branch change.
* **w214 / w336 / w013.** No lab path calls `get_history_incremental` or the refresh-validations macro
  builders. The lab reads fundamentals from `fundamentals_history`, so w336 affects it only through rows
  the live fetch path would otherwise have written.
