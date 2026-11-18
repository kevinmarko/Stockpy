# Walkthrough — data-pipeline review fixes (2026-11-18)

Source: an xhigh `/code-review` of the daemon's data pipeline (`data_engine.py`, `AsyncDataFetchStep`,
`HistoricalStore`, `CompositeProvider`, `fmp_client`, the macro DTO builders). It found 15 findings,
12 of them reproduced against the real code. All are bug fixes, which the step-7 freeze allows. There
are no new settings flags. Plan: `.claude/data_pipeline_review_fixes_2026_11_18_implementation_plan.md`.

Five agents worked in parallel git worktrees on disjoint file sets: Opus for the FRED/macro and
bar-store groups, Sonnet for the other three. The parent merged their branches and fixed one
cross-agent test-fake mismatch. It also pinned the stale-marker key between the producer and the
consumer, regenerated the census, liveness and command-manifest artifacts, and wrote the docs.

## 1. FRED macro snapshot (`data_engine.py`, `macro_engine.py`) — findings 1, 2, 7, 8
- `fred_series` (bounded `get_series`, sorted by date) and `fred_latest_observation`
  (`sort_order='desc'`, drops non-finite values, returns `(value, iso_date)`).
  - Before, `limit=1` with FRED's default ascending sort returned each series' FIRST observation:
    T10Y2Y 1976, UNRATE 1948, VIX Jan-1990, and Sahm likewise.
- The Sahm read is now bounded by the FRED timeout. It was the one FRED call the 2026-08 timeout fix
  missed.
- NaN or non-numeric inputs now fail closed in `macro_killswitch_data_unavailable` and
  `run_macro_killswitch`. Before, NaN compared False everywhere and fell through to "RISK ON".
- `sahm_rule_indicator` may be negative. 265 of 802 FRED readings are negative, and the old `ge=0`
  bound would have crashed every cycle once the latest value was read. NaN is still rejected.
- The UNRATE-based Sahm fallback reports "unavailable" on a NaN result. FRED's UNRATE is missing
  2025-10, so this fallback fails closed until about 2027-01.
- Tests: `tests/test_fred_latest_observation_order.py`. Every FRED fake now models FRED's ordering.

## 2. Bar store (`data/historical_store.py`, `data/market_data.py`) — findings 3, 5, 6, 9, 10, 12
- **Adjustment drift.** A gap of more than 5e-4 relative and $0.005 absolute between stored and
  fetched closes on overlapping final rows triggers a full re-backfill in one transaction. If the
  re-backfill fails, the old rows are kept and the result is marked stale.
- **Partial bars.** A last bar stored on its own date before 16:30 ET is re-fetched. This runs only
  in write mode; the clock seam is `_now_et()`.
- **Calendar.** `holidays.NYSE()` replaces the federal calendar, so Columbus Day and Veterans Day get
  their bars and Good Friday is skipped.
- **Stale marker.** `STALE_BARS_ATTR = "stale_last_bar_date"` is set when a completed session is
  missing and the provider returns nothing.
- **Window.** Calendar days are used everywhere, so the pipeline's ~361-row window and its scores do
  not change.
- **Provenance.** `bars.attrs["source"]` now drives `price_bars.source`. The repair script defaults to
  `--source fmp`.
- Tests: `tests/test_historical_store_integrity_fixes.py` (53 tests, mutation-checked). Two tests in
  `tests/test_historical_store.py` that pinned the old "today ⇒ never fetch" rule now use the clock
  seam and seed a post-close `fetched_at`. One fixture there was made a single consistent series.

## 3. FMP key and `/data/macro` (`data/fmp_client.py`, `api/data_api.py`) — findings 4, 11
- `_redact_secrets` is applied to every error message built from an exception or URL, and those
  errors are raised `from None`. A `requests` connection error quotes `?…&apikey=KEY`, which reached
  the logs and the `read_platform_logs` MCP tool. A repo grep found no other place that sends the
  FMP key.
- `GET /data/macro` returns fabricated keys as `null`.
- Tests: `tests/test_fmp_client_key_redaction.py`, `tests/test_data_api_macro_fabricated_nulls.py`.

## 4. Fundamentals fetch (`data_engine.py`, root `conftest.py`) — findings 13, 14, 10-fallback
- Empty fundamentals are recorded as `mark_no_data` on the sink; the batch dict is unchanged.
- Dividends are cached per symbol on the fundamentals TTL. `Ticker.dividends` downloads the full
  price history every time it is called.
- The store-failure fallback is tz-naive and trimmed to the store's window.
- Tests: `tests/test_data_engine_fundamentals_fetch_fixes.py`. The fixture in
  `tests/test_data_engine_fetch_concurrency.py` was dated 2025-01-01, outside the window; it now
  ends today.

## 5. Pipeline wiring (`main_orchestrator.py`, `pipeline/*`, `investyo_mcp_server.py`) — findings 15, 5, 13
- The fabricated macro keys are captured with this cycle's fetch, inside the worker thread, and are
  filled only on success. They are threaded into `run_pipeline` → `MacroStep` and preferred over the
  long-lived engine attribute, which a straggler thread could overwrite. `StateSnapshotStep` does
  the same.
- Stale frames are reported in `universe_funnel["stale_bars"]`, and the freshness marker is not
  stamped. An all-stale cycle runs as synthetic (`REASON_ALL_BARS_STALE`).
- `fund_raw_count` counts only non-empty fundamentals.
- Tests: `tests/test_pipeline_stale_bars_and_macro_report.py`. It includes a test that pins the local
  `_STALE_BAR_ATTR` to `data.historical_store.STALE_BARS_ATTR`; that module is imported lazily
  there, so the key is kept as a local copy.

## Live behavior after merge
- The kill switch and regime see real current values, so the first cycle may block BUYs
  (RUNBOOK §3.18).
- NaN macro inputs fail closed.
- Intraday cycles score on a refreshed bar.
- A split or dividend re-adjustment triggers one re-backfill per symbol.
- Columbus Day and Veterans Day get their bars.
- An all-stale cycle writes nothing durable.
- About one extra 7-bar fetch per symbol per cycle while the last bar is partial (FMP budget).

## End-to-end check (review reproductions, re-run on the merged head)
| Case | Before | After |
|---|---|---|
| 4:1 split | −75.3% one-day return | Re-backfill; worst return 0.0% |
| Second cycle, same day | Frozen at 100, zero calls | Refreshed, 105 |
| Veterans Day 2026-11-11 | No fetch; last bar 11-10 | Fetched; last bar 11-11 |
| Provider down | `attrs={}` | `attrs={'stale_last_bar_date': '2026-11-10'}` |
| 504-bar backfill read | 361 | 361 (intended calendar window) |

## Not done / follow-ups
- `execution/macro_snapshot.py` reads SAHMREALTIME from the `HistoricalStore` macro cache, which
  `fetch_macro_history` never fills. That read may always be empty; unverified.
- The fallback technical frames still carry yfinance's `Dividends` and `Stock Splits` columns.

## Review round (operator request, after the first local-ci run)
The first `local_ci --profile pr` run failed on 2 offline tests, both fixed in 7c4a646:
- **Stale `completions/investyo.zsh`.** It had not been regenerated after the command manifest.
- **The live-queue scoring-parity test.** This failure was pre-existing on `main`: the same
  PYTHONHASHSEEDs fail at bad24fb. The pipeline and the advisory path build the multifactor
  universe frame in different row orders. Float sums depend on order, so the composites differed
  in the last bit (`…116` vs `…118`) for about a third of hash seeds. `_zscore_winsorize` now takes
  its mean and std over a symbol-sorted copy.

Three independent reviewers then re-read the diff, split by file area. Each had to reproduce a bug
with a failing test before fixing it, and the parent re-ran each test against the pre-fix code.

| Area | Finding | Outcome |
|---|---|---|
| FRED/macro (Opus) | The UNRATE Sahm fallback's minimum covered t-11..t instead of the previous 12 months, so it could never go negative and understated rises (0.367 vs 0.733) | Fixed: `ma3.shift(1).rolling(12).min()`. 4 of 6 new tests fail without it |
| Bar store (Opus) | A lagging EOD feed (bars returned, none for the missing session) was never marked stale | Fixed: `_mark_if_behind` after the upsert and after a re-backfill. 7 of 13 new tests fail without it (both bar-store fixes together) |
| Bar store | A readonly store returned an empty frame on an outage while holding history | Fixed: it serves stored rows, marked stale |
| Pipeline/API (Sonnet) | `/data/macro/sentiment` read a null macro input as 0.0, so a FRED outage showed VIX 0.0 as the calmest score | Fixed: unavailable inputs are omitted and a real 0.0 is kept. 3 of 5 new tests fail without it |
| Pipeline/API | Redaction order (literal key before the `apikey=` pattern); all-stale alert wording | Hardened; both changes mutation-checked |

Open items for the operator are listed in the two known-issue docs:
- An intraday snapshot is served unmarked after its session ends when its refresh fails.
- Splices stored before this fix are not repaired.
- The `macro_regime_pit` backtest still uses the unshifted Sahm window. Changing it needs a
  harness re-run.

Pre-existing and not changed:
- `_bounded_fred_timeout` swaps the process-wide socket timeout. That is racy if two FRED calls
  overlap; none do in the pipeline.
- Non-dividend payers re-fetch dividends on the short negative-cache TTL. This is a cost only.

## Verification
`scripts/local_ci.py --profile pr` on the merged head; the table is in PR #1185.
