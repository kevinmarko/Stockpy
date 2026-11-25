# Daemon cycle speed wave — measurements and findings (2026-11-25)

Branch `perf-daemon-cycle`. Read-only sources: `~/.stockpy_local/logs/investyo.log`
(`pipeline.runner — Pipeline step '<name>' finished in <s>` lines and the
`QuantTelemetry — Forecasting phases` line). The ledger was profiled on a **copy**
of `forecast_errors` made from a `mode=ro` connection into the session scratchpad;
nothing under `~/.stockpy_local` was written.

## 1. Per-step wall time, last real cycles (seconds)

`exec1` = the first `execution` step (AdvisoryOverlayStep), `exec2` = BrokerExecutionStep.
`run_pipeline` is the sum of its inner steps (macro → processing → forecasting → strategy).
Cycles from 15:13 on are back-to-back manual runs (warm caches, `data` ≈ 1 s).

| cycle start (ET) | data | macro×2 | processing | forecasting | strategy | run_pipeline | exec1 | agentic_queue | exec2 | module_sleeves | rule_arm_sleeves | snapshot |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 11-25 10:17 | 39.6 | 16.0+3.1 | 59.8 | 60.1 | 107.7 | 246.8 | 17.9 | 15.7 | 7.8 | 126.0 | 63.8 | 4.9 |
| 11-25 11:17 | 37.9 | 1.2+5.4 | 56.9 | 105.0 | 114.5 | 282.9 | 15.2 | 4.3 | 0.5 | 0.5 | 1.4 | 1.2 |
| 11-25 12:18 | 99.0 | 29.5+14.0 | 10.7 | 103.3 | 117.8 | 275.5 | 28.1 | 4.2 | 0.3 | 0.4 | 0.3 | 2.7 |
| 11-25 13:18 | 76.4 | 1.0+4.2 | 2.1 | 34.3 | 82.8 | 124.4 | 16.2 | 1.9 | 0.1 | 0.4 | 0.9 | 0.7 |
| 11-25 13:27 | 28.9 | 18.5+5.8 | 6.0 | 56.8 | 142.7 | 229.9 | 23.5 | 0.4 | 0.3 | 0.3 | 0.1 | 1.2 |
| 11-25 13:47 | 33.5 | 2.2+16.2 | 22.0 | 196.7 | 251.7 | 488.9 | 23.9 | 0.2 | 74.2 | 0.3 | 62.0 | 1.6 |
| 11-25 14:30 | 40.9 | 14.3+4.6 | 4.6 | 58.1 | 144.0 | 225.5 | 22.7 | 7.3 | 0.3 | 0.3 | 0.4 | 1.1 |
| 11-25 15:08 | 30.6 | 1.9+7.1 | 38.2 | 62.8 | 158.2 | 268.3 | 23.4 | 0.7 | 0.5 | 0.2 | 0.3 | 1.6 |
| 11-25 15:13 | 1.4 | 1.4+6.0 | 3.5 | 55.7 | 90.0 | 156.6 | 4.7 | 0.0 | 0.1 | 0.3 | 0.5 | 0.8 |
| 11-25 15:18 | 1.2 | 1.3+5.0 | 2.5 | 46.8 | 69.2 | 124.7 | 4.6 | 0.0 | 0.1 | 0.2 | 0.5 | 0.8 |
| 11-25 15:20 | 1.4 | 0.9+5.2 | 3.4 | 42.2 | 81.4 | 133.0 | 30.3 | 0.0 | 0.1 | 0.3 | 0.5 | 0.8 |
| 11-25 15:23 | 2.9 | 1.0+4.8 | 2.8 | 39.4 | 115.1 | 163.2 | 33.4 | 0.0 | 0.1 | 0.2 | 0.5 | 1.9 |

(14:07 cycle omitted: it ended inside forecasting, 212 s.) rule_shadow and forward_test
are ≤ 1.5 s in every cycle.

**Ranking:** `strategy` (69–252 s) > `forecasting` (34–212 s) > `data` (29–99 s on a
cold hourly cycle) > `exec1`/AdvisoryOverlay (5–33 s). Sleeves are ~0.3 s except the
first cycle of an ET session, when picks are made (module_sleeves 126 s, rule_arm 64 s
at 10:17).

## 2. Inside `forecasting`: the forecast-ledger lock is the critical path

`Forecasting phases` (82 symbols, 8 workers; seconds summed over workers):

| step wall | total | cnn_lstm | fits | prophet | tracker_read | tracker_write | tracker_lock_wait (contended) |
|---|---|---|---|---|---|---|---|
| 212.0 | 1688 | 360 | 25 | 41 | 748 | 501 | 1026 (886) |
| 58.1 | 443 | 225 | 16 | 7 | 110 | 81 | 148 (857) |
| 62.8 | 499 | 156 | 15 | 12 | 187 | 123 | 245 (851) |
| 55.7 | 442 | 90 | 19 | 11 | 194 | 123 | 253 (811) |
| 54.0 | 430 | 50 | 14 | 10 | 213 | 138 | 286 (816) |
| 46.8 | 371 | 44 | 13 | 10 | 178 | 121 | 241 (884) |
| 42.1 | 334 | 53 | 14 | 10 | 151 | 101 | 201 (858) |
| 39.4 | 312 | 54 | 11 | 8 | 144 | 91 | 187 (810) |

Ledger reads + writes are 70–80 % of forecasting worker time, and most of that is
waiting for `ForecastTracker._lock` (one shared sqlite connection, every statement
serialized). Lock wait ≈ 4–5 workers blocked at any moment: the ledger SQL under the
lock *is* the step's critical path, not the model fits.

### Per-symbol ledger reads (single thread, copy of the live ledger: 2,507,910 rows, 86 symbols, warm page cache)

| call (per symbol) | ms/symbol | note |
|---|---|---|
| `plan_actuals` (read half of `update_actuals`) | 46.4 | pending-row query scans the whole symbol history (~30k rows) to find ~2.1k pending rows |
| `naive_gate_stats` | 36.4 | |
| `get_skill_weights` ×4 horizons | 34.1 | |
| `mc_band_calibration` | 0.9 | |

Cause: the only general index is `(symbol, model_name, horizon_days, forecast_ts)`;
none of these queries filters on `model_name`, so SQLite can use only `symbol=?`
(`EXPLAIN QUERY PLAN`: `SEARCH ... USING INDEX idx_fe_symbol_model_horizon (symbol=?)`)
and visits every row of the symbol. 182,732 ledger rows are pending (`actual_price IS NULL`).

Candidate indexes tried on the copy (outputs of all 602 per-symbol calls compared exactly):

| index | build | DB size | plan_actuals | naive_gate | skill_weights ×4 | verdict |
|---|---|---|---|---|---|---|
| none (today) | — | 453 MB | 46.4 | 36.4 | 34.1 | |
| `(symbol, horizon_days, forecast_ts)` full | 1.85 s | +~150 MB | — | 32.4 | 27.6 | rejected: +33 % DB size for ~15 % on two reads |
| `(symbol, horizon_days, forecast_ts) WHERE actual_price IS NULL` | 0.89 s | 64 MB | 22.5 | — | — | superseded by the slimmer one below |
| `(symbol, horizon_days) WHERE actual_price IS NULL` | 1.35 s | **19.7 MB** | 18.8 | — | — | **taken** (§3.1) |

The pending backlog is bigger than the tracked universe suggests: **1,332,616 of
2,507,910 rows are pending** across 1,000 symbols (1.13 M of them from 2026-08, from
symbols no longer in the universe); 182,732 belong to the 86 currently-forecast
symbols. With the indexes the content of every result was identical; only
`plan_actuals`' row order changed (it relied on the implicit index order), so the fix
sorts the candidates back into that exact order.

## 3. Changes made

### 3.1 Partial pending-row index for `ForecastTracker.plan_actuals`

`forecasting/forecast_tracker.py`: `_PENDING_INDEX_DDL`
(`idx_fe_pending_symbol_horizon ON forecast_errors (symbol, horizon_days) WHERE
actual_price IS NULL`), created by `_ensure_table` (`IF NOT EXISTS`; one-time ~1.4 s
build on the live-sized ledger at the first non-readonly tracker construction).
`plan_actuals` sorts its candidates by `(model_name, horizon_days, forecast_ts, id)`,
the order the general index always returned them in.

Equivalence, on the copy of the live ledger (86 symbols, h = 10/30/60/90, as_of
2026-11-25 20:00 UTC): all 602 per-symbol results of `plan_actuals`,
`naive_gate_stats`, `mc_band_calibration` and `get_skill_weights` are **identical,
order-strict, exact floats** (pickles byte-identical) between old code/no index and
new code/index. Tests: `tests/test_forecast_tracker.py::TestPendingRowIndex` (plan
identical incl. dict order, with and without `check_scale`; ledger after
`update_actuals` identical row-for-row; the order test fails if the sort is removed,
checked by mutation).

Benchmark, the `plan_actuals` candidate query over the 86 symbols (this SQL runs
under the tracker's shared lock, the forecasting step's critical path):

| | SQLite VM instructions (×1000, 3 reps) | best-of-3 wall |
|---|---|---|
| before | 40,893 | 931 ms |
| after | 8,284 (4.9× fewer) | 154 ms (6×) |

Whole `plan_actuals` per symbol (incl. Python planning): 46–49 ms → 17–19 ms on
repeat runs (noisy, page-cache dependent). Expected effect on the daemon: ~0.8 s less
lock-held time per cycle single-threaded, more under the step's GIL contention. Not
measured on the live daemon in this run.

### 3.2 Tried and reverted: one skill-weights read for all horizons

A `get_skill_weights_by_horizon` (one `horizon_days IN (...)` query per symbol,
split per horizon in Python) gave identical weights for all 344 symbol-horizons under
three (window, min_obs) settings, and 30 % fewer SQLite VM instructions (29.5 M →
20.7 M). But wall time did not improve (SQL-only, 86 symbols: 2.1–3.0 s vs 1.9–3.8 s
over three runs, noise from the live daemon sharing the machine). The cost is
materializing ~671k rows (≈7.8k per symbol), not the index walk. Not committed.

### 3.3 Phase timer for `ProcessingStep` (measurement only)

`pipeline/production_steps.py::_PhaseClock`: `ProcessingStep.run` now logs one INFO line per
cycle, `Processing phases (N tech frames, M fundamentals DTOs, step wall=…s): macro_regime=…
technical=… fund_dtos=… fundamental=… compile_dashboard=… trend_vol_columns=…`. It closes the
§4 gap (the 38–60 s processing cycles could not be attributed offline). It only reads the clock:
`tests/test_processing_step_phase_timings.py` pins that `dashboard_df` is exact-equal to the
untimed call sequence, that a failing log call never breaks the step, and that a phase's own
exception still propagates. Next cycle's log line tells whether the slow part is the SNEQR
EDGAR fetch (inside `fundamental`, bounded by `PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE`,
default 60 s) or something else.

## 4. Other findings (measured from logs, not changed)

* **`strategy` is dominated by `NewsCatalystSignal.pre_compute`**: in the 15:36 cycle
  ~90 s of the 102 s step (multi-source ingestion ~1 symbol/s, GDELT in cooldown, then
  ~46 s FMP headlines + FinBERT before "scored 82 symbols"); 15:24 cycle ~65 s of 115 s.
  Both phases are already parallel and paced by the per-host shared throttles, and
  FinBERT inference is serialized by `_FINBERT_LOCK`. A FinBERT score cache would not be
  bit-identical (batch padding changes logits by ~1e-7), so not attempted.
  `HistoricalStore()` per call is already cached (0.0 ms after the first).
* **`processing` 38–60 s on some hourly cycles**: the 56 s are silent in the log right
  after the `sneqr_live_quality_facts` lines (10:18:08 → 10:19:04). The EDGAR
  companyfacts are already cached 24 h. The step has no sub-phase timing, so I could not
  attribute it offline. Next step: a phase timer like the forecasting one.
* **Session-open sleeve cycles (10:17: module_sleeves 126 s, rule_arm_sleeves 64 s)** are
  waiting on the risk gate's order rate: 9 orders at 10:22:38–40, then a ~58 s gap, 9 more,
  another ~59 s gap, 3 more. That is `PreTradeRiskGate.max_order_rate_check`
  (`MAX_ORDER_RATE_PER_MIN`) via the sleeves' rate pacer. Working as designed; see
  operator items.

## 5. Operator items / not done

Nothing below was changed: each one either alters behavior, raises concurrency, or touches the
Robinhood queue path, which this wave was told to leave alone.

1. **Forecast-ledger lock (the real forecasting bottleneck).** Every ledger read and write goes
   through one shared sqlite connection behind `ForecastTracker._lock`; 4–5 of the 8 workers are
   waiting on it at any moment. Giving read-only queries their own per-thread connection (WAL
   readers) would let reads run in parallel. That is a concurrency change, so it needs the
   operator's OK and its own plan. It is output-identical in principle (each worker reads only
   its own symbol), but the proof needs care around `batch()`'s uncommitted writes.
2. **Pending backlog hygiene.** 1.13 M of the 1.33 M pending ledger rows belong to ~900 symbols
   that left the universe in 2026-08. They are never scored again. Archiving them would shrink
   the DB and every symbol-scan, but it deletes data: operator decision.
3. **Session-open sleeve pacing (module_sleeves 126 s, rule_arm_sleeves 64 s at 10:17).** That
   is `MAX_ORDER_RATE_PER_MIN` doing its job (9 orders, ~58 s pause, repeat). Raising it is a
   rate-limit change; left alone by rule.
4. **`strategy` step / NewsCatalyst.** Dominated by per-host-throttled headline fetches and the
   serialized FinBERT. A FinBERT score cache is not bit-identical (batch padding moves logits by
   ~1e-7), so it would be a behavior change.
5. **AdvisoryOverlayStep (5–33 s).** It sizes the real-money Robinhood queue, so it was not
   touched.
