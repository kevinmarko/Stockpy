# Sweep group B: honesty, sizing and data-correctness fixes (2026-11-30)

An automated code-review sweep produced these findings and a second pass confirmed them. Each was
re-checked against the code before it was fixed; all 19 were real and all 19 are fixed. Every fix has a
regression test that fails on the pre-fix code (each was revert-checked: the test was run against the
`origin/main` copy of the changed file and failed).

Plan, task list and walkthrough: `.claude/sweep_fixes_honesty_sizing_{implementation_plan,task,walkthrough}.md`.

## Defaults and behavior that change on `git pull`

- **Sizing (paper):** cap-aware escalation (`SIZING_CAP_ESCALATION_ENABLED`, on by default) stops halving a
  name once its original ceiling stops binding (sw075). Per-strategy Kelly sizes an all-losing strategy at 0
  instead of a full vol-target weight (sw076; no production caller passes a `strategy_id` today).
- **Meta-labelers:** the bootstrap refuses a `deployable: true` registry row whose `artifact_file` does not
  name the loaded pickle (sw074). A row with no `artifact_file` is now not deployable.
- **Quick Trade:** a frozen or undated quote now rejects the order (sw219).
- **`POST /agentic/watch`:** no longer refused while `WATCHLIST` is set (sw206).
- No setting was added and no default value changed.

## Findings

| ID | Where | Root cause | Fix | Status |
|----|-------|-----------|-----|--------|
| sw075 | `sizing/position_sizer.py`, `sizing/cap_audit_store.py` | Escalation set `was_capped=True` whenever it reduced a weight; the audit log records `was_capped` and `get_consecutive_capped_cycles` counts it, so escalation extended its own streak and kept halving a name after the original cap stopped binding. | `was_capped` stays the PRE-escalation capped state; escalation is still reported as `binding_constraint="escalation"` / `escalation_applied`. Multi-cycle test with a real in-memory `CapAuditStore`. | Fixed |
| sw255 | `cache/cache_store.py::get_history_incremental` | A delta fetch returning `None` (failed) fell into `merged = cached_df`, which was persisted with `last_fetched_at=now`: the failure was cached as fresh for the cadence TTL (~20 h). | Return the cached series without persisting, so the next call retries. An empty (not None) delta still counts as "no new bars". | Fixed |
| sw205 | `pilots/scoring.py` | Default snapshot/history paths were CWD-relative `output/...` literals; callers that pass no path (`pilots/simulation.py`, `api/data_api.py`, `api/metrics_api.py`) read whatever `output/` the process CWD had. (`weekly_digest` and `validation_trend` already received explicit paths from the API.) | Resolved at call time from `settings.OUTPUT_DIR`. | Fixed |
| sw268 | `scripts/cleanup_pit_fundamentals_noise.py` | The corrected set only holds filed dates `>= --since`, but the stored-date SQL had no lower bound, so every genuine EDGAR row older than `--since` was flagged and `--apply` deleted it. | Stored rows read with `report_date >= since`, and a pre-`since` date is never flagged. RUNBOOK §3.32 tells the operator how to check for and repair rows a pre-fix `--apply` deleted. | Fixed; past damage needs the operator check |
| sw198 | `scripts/train_meta_labelers.py` | A live run replaced any symbol whose fetch failed (or had < 200 bars) with `_synthetic_price_series`; the synthetic guard only checked `force_synthetic`, so the model was saved to the shared models dir and its registry row written. | A live run drops those symbols (logged); the synthetic panel is used only with `force_synthetic`. A run with no live data trains nothing. | Fixed |
| sw199 | `scripts/train_meta_labelers.py::compute_cpcv_metrics` | CPCV of 21-day triple-barrier outcomes passed no horizon, step or freq: annualized as daily (Sharpe ~sqrt(21) too high) and overlapping outcomes counted as independent in the DSR. | `return_horizon_days=21`, `freq=horizon_annualization_freq(21)` (12), `sampling_step_days=1` (CUSUM events can be one day apart; the most conservative overlap), as `scripts/train_lgbm.py` does. | Fixed; flags may change at the next retrain |
| sw003 | `processing_engine.py::compile_dashboard` | `get('Price_Fund', 0)` / `get('Price_Tech', 0)`: no price became `Price=0`, and a NaN `Price_Fund` fell through to whatever `Price_Tech` was (0 included). | First positive finite of the two, else NaN. Downstream: the forecasting guards (`ForecastingStep`, `ForecastingEngine.prefetch_ledger`/`generate_forecast`) used `not price or price == 0`, which lets NaN through, so they now check positive-finite; the other `Price` readers already use `_positive_finite`/`_finite_or_none` or NaN-safe math. | Fixed |
| sw076 | `sizing/kelly.py::estimate_win_rate_and_payoff_per_strategy` | With >= MIN_TRADES trades and zero wins it returned `b=NaN`; `kelly_sizing_for_strategy` read that as cold start and returned a full vol-target weight. | Losses but no wins: `avg_win = 0`, so `b = 0` and Kelly 0, the aggregate path's convention. No losses still means `b` undefined. | Fixed |
| sw077 | `ml/triple_barrier.py::apply_triple_barrier` | An event whose vertical-barrier deadline was past the last bar got label 0 (a timeout that was never observed). | Such an event with no barrier touched is omitted (incomplete). One that already touched a barrier keeps its label. `build_meta_label_target` never sees the dropped events. | Fixed |
| sw074 | `ml/forecast_backfill_registry_bridge.py`, `ml/meta_bootstrap.py` | The pickle was saved before the registry update; a failed update left the newest (unvalidated) pickle under the previous run's `deployable: true`, and bootstrap loads the newest pickle. | The bridge deletes its pickle when the update fails. `MetaLabeler.load` records the pickle's filename and `_is_deployable` requires the row's `artifact_file` to name it (fail closed; applies to the AFML rows too, whose trainer has the same save-then-update order). | Fixed |
| sw217 | `pilots/paper_broker.py::get_positions` | `GET /pilots/paper-broker/positions` ignored `mark_is_estimated` and served cost-basis fallback marks as live prices. | Price, value and unrealized P&L null and `unpriced: true` for such rows (every row carries `unpriced`). `webapp/src/api/types.ts` and `mock.ts` updated; the lab ledger panel renders "—". | Fixed |
| sw219 | `pilots/paper_equity_order.py`, `pilots/price_provider.py` | Quick Trade filled at whatever `get_latest_quote` returned, including a frozen FMP quote. | New `get_checked_quote` applies the marking path's rule (`_stale_quote_cutoff`/`_quote_staleness`, yfinance fresh-trade fallback when enabled); a stale or undated quote rejects with the reason. | Fixed |
| sw080 | `investyo_mcp_server.py::trigger_forecasting` | Called `evaluate()` without `persist_forecast=False`, so an ad-hoc MCP forecast appended forecast-ledger rows. | Passes `persist_forecast=False` like `get_recommendation`. | Fixed |
| sw081 | `investyo_mcp_server.py::update_universe_tickers` | Seeded from `.env` only (`"[]"` when unset), so an `add` wrote a one-symbol list over the default universe; never synced the runtime-flags override; message said "active universe". | Seeds from `settings.DEFAULT_TICKERS`; syncs a stored override via `runtime_flags_writer.sync_override_after_env_write`; the message says `DEFAULT_TICKERS` is only the empty-universe fallback. | Fixed |
| sw086 | `macro_engine.py::calculate_fama_french_alpha` | On a fetch failure it regressed on random synthetic factors (and `np.random.seed(42)` reseeded the global RNG); monthly factors were forward-filled onto daily returns. | Fetch failure or no `pandas_datareader`: NaN outputs plus `unavailable_reason`. Daily returns are compounded to calendar months (partial months dropped) and regressed on the monthly factors. The synthetic helper uses a local generator. No production caller. | Fixed |
| sw215 | `pilots/retrospective_composer.py`, `pilots/retrospective_narrative.py` | Excursion is not bridge-gated any more (it is measured from the trade's own fields), but the narrative got `bridge_reached=(bridge_status == "bridged")` and said "did not reach evaluation bridge" for measured trades. | `bridge_reached` comes from the excursion record (always True); the dict-input path prefers the excursion record's value over `bridge_status`. | Fixed |
| sw216 | `pilots/retrospective_composer.py` | `None` qty / entry / exit / realized P&L coerced to 0.0 (paper and transactions-store paths). The paper columns are `NOT NULL` in a fresh schema, but an older table or repaired row can hold NULL. | Kept as None, so `retrospective_insights._extract_pnl` excludes the trade as unmeasurable. | Fixed |
| sw206 | `pilots/watchlist_writer.py`, `api/pilots_api.py` | The Watch action was refused (409) whenever `settings.WATCHLIST` was set, citing the archived `main.py` precedence; the live builder unions `WATCHLIST` with `watchlist.txt`. The fetch-failure drop warning made the same wrong claim. | Refusal removed (the exception class is kept for old `except` clauses). The drop warning names only dropped symbols that are also in `WATCHLIST`. | Fixed |
| sw226 | `Gravity AI Review Suite.py` (step 29) | The alerting audit popped `os.environ['NTFY_TOPIC']`, but `notify()` reads `settings.ALERT_NTFY_TOPIC`, so with a topic configured every Gravity run sent two real pushes. The source check looked for `os.environ.get`. | `settings.ALERT_NTFY_TOPIC` set to None and `urllib.request.urlopen` stubbed around the calls (restored after); the source check reads `notify()` itself (docstring stripped) for `settings.ALERT_NTFY_TOPIC` and no `Authorization` header. | Fixed |

## Operator follow-ups

- Wait for this PR before re-running `scripts/train_meta_labelers.py`, `scripts/backfill_edgar_fundamentals.py`
  or `scripts/cleanup_pit_fundamentals_noise.py` on the Mac.
- If `cleanup_pit_fundamentals_noise.py --apply` was ever run before this fix, follow RUNBOOK §3.32 to check
  for and restore deleted pre-`--since` EDGAR rows.
- After the next meta-labeler retrain, a registry `deployable` flag may flip (the CPCV numbers are now
  annualized and deflated for the 21-day horizon).
