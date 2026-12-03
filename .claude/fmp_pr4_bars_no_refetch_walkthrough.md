# FMP PR 4: fetch only what changes in stored bar history (walkthrough)

Plan: `.claude/fmp_pr4_bars_no_refetch_implementation_plan.md`. Reference: `docs/FMP_INTEGRATION.md` §16.
Branch `fmp-pr4-bars-no-refetch`, rebased onto `origin/main` after PR 2b (#1599) merged.

## What changed, per audit item

| Item | Verified? | Change |
|------|-----------|--------|
| A1 closed-trade hourly excursion | Yes (plus: an entry older than 30 days was sliced from a truncated window) | `data/hold_window_bars.py` (new): per-trade JSON cache of the hold's 1h bars, written once the exit's session is final, empty answers kept, per-day failure latch. `evaluation_engine.py::_maybe_fetch_intraday_hold_period` serves stored holds, never requests an entry older than `FMP_HOURLY_HISTORY_DAYS`, asks entry..today. `data/market_data.py::FMPProvider.get_intraday_bars("1h")` honours `lookback_days` (capped at 30). |
| A2 beta network leg | Yes | `_stored_daily_returns`: no window-start rule; >= 252 stored returns (`_BETA_MIN_STORED_OBS`); closes after today (ET) dropped. Network leg kept for symbols the store lacks (day-cached as before). |
| A4 readonly whole-lookback fetch + unit bug | Yes, both | `historical_store.py::_serve_readonly_with_tail` (stored rows + top-up window, drift/source checked), `_READONLY_TAIL_CACHE` (one entry per symbol, 55 min, keyed to the DB's last bar), `_bar_count_for_calendar_window` on every whole-window live fetch (readonly, DB-error fallback, fallback re-requests). |
| A5 fallback re-requests | Yes | `_FALLBACK_FRAME_CACHE` one entry per symbol with `covers_from`, kept 24 h; `_fallback_window` splices a same-vendor, agreeing top-up (`_splice_same_vendor_tail`), else re-requests (bar count). |
| A6 forward-test SPY | Yes | `_default_fetch` → `eod_bar_store.daemon_read` first (new helper: offline read, else one forced single-symbol `load_frames`, per-day refusal latch). |
| A6 dual momentum | Yes | `_provider_daily_bars` → `daemon_read` first; provider fallback memoised per ET day (`_PROVIDER_FALLBACK_CACHE`). |
| A6 train_meta_labelers | Yes | `_load_store_closes` (admitted `load_frames`), `--force`, exit 75 / 1 on refusal / partial. |
| A6 ml/training_data.py | Partly. Its own store path is fine, but its `data_engine` path calls the UNCACHED `DataEngine.fetch_technical_raw` (504 bars per ticker from FMP), which `scripts/train_lgbm.py` uses. | `train_lgbm._StoreBarsDataEngine` (admitted job, same 504-bar window), `--force`, exit 75; `training_data._bars_for_universe` re-raises `NotAdmitted` / `PartialAdmission` instead of swallowing them per symbol. `scripts/retrain_models.py` (monthly, 04:00 local, the edge of the daytime window) forces both trainers. |
| A8 TTM refetch | Yes; caveat: `ratios-ttm` carries price-dependent P/E, P/B and yield | Both TTM endpoints on `_static_payload`; `ratios-ttm` stamped with the quote price and only cached when stamped; cached copies rescaled (`_refresh_cached_ratios`); outage rule counts only FRESH TTM. |
| L ledger attribution | Yes | `requests` gains `symbol`, `from_date`, `to_date`, `caller` (in-place `ALTER TABLE`); `_fmp_get` passes them; `fmp_usage.caller_label()`. |
| Coordinator 1: `evaluate_portfolio` `fetch_technical_raw` | Not real in production: the daemon passes `ctx.tech_raw` (a dict from `fetch_technical_raw_cached`, store-backed), the retrospective composer a `{symbol: stored frame}` dict, so that branch is not taken. | None. |
| Coordinator 2: `backfill_edgar_fundamentals.py` long lookback | Not real: a write-mode `HistoricalStore` tops up only; a lookback longer than the stored history serves what is stored. | None. |

## Defaults changed (paper/research behaviour; no setting added, no real-money switch touched)

* Beta: stored-close window (>= 252 returns, <= the ~806-day window) for symbols with a year stored; today
  ~400 returns instead of ~575 network returns. Display/quality-score/tail-dependency input, not Kelly.
* TTM fundamentals cached 24 h; cached P/E, P/B, dividend yield follow the fresh quote price.
* Intraday excursion: entries older than 30 days use daily bars (previously a truncated hourly window).
* Readonly bar reads: a store holding less than the requested window serves what is stored plus the tail
  (previously, when a session had elapsed, a full live window; otherwise already only the stored rows).
* Forward-test SPY / dual momentum: bar store first; forced single-symbol top-up jobs during the day.
* `train_meta_labelers` / `train_lgbm` (incl. the PWA Models-tab launches): refused outside bulk hours
  without `--force` (exit 75); the monthly `retrain_models` forces.
* `settings.FUNDAMENTALS_STATIC_TTL_SECONDS` description now lists the TTM endpoints.

## Tests updated because they pinned old parameters

* `tests/test_evaluation_engine.py`: two intraday classes pin the bar store clock (their 2026-06 / 2026-03
  trades are older than the 30-day hourly window today).
* `tests/test_fundamentals_bottlenecks_2026_11_24.py`: TTM moved from DYNAMIC to STATIC; the window-start
  test replaced by "a year stored is used" and "< 252 goes to the network" plus a lookahead test; quote-down
  with cached TTM is now `{}`.
* `tests/test_historical_store.py`: fallback cache is one entry per symbol; re-request is a bar count.
* `tests/test_historical_store_integrity_fixes.py`: readonly asks only the tail; DB-error fallback bar count.
* `tests/test_bar_store_latest_bar_date_lookup_error.py`, `tests/test_bar_store_scale_check_backfill.py`:
  bar-count / tail-only call pins.
* `tests/test_train_lgbm.py`: the live-engine failure is patched on `_StoreBarsDataEngine`.
* `tests/test_fmp_eod_single_store_guard.py`: the two trainers join `JOB_RUNNERS`.
* `tests/_process_global_caches.py`: five new RESETTABLE caches; root `conftest.py` isolates the
  hold-window cache dir per test.

## Coordination

PR 3 edits the dividends TTL in the same `_FMP_STATIC_ENDPOINTS` block of `data/market_data.py`: this PR
changes that block by one comment sentence, two names added to the tuple and the `_static_payload_is_cacheable`
`ratios_ttm` branch.

## Review round (batch code review of 25e584af)

Each finding was re-read against the code and confirmed real before the fix. Every regression test below
failed with only that fix reverted and passes with it.

| Finding | Fix (file:line) | Regression test |
|---------|-----------------|-----------------|
| F1 kept fallback frame vs the next hour's top-up: today's in-progress bar made the splice disagree, so the whole window was re-requested every intraday cycle | `data/historical_store.py:6138` `_first_unsettled_bar_date`; `:6146` `_splice_same_vendor_tail(..., kept_stored_at)` drops the kept rows dated on or after the first bar not final when kept (out of the agreement check; the tail serves them); `:5304` `_fallback_window` passes the kept entry's stored time (`_fallback_frame_cache_reusable` now returns `(stored_at, frame)`) | `tests/test_fmp_pr4_readonly_tail.py::TestFallbackTailReuse::test_a_frame_kept_mid_session_is_extended_by_the_next_hours_top_up` (before: 4 calls, the whole window again); `..._still_refuses_a_rescaled_final_history` (a re-adjusted final bar still re-requests) |
| F2 a readonly tail with today's partial bar, cached at 15:45 ET, was served unmarked until ~16:40 | `data/historical_store.py:6225` `_in_progress_bar_now_final`; `:6264` `_readonly_cache_get` drops such an entry once its day passes the 16:30 ET cutoff | `tests/test_fmp_pr4_readonly_tail.py::TestReadonlyTail::test_a_tail_holding_todays_in_progress_bar_expires_at_the_final_cutoff` (before: no second call at 16:35) |
| F3 `train_meta_labelers` substitutes synthetic series for symbols the store could not serve | Not fixed here: open PR #1589 (sweep group B, sw198) fixes exactly this and merges right after this PR | (in #1589) |
| F4 the per-symbol retry in `ml/training_data.py` swallowed `NotAdmitted` / `PartialAdmission` into empty frames | `ml/training_data.py:128` `_bars_for_symbol` re-raises `_is_fmp_admission_refusal` (`:143`, now also `JobStopped`) | `tests/test_fmp_pr4_daemon_history_reads.py::TestTrainersReviewRound::test_per_symbol_retry_does_not_swallow_a_refusal` (before: no raise) |
| F5 `_StoreBarsDataEngine` trained on the reduced universe when the job stopped part-way (`job.complete` is about admission only and stays True after a `_StopJob`) | `data/eod_bar_store.py:244` `JobStopped`; `:140` `_PER_SYMBOL_FIXED_CAUSES`; `:1760` `_is_per_symbol_cause`, `:1768` `job_stop_cause` (a `not_fetched:` cause that is not a per-symbol `_SymbolFailed` cause, or `store_unavailable:` / `refused:`, is a stop); `scripts/train_lgbm.py:553` raises it; `:797` `main` exits 1. Isolated per-symbol failures (404, dead parameter value, malformed answer) are still dropped and logged | `...::test_a_job_stopped_by_an_outage_refuses_to_build_a_partial_panel`, `...::test_cli_exits_nonzero_and_writes_nothing_when_the_job_stops` (before: no raise; the CLI went on to the registry write), `...::test_an_isolated_symbol_failure_is_dropped_and_the_rest_served`, `...::test_job_stop_cause_classifies_reasons` |
| F6 a final hold was saved from a frame that did not reach the entry or the exit (frozen forever, an empty slice as "definite empty") | `data/hold_window_bars.py:132` `frame_covers_hold` (first bar at/before the entry or on an earlier ET date; last bar at/after the exit or on a later ET date); `evaluation_engine.py:153` a frame that does not span the hold is neither used nor stored and is latched like a failed fetch (daily bars) | `tests/test_fmp_pr4_hold_window_bars.py::TestCoverage` (three call-path tests failed before; `test_coverage_rule` unit) |
| F7 a cached ratios-ttm rescaled across a split: P/E, P/B, yield off by the split factor for up to 24 h | `data/market_data.py:885` `_RATIOS_RESCALE_MAX_MOVE = 0.25`; `:1355` `_ratios_stamp_moved_too_far`; `:1854` `get_fundamentals` refetches (`_static_payload(..., refresh=True)`, `:1218`), re-stamping the cache; `:1340` `_refresh_cached_ratios` drops the three fields past the bound (refetch failed) | `tests/test_fmp_pr4_ttm_static_cache.py::test_a_split_sized_move_refetches_ratios_instead_of_rescaling`, `::test_a_split_sized_move_with_the_refetch_failing_drops_the_price_ratios`, `::test_rescale_bound_unit` |
| F8 a zero/negative quote price was stamped and the payload cached, pinning NaN ratios for 24 h | `data/market_data.py:905` `_stamp_quote_price` stamps only `_usable_price` (finite, > 0); `:1290` cacheable only with a usable stamp | `tests/test_fmp_pr4_ttm_static_cache.py::test_a_non_positive_quote_price_is_not_stamped_or_cached` |

Test changed because its fixture no longer spans the hold: `tests/test_evaluation_engine.py`
`TestCalculateEdgeRatioIntradayOptIn._hourly_history_with_wider_extremes` gains one bar before the entry and
one after the exit (outside the hold, extremes unchanged); `tests/test_fmp_pr4_hold_window_bars.py`'s
"definite empty" test now uses a frame that spans the hold with no bar inside it.

Defaults changed by this round: none (no setting added). Behaviour: a cached ratios-ttm is refetched instead
of rescaled after a > 25% price move; an hourly hold frame that does not span the hold falls back to daily
bars; a stopped bar store job ends an LGBM training run with exit 1.

