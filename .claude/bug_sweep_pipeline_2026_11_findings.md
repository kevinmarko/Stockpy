# Bug sweep — `pipeline/` (T4 rotation slot 5), 2026-11-25

Task T4 of `.claude/cloud_credit_buildout_plan.md`. Scope: every module under `pipeline/` (9 files, ~8k lines:
`production_steps.py`, `advisory_inputs.py`, `agentic_queue.py`, `runner.py`, `cycle_abandon.py`,
`synthetic_gate.py`, `context.py`, `base.py`), plus `main_orchestrator.py` read-only. Audited against
`docs/BUG_HUNTING_PROCESS.md` §4.E, CLAUDE.md "Performance and concurrency", CONSTRAINT #4 (never fabricate) and
CONSTRAINT #6 (fail closed, never crash the cycle), plus the slot's extra checks (write-time `should_persist`,
per-ticker dead-lettering, `asyncio.to_thread` in `async def`, `PIPELINE_STEP_TIMEOUT_SECONDS`, universe source,
sleeve/shadow/rule-arm isolation). `AgenticQueueStep` and everything that writes the Robinhood queue was reviewed
read-only. Next slot in the rotation: `api/` (running in parallel).

## Method

1. Grep pass over `pipeline/` for `async def`, `to_thread`, `wait_for`, `should_persist` / `is_cycle_synthetic`
   / `is_cycle_abandoned`, per-symbol `for` loops, `Store(` constructions, clamps, `.std()`, `fillna(0`,
   `global` / module singletons and locks.
2. Hand review of `runner.py`, `cycle_abandon.py`, `AsyncDataFetchStep`, `ProcessingStep`, the forecasting
   fallback, `AdvisoryOverlayStep`, `AgenticQueueStep` (read-only), `BrokerExecutionStep` and the four sleeve /
   shadow steps, and `advisory_inputs.py` (universe build, macro DTO, bars/fundamentals pre-fetch,
   `build_context_extras`). One parallel read-only review of `production_steps.py` 1900-4380 (feeds, ratings,
   `StrategyEvalStep`), whose candidates were then re-checked by hand.
3. **Every candidate was re-checked by hand** against the code and its callers. **CONFIRMED** = reproduced by a
   failing regression test with the trigger reachable from production code. **PLAUSIBLE** = wrong-shaped, but
   no reachable production trigger shown, impact negligible, or the fix needs an operator decision.

Severity uses the SOP §2 tiers: S1 Critical, S2 High, S3 Medium, S4 Low.

## Confirmed

| # | Where | Finding | Sev | Evidence | Status |
|---|-------|---------|-----|----------|--------|
| F1 | `pipeline/production_steps.py` `_apply_fmp_analyst` (no-data sentinel branch) | A failed FMP analyst fetch (outage, 429, rejected key: `fetch_analyst_snapshot` returns `{}` for every failure, same as "no coverage") writes an all-NULL `source="fmp-no-data"` row dated today. `get_analyst_snapshot` returns the newest row, so the sentinel **shadows the last real consensus** (`Analyst_Target_Consensus` / `_Upside` / `Analyst_Grade_Score` go NaN) and the cadence gate treats the symbol as fresh for `FMP_ANALYST_REFRESH_HOURS`, so nothing retries. The forward-only `analyst_history` archive keeps a fabricated "no coverage" observation for a covered symbol (CONSTRAINT #4). The earnings feed already got this fix (`strict=True`, no sentinel on failure). `FMP_ANALYST_ENABLED` defaults on. | S3 | Regression test on a temp store: real row dated yesterday, fetch returns `{}` → before: newest row is the sentinel, consensus column NaN. | Fixed (see fix log) |

## Plausible: recorded, not fixed

| # | Where | Finding | Sev | Why only plausible |
|---|-------|---------|-----|--------------------|
| P1 | `pipeline/runner.py` `AsyncPipelineRunner.run` (async branch); `BrokerExecutionStep.run` | Only **sync** steps are bounded by `PIPELINE_STEP_TIMEOUT_SECONDS`; async steps are awaited with no bound. The four sleeve/shadow steps bound themselves, but `BrokerExecutionStep` (`await main_orchestrator._execute_broker_orders(...)`, which paces orders with `inline_pacer.wait_for_slot()`) and `AsyncDataFetchStep` have no step-level timeout, and the daemon's `loop.run_until_complete(coro)` has no cycle bound either. | S3 | Every inner call found has its own timeout (FMP requests, `DATA_FETCH_TASK_TIMEOUT_SECONDS`, the ext-quote cycle budget), so no reachable hang was shown. Adding a step bound would cancel main_pipeline's paper order loop mid-way (`_execute_broker_orders` already handles `CancelledError` by writing no decisions); choosing that bound for a paced order loop is an operator decision. |
| P2 | `production_steps.py` `StrategyForwardTestStep` / `ModuleSleeveStep` | `asyncio.wait_for(...)` with no `stop` event (unlike `RuleShadowStep` / `RuleArmSleeveStep`). On the step's own timeout the coroutine is cancelled, but an in-flight `asyncio.to_thread` call finishes, and `may_persist` stays True because the step timeout does not abandon the cycle. | S4 | Cancellation stops the coroutine at its next `await`, so at most the one in-flight thread call completes (a quote fetch or SOD write); the runner's `close_cycle` follows. No extra order path shown. |
| P3 | `AsyncDataFetchStep.run` | Sync I/O on the event loop: `build_universe_detailed(...)` (watchlist/scan files, three paper/shadow DB reads, agentic holdings JSON), `_mark_data_refreshed()` (file write), `GlobalKillSwitch().is_active()` (file read). | S4 | The cycle runs on its own loop (`_run_cycle_coroutine`) with nothing else scheduled at that point, so the block delays only the cycle itself. |
| P4 | `advisory_inputs.py` `build_context_extras` excursion loop (~1380-1412) | One `get_trade_history(sym)` SQLite query per symbol where `get_trade_histories_batch` exists, and only that call is inside the per-symbol `try`; an exception from the rest of the body (e.g. `float(_latest["entry_price"])`, `_d["Close"]`) drops **every** symbol's excursion via the outer `except`. | S4 | `entry_price`/`entry_ts` are NOT NULL columns, `calculate_edge_ratio` never raises, and the bars frames always carry `Close`; no reachable per-symbol raise. Advisory (real-money queue) input, so left for the operator's session. |
| P5 | `production_steps.py` insider feed (`mark_insider_fetched` on a falsy fetch) — **Fixed 2026-11-25** (`docs/known_issues/insider_feed_stamp_on_failed_fetch_2026_11.md`) | `fetch_insider_stats` returns `[]` on every failure, so an outage stamps "fetched" and suppresses retries for `FMP_INSIDER_REFRESH_DAYS` (7). | S4 | Unlike F1 the stamp shadows no data (the archive is read back in full), so the cost is a 7-day-late refresh. A clean fix needs a strict mode in `data/fmp_feeds_market.py` (outside this slot). |
| P6 | `production_steps.py` `_record_symbol_ratings` (`is_held`), `_apply_symbol_rating_columns` — **Fixed 2026-11-25** (operator chose an additive `held_known` column; `docs/known_issues/symbol_rating_unknown_holding_recorded_not_held_2026_11.md`) | With the Robinhood snapshot unknown, `Robinhood Shares` is NaN and `is_held` is recorded as `False` (a fabricated "not held", CONSTRAINT #4). | S4 | Both drop-time readers subtract the live held set (`data/portfolio_sync.py:993,1116`), so a held name is dropped only if the live held set is also unknown at that moment. Changing what the ratings table records alters the streak semantics: operator decision. |
| P7 | `production_steps.py` `_apply_sector_selection` → `record_correlations` — **Fixed 2026-11-25** (`docs/known_issues/sector_selection_write_ignores_abandon_2026_11.md`) | A durable correlation-store write with no `should_persist` / `_writes_blocked()` check (every other write in `StrategyEvalStep.run` has one). | S4 | Gated by `SECTOR_SELECTION_ENABLED` (default off). |
| P8 | `production_steps.py` analyst/earnings/insider/correlation feeds | 2-3 SQLite reads per symbol per cycle (`latest_*_as_of`, `get_*`). | S4 | Per-symbol work by nature, stores built once; a bulk read is an optimisation, not a §4.E defect. |

## Operator items (real-money paths, reviewed read-only)

| # | Where | Finding | Sev | Proposed fix / evidence |
|---|-------|---------|-----|------------------------|
| O1 | `AgenticQueueStep._write_shadow` | The shadow path checks `cycle_skip_reason` (stopped / synthetic / overlay not ok) but not `is_cycle_abandoned`, and has no ownership token, so an AgenticQueueStep thread left running after a step timeout can still write `OUTPUT_DIR/shadow/` files. Primary mode (live since 2026-10-12) is token-guarded (`claim_queue_writer` / `is_current_queue_writer` / `commit_guard`) and unaffected. | S4 | Add `if is_cycle_abandoned(ctx): return "the cycle was abandoned"` to `cycle_skip_reason`. Only matters if the mode goes back to `shadow`. |
| O2 | `advisory_inputs.build_macro_dto` | Neutral defaults (VIX 18, OAS 3.5, curve 0.5, Sahm 0.0) when FRED is missing or the build throws. `data_unavailable=True` forces the kill switch on. | — | Already tracked: `docs/known_issues/advisory_invented_macro_defaults_2026_11.md` item 4. No new action. |

## Checked and clean

- Universe: `AsyncDataFetchStep` takes it only from `build_universe_detailed` (which goes through `compute_tracked_universe`); the MockDataEngine fallback universe is synthetic-gated.
- Synthetic / abandoned gating: `BrokerExecutionStep`, `RuleShadowStep`, `RuleArmSleeveStep`, the forward-test and module sleeves, `StateSnapshotStep`, the forecast writers (`persist=... and not is_cycle_abandoned`) and the `StrategyEvalStep` writes (`_writes_blocked()` at write time) all check at write time; the inner sync runner stops on abandonment.
- Per-ticker dead-lettering: `ProcessingStep` fundamentals DTOs, the forecasting worker, the `StrategyEvalStep` loop, `AdvisoryOverlayStep._eval_one`, `fetch_bars_for_universe`, `fetch_fundamentals_for_universe`.
- Locks: `get_macro_engine` (locked lazy init), `cycle_abandon_event` (double-checked lock), `agentic_queue` owner token and clean-push day (locked).
- Sleeve / shadow / rule-arm isolation: the pipeline passes their own `strategy_id`s and never writes them to `transactions_store`; Kelly and the scoring Edge Ratio read `filter_model_trades(...)`.
- `_apply_real_position_sizes`: a held row with NaN price gives one NaN row, but `calculate_portfolio_heat` returns NaN on any NaN `position_size`, so heat fails closed.
- `_apply_portfolio_gross_cap`, `_compute_xsec_momentum`, the forecasting fallback sigma: NaN / non-positive guarded.

## Fix log

| # | Commit | Regression test | Write-up |
|---|--------|-----------------|----------|
| F1 | `fix: analyst failure sentinel` (this branch, commit after the findings commit) | `tests/test_production_steps_analyst_failure_sentinel.py` (2 of 4 failed before, all pass after; `tests/test_production_steps*.py` 150 passed) | `docs/known_issues/fmp_analyst_failure_sentinel_shadows_consensus_2026_11.md` |
