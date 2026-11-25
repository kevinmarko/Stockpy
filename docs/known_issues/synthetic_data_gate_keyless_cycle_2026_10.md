# Synthetic-data gate missed keyless and injected-Mock cycles (2026-10)

**Status: fixed and live (PR #1142 `synthetic-data-gate-keyless` and the inner-writer follow-up PR #1149, both merged 2026-11-13; running since the 2026-11-19 13:21 ET daemon restart).
Checked 2026-11-20: `FRED_API_KEY` is set, and both daemon starts on 2026-11-19 log `data_engine=DataEngine`, so the keyless path was not live. The empty-fetch fallback did fire
on 2026-11-16 13:32 ET (CRITICAL `SYNTHETIC DATA` line in `investyo.log`) and the cycle wrote nothing, as designed.** Found 2026-10-12 during step 5.4 (noted in `docs/FEATURE_TIER_HISTORY.md`, "Callers
switched off `main.py`"), planned 2026-10-29
(`.claude/synthetic_data_gate_keyless_implementation_plan.md`), approved 2026-11-13.

## Symptom

`settings.py` (the `DAEMON_AGENTIC_QUEUE_MODE` description) already promised: "In every mode a cycle
on synthetic (MockDataEngine) data ... writes nothing". The code did not keep that promise for the
most likely way a cycle ends up on synthetic data: a daemon with no `FRED_API_KEY`. In `primary` such
a cycle would write the real `execution_queue.json`, `queue_sources/advisory.json` and
`watch_state.json`, send the summary, watch and new-intent pushes, rewrite `state_snapshot.json`
(+ `history/`) and both HTML dashboards, and stamp `last_data_refresh.txt`, all on fabricated inputs.
`docs/RUNBOOK.md` §3.15 listed it as a known, unfixed gap ("keep the key set").

## Root cause

1. **The flag was set in one place only.** `ctx.context_extras["data_is_synthetic"]` was set only
   inside `AsyncDataFetchStep`'s empty-fetch fallback (the price fetch came back empty, so the step
   swapped in a `MockDataEngine`). `MockDataEngine` never returns empty bars, so a cycle that was on
   Mock from the start never reached that branch.
2. **The daemon picks its engine elsewhere.** `OrchestratorDaemon.start()` calls
   `_build_data_engine()` once and injects the engine through
   `main_orchestrator._main_body(..., data_engine=...)`. With `ctx.market` already set,
   `AsyncDataFetchStep` skipped its own (keyless) Mock branch entirely, so a fix there alone would have
   left the daemon exposed.
3. **A second Mock site with a key set.** `_build_data_engine()` also returns `MockDataEngine` when
   `ensure_fred_configured()` / `DataEngine(...)` raises, so "keyless" was not the only trigger.
4. **Only two consumers read the flag.** `AgenticQueueStep` and `BrokerExecutionStep` honored it;
   `StateSnapshotStep` and the freshness marker did not.
5. **Mixed provenance.** The advisory overlay reads bars from `data.market_data.get_provider()`, not
   `ctx.market`, so a keyless queue could carry real-looking prices on Mock macro presets and (with
   `ADVISORY_REUSE_PIPELINE_COMPUTE`) Mock-derived GARCH/forecasts. Real-looking numbers on partly
   fabricated inputs are worse than a uniform $10.
6. **The freshness marker lied.** The keyless branch fell into the real-data `else` and stamped
   `last_data_refresh.txt`, so the next interval cycle could be skipped as "fresh".

A partial mitigation existed by accident: the Mock macro preset has no `VIXCLS`, so the macro kill
switch is forced on; whether that blocks queue intents depends on `MACRO_REGIME_GATE_ENABLED`. It
never covered `advisory.json`, `watch_state.json`, pushes or the snapshot.

## Fix

- `data_engine.is_synthetic_provider(engine)`: the one decision, `isinstance(engine,
  MockDataEngine)` (positive identification, so test doubles stay "real").
- `AsyncDataFetchStep` calls it on the engine the cycle actually uses, right after the engine is
  resolved, so one call covers the standalone keyless branch, the daemon-injected engine (keyless or
  after a failed FRED check) and any injected engine, in all three modes. The empty-fetch fallback
  keeps setting the same flag (reason `empty_price_fetch`; the engine case is `mock_engine`).
- `pipeline/synthetic_gate.py` holds the flag/reason keys and `mark_cycle_synthetic()`: one CRITICAL
  log line and one deduplicated CRITICAL alert (`send_alert("CRITICAL", ...,
  dedup_key="synthetic_data_cycle")`) per cycle.
- Consumers: `AgenticQueueStep` (all modes: no summary push, watch engine, `advisory.json`, queue or
  shadow copy), `BrokerExecutionStep` (no paper order), `StateSnapshotStep` (new: no snapshot,
  `history/`, dashboards or payload print) and the freshness marker (new: not stamped).
- The run stays `succeeded` (the `GET /status` contract is frozen); `_main_body_impl` puts a message
  starting `SYNTHETIC DATA` into the run's progress, which reaches `RunRecord.progress["message"]` and
  `GET /run/{id}/status`. `_build_daily_summary` adds a warning line. The daemon logs an ERROR at start
  when its engine is synthetic and the queue mode is not `off`.
- `scripts/step5_4_verify_cycle.py` checks for synthetic data before the snapshot (exit 4, not 3) and
  no longer claims the snapshot was overwritten. The MCP `generate_html_report` tool reports a
  synthetic run as "report not refreshed" and names it from the progress message.
- Tests: `tests/test_synthetic_data_gate_keyless.py`; Mock-cycle tests that need outputs opt in via
  `tests/_synthetic_outputs.py`. The alert is stubbed suite-wide by
  `conftest.py::_stub_synthetic_cycle_alert_in_tests`.

## Follow-up: the inner writers (fixed 2026-11-13, branch `synthetic-data-gate-inner-writers`)

The first fix left the durable writers inside `RunPipelineStep` ungated, because
`main_orchestrator.run_pipeline` builds its own inner `RunContext` and the flag never reached it.
A full audit (`.claude/synthetic_data_gate_inner_writers_walkthrough.md`) found more than the four
writers named here before, and two that were worse than "adds fake rows":

- `ForecastTracker.update_actuals` stamped the synthetic $10 price onto REAL past forecasts as their
  realized actual (corrupting skill weights and the naive gate), on top of the $10 forecast rows.
- `HistoricalStore.get_macro()`'s top-up upserted `MockDataEngine.fetch_macro_history()`'s
  fabricated VIX/T10Y2Y series into `macro_history` under `source="fred"`, which later real cycles
  read for the HMM until the next refresh.
- Also: forecast model-cache artifacts (opt-in persistence; a Mock-trained model would be reloaded by
  real cycles), the warm HMM fit (kept in memory for `retrain_freq_days`), the day's PIT feature
  snapshot (one file per day, so it overwrote the real one), `dead_letter.json` incl. its "cleared"
  rewrite, cap-audit and symbol-rating rows, the sizing-cap alert, and the advisory overlay's own
  forecast-ledger rows.

Fix: `RunPipelineStep` passes `data_is_synthetic`/`synthetic_reason` to `run_pipeline`, which copies
them onto the inner context with `synthetic_gate.propagate_synthetic_flag` (no second log or alert).
Each writer then skips: `generate_forecast(persist=False)` (ledger writes and model saves; reads and
cached-model loads still run), `compute_hmm_risk_on_probability(persist=False)` (direct macro fetch,
HMM fitted on a deep copy), and plain `is_cycle_synthetic` checks in `StrategyEvalStep`. The advisory
overlay passes `evaluate(persist_forecast=False)`. Archives of real vendor data that do not depend on
the synthetic inputs (FMP feeds, provider fundamentals/bars, news and social sentiment, sector
correlations) are kept, with the reason for each in the walkthrough. Tests:
`tests/test_synthetic_data_gate_inner_writers.py` (every gate mutation-checked). The suite also leaked
cap-audit rows and PIT snapshots into the shared `LOCAL_DATA_ROOT`; two new root `conftest.py`
fixtures (`_isolate_cap_audit_db_in_tests`, `_isolate_pit_feature_store_in_tests`) close that.

Cleanup of anything already written by a past keyless cycle (forecast rows: `scripts/clean_forecast_ledger.py`
rule (d)) is unchanged. No tool exists for fabricated `macro_history` rows: the table's key is
`(series_id, date)`, so a later real top-up overwrites them only on dates FRED itself returns, and a
Mock-only date (a holiday, or today before FRED publishes) stays until deleted by hand.

## Finding what a past keyless cycle left behind (2026-11-15)

`python scripts/audit_synthetic_data_leftovers.py` (READ-ONLY: SQLite `mode=ro`, logs only read) reports:

1. every daemon start line and which data engine it used (`data_engine=MockDataEngine` means that whole
   daemon run was synthetic);
2. forecast-ledger rows whose `actual_price` is exactly `10.0`, the `MockDataEngine` close, which
   `clean_forecast_ledger.py` rule (d) cannot see because it checks forecast prices only. A forecast far
   from $10 makes the row near-certain; a forecast near $10 is reported as ambiguous;
3. `macro_history` values equal to `MockDataEngine.fetch_macro_history()`'s fixed-seed series (real FRED
   values have 2-3 decimals, the generated ones are full-precision floats);
4. `sizing_cap_events` rows that are leaked test runs rather than daemon cycles, reported as "likely":
   a cycle_id that is not an ISO timestamp (the daemon writes only those), a cycle with fewer than
   `--min-cycle-rows` (default 10) rows (live daemon cycles have 26+, a test run's one or a few), or a
   cycle seconds from another one.

Log files are streamed in full (the 465 MB `stack_daemon.log` included, whose oldest lines are the
pre-gate ones), and the main checkout's `output/` is scanned too when the script runs from a worktree.

Sections 5-8 (2026-11-25: risk-gate fixture lines, frozen snapshot macro values, `source=test` rows, `forecast_errors` duplicate density, each with an earliest clean date, plus `--out` JSON manifest) are described in `live_record_test_fixture_contamination_2026_11.md`.

It changes nothing; cleanup stays a separate, explicit step.

## Module-scoped test fixtures still leaked (fixed 2026-11-15)

The two isolation fixtures added with the follow-up are per-test, and pytest builds module-scoped
fixtures first. `tests/test_orchestrator_e2e.py`'s module-scoped `orchestrator_run` (which opts back into
synthetic-cycle writes) therefore ran before either redirect: every test run wrote one
`sizing_cap_events` row into the real `quant_platform.db` and overwrote today's real
`ml_feature_cache/features_<YYYYMMDD>.parquet`. Measured by diffing `LOCAL_DATA_ROOT` around a run of
that one file. A session-scoped baseline in the root `conftest.py`
(`_session_baseline_store_isolation`) now redirects the cap-audit DB before any module fixture runs
(the PIT cache is covered by the `LOCAL_DATA_ROOT` redirect below);
`tests/test_audit_synthetic_data_leftovers.py::TestModuleScopedFixturesAreIsolated` pins it (fails
without the fixture).

The same before/after diff of a full offline run then found two more implicit-default writers with no
isolation at all: a bare `RlhfCalibrationStore()` added one `rlhf_calibration_proposals` row to the real
DB per run, and `data.portfolio_sync._CACHE_PATH` (built from `LOCAL_DATA_ROOT` at import) rewrote the
real `robinhood_cache/sync_report.json`. `_isolate_rlhf_store_and_sync_report_in_tests` redirects both per
test and the session baseline covers them for wider-scoped fixtures.

Follow-up (2026-11-15, review of #1158): patching writers one at a time leaves the next new store
exposed, so the root `conftest.py` now also sets `LOCAL_DATA_ROOT` to a temp dir as an environment
variable before any import, the way it already did for `OUTPUT_DIR`. It is overridden even when the
shell exports a value, since that value is usually the real root. The per-store fixtures stay as a
second layer. That redirect does not reach a store that hardcodes `~/.stockpy_local` (the
runtime-flags store, which has its own `INVESTYO_RUNTIME_FLAGS_PATH` override and is now in the session
baseline too) or an explicit `DATABASE_URL` in `.env` (why the cap-audit and RLHF DB redirects stay).
Each pytest process removes its temp root at exit. The same review made the audit script read rotated logs (`investyo.log.1`..`.5`), order
daemon starts by their timestamp, report an unreadable or locked database instead of raising, and
exit 2 whenever no database check ran.

## Still unverified

- Whether the live daemon has `FRED_API_KEY` set (so whether anything was ever exposed). The operator
  check: the daemon start log line `OrchestratorDaemon started: engines warm, data_engine=...` should
  say `DataEngine`, and no `SYNTHETIC DATA` lines should appear.
- That every snapshot reader (Pilots API, retrospective, webapp) renders a stale-but-real snapshot
  sensibly during a long keyless period; none of them gets a new shape.
- A future engine that fabricates data but is not a `MockDataEngine` would not be caught;
  `tests/test_synthetic_data_gate_keyless.py` classifies every data provider by AST so a new one
  fails the suite until it is classified.
