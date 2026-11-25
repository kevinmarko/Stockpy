# Efficiency review of the hot data paths (2026-11-25)

Branch `efficiency-review-hot-paths`. Scope, in review order: `data_engine.py`,
`data/historical_store.py`, `data/market_data.py`, `processing_engine.py`,
`forecasting_engine.py`, the `pilots/*.py` read helpers, `transactions_store.py`,
`data/paper_account_store.py`. Out of scope (another thread works there): `pipeline/`,
`main_orchestrator.py`, `api/`, `webapp/`, and the forecast ledger
(`forecasting/forecast_tracker.py`, branch `perf-daemon-cycle`).

## Method

Everything was measured in the cloud on synthetic data in a temp `LOCAL_DATA_ROOT`
(never the live `~/.stockpy_local`). Offline micro-benchmarks, `cProfile`, and
`time.perf_counter` best-of runs; benchmark scripts are described with each item.
The daemon-level step timings come from `perf-daemon-cycle`'s notes
(`.claude/perf_daemon_cycle_2026_11_notes.md` on that branch): `strategy` 69–252 s,
`forecasting` 34–212 s, `data` 29–99 s cold, `processing` 2–60 s.

Baseline numbers (80 symbols, 360–600 bars each):

| path | cost |
|---|---|
| `HistoricalStore.get_bars_bulk`, warm store, no top-up due | 203 ms/cycle, 2.5 ms/symbol |
| `ProcessingEngine.calculate_technical_metrics`, 81 frames | 1.7 s, 21 ms/symbol |
| `ForecastingEngine.generate_forecast`, 1 symbol, no CNN-LSTM | 0.29 s (GARCH 0.14, Prophet 0.17, fits 0.07) |
| `PaperAccountStore` per-strategy stats queries, 41 strategies, 50k orders | 351–422 ms per pass |
| `PaperAccountStore(...)` write-mode construction (2nd+ time) | 9.4 ms |
| one ORM session round trip (`SELECT 1`, file SQLite, `NullPool`) | 0.62 ms |

## Findings, ranked by measured payoff

| # | Where | Finding | Measured cost | Action |
|---|---|---|---|---|
| E1 | `data/paper_account_store.py` | `paper_orders` and `paper_closed_trades` have no secondary index. Every per-strategy read the sleeves run each cycle (`closed_trade_stats_by_strategy`, `strategies_with_orders_between`, `count_filled_buys_between`, `count_closed_trades`) and the Paper Broker list reads (`get_full_orders`/`get_full_closed_trades`, `ORDER BY timestamp/exit_ts DESC LIMIT n`, optionally `WHERE symbol=?`) scan the whole table. The tables grow with every sleeve order (40+ sleeve strategies). | 422 ms per pass at 50k orders / 10k closed trades | **Fixed** (commit 1): four `CREATE INDEX IF NOT EXISTS` in the write-mode schema init. |
| E2 | `data/paper_account_store.py::has_any_open_position` | Queries `PaperPosition.id`, a column that does not exist (the PK is `(symbol, strategy_id)`), so any call raises `AttributeError`. No production caller today, which is the only reason it has not crashed anything. | n/a (latent bug) | **Fixed** (commit 1): select `PaperPosition.symbol`. |
| E3 | `processing_engine.py::calculate_technical_metrics` | Per ticker, the SPY benchmark series is re-normalized twice (`benchmark_return_over_window` builds a tz-naive, date-normalized, de-duplicated, sorted copy of SPY; `calculate_relative_strength_momentum_slope` does the same in `_by_date`). Same input every time: per-cycle work inside a per-symbol loop. | ~4.5 ms/symbol of 21 ms | **Fixed** (commit 2): prepare SPY once per call; both helpers accept the prepared series. |
| E4 | `processing_engine.py` | The `processing` step is 38–60 s on some live cycles and the log is silent for that time (`perf-daemon-cycle` §4), so it can't be attributed. The engine has no sub-phase timing. | unattributable today | **Fixed** (commit 2, revised after #1420 merged `ProcessingStep`'s `Processing phases` timer): no second timer; one `Processing fundamentals breakdown` line splits that timer's `fundamental` phase into HistoricalStore refresh vs SNEQR seconds. Measurement only. |
| E5 | `data/historical_store.py::_nyse_sessions` | Called 2× per symbol per `get_bars` (elapsed sessions + finality check), each a `bdate_range` + holiday `isin`. Same `(start, end)` for every symbol stored up to the same date. | ~0.7 ms of 2.5 ms per symbol | **Fixed** (commit 3): `lru_cache` keyed by the normalized dates; the result is an immutable `DatetimeIndex`. |
| E6 | `data/paper_account_store.py::__init__` (write mode) | Every construction re-runs `create_all`, five `ALTER TABLE` attempts that fail by design, two `inspect` passes and the positions migration check. `HistoricalStore` memoizes the same thing per process (`_ENSURED_DB_PATHS`). | 9.4 ms per construction, ~4 constructions per cycle | Not fixed: ~40 ms/cycle, and the migration path has a lot of test-pinned behavior (Bug 6, PR 872). Recorded as follow-up. |
| E7 | `db_config.create_db_engine` | File SQLite uses `NullPool`, so every session opens a new connection and re-runs four PRAGMAs (`journal_mode=WAL` included). That is ~0.6 ms floor per query and most of what is left of E1's cost after the indexes. | 0.62 ms per session | Not fixed: `NullPool` is deliberate (patched-`sqlite3.connect` tests, file locks across worktrees). Changing it is a cross-cutting decision; recorded. |
| E8 | `processing_engine.py::calculate_technicals_vectorized` | Dead in production (only tests call it). Re-computes ATR and the return series that `calculate_technical_metrics` already computed. | n/a | Not changed: tests pin it; harmless while unused. |
| E9 | `forecasting_engine.py::generate_forecast` | Time is model fits (GJR-GARCH ~0.14 s, Prophet ~0.17 s, ARIMA/HW ~0.08 s per symbol). Prophet runs with `FORECAST_PROPHET_WEIGHT=0` on purpose (its skill keeps being measured). Nothing to cut without changing outputs. The real critical path is the ledger lock, which `perf-daemon-cycle` owns. | — | No change. |
| E10 | `data_engine.py`, `data/market_data.py` | Already per-cycle cached and bounded: bars TTL cache with copy-on-get/put (defensive copies are correct here: callers mutate), fundamentals memory + disk cache (the processing step's second `get_fundamentals` is a cache hit), dividends TTL cache, `HistoricalStore` engine/schema memo, shared per-host throttles. | — | No change. |
| E11 | `transactions_store.py` | `trades` is small (model trades only) and read once per cycle through `sizing_cycle_cache`. | — | No change. |
| E12 | `pilots/*.py` read helpers | Batched already (`enrich_closed_trades` resolves entry snapshots in one query; `paper_portfolio` prices once per load since #1413). They benefit from E1's indexes. | — | No change beyond E1. |

## Rules followed

- Every fix is output-identical, proven by a test that compares the old and new result
  on the same inputs (exact equality, NaN-aware), plus a before/after count.
- No indicator math changed; E3 only moves where the SPY copy is made (lookahead
  perturbation tests still pass).
- No concurrency limit raised, no throttle relaxed.
- Caches: E5's key is the normalized `(start, end)` dates and the NYSE calendar is a
  pure function of the year (the existing `_market_holidays` is already `lru_cache`d);
  `functools.lru_cache` is thread-safe.
- Indexes: `CREATE INDEX IF NOT EXISTS` in the write-mode schema init only.

## Results

All offline, synthetic data, this cloud container (4 cores). Best-of runs; the
processing benchmark is noisy (±5 % run to run), so its call count is given too.

| commit | item | before | after | identical-result proof |
|---|---|---|---|---|
| 1 | E1 read indexes, 41 strategies, 50k orders / 10k closed trades | 641 ms per pass | 186 ms (3.4×) | `tests/test_paper_account_store_read_indexes.py`: every read equal with the indexes present and dropped; `EXPLAIN QUERY PLAN` uses them |
| 1 | same, 5k orders / 1k closed trades | 206 ms | 159 ms | (floor is ~0.6 ms per session: E7) |
| 1 | E2 `has_any_open_position` | raised `AttributeError` | works | same test file |
| 2 | E3 SPY prepared once, 81 frames | RS helpers 346 ms profiled, 3.72 M calls | 278 ms, 3.64 M calls; step ~1.5 s either way | `tests/test_processing_engine_spy_prep.py`; plus a one-off comparison of the whole result dict against the pre-change module on 8 input sets (unsorted, NaN, tz-aware, no SPY, short SPY, SPY without Close, late listing): 0 mismatches, same exceptions |
| 2 | E4 fundamentals breakdown | step timer (#1420) shows only the whole `fundamental` phase | `Processing fundamentals breakdown`: HistoricalStore refresh vs SNEQR seconds | `test_fundamentals_breakdown_logged_at_info_for_a_batch_and_debug_for_one` |
| 3 | E5 sessions memo, warm `get_bars_bulk`, 80 symbols | 214–238 ms | 168–184 ms (~20 %) | `tests/test_historical_store_sessions_cache.py`: equal to the uncached computation over 300+ spans and 8 threads; `bdate_range` calls for 50 symbols 100 → 2 |

Honest read: none of this moves the daemon cycle by much. The cycle's big costs are
`strategy` (news ingestion + FinBERT), `forecasting` (the ledger lock, being fixed on
`perf-daemon-cycle`) and network fetches. E1 matters more over time, because the paper
tables only grow. E4 is the piece that lets the next pass explain the 38–60 s
`processing` cycles.

## Follow-ups (not done here)

- E6: memoize `PaperAccountStore`'s write-mode schema/migration work per process,
  like `HistoricalStore._ENSURED_DB_PATHS` (~9 ms per construction).
- E7: decide whether file-SQLite stores should keep `NullPool` (0.6 ms floor per
  query, four PRAGMAs per connection). Cross-cutting; needs its own plan.
- Read the new `ProcessingEngine phase fundamentals` line on the live daemon after the
  next restart: if `HistoricalStore refresh` is the 38–60 s, the per-ticker refresh loop
  is sequential and could be batched; if it is SNEQR, look at EDGAR pacing.
