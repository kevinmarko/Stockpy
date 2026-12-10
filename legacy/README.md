# legacy/

Archived code: working code moved out of the active codebase so it can be
restored if needed. Nothing in the active platform imports from here, and
pytest does not collect it (`pytest.ini` sets `testpaths = tests`). Files keep
their original relative path under `legacy/`, and the archived tests still use
the original import paths (`from risk.etf_transmission import ...`), so to run
one you need to put the moved module back first.

Add to this directory only when archiving, and record each move below.

## Forecast-ledger horizon repair script (2026-11)

Why: the 2026-11 script audit (finding w004) showed `scripts/repair_forecast_errors_horizon.py` re-corrupts the ledger. It opened a literal `~/.stockpy_local` path, built a write-mode `HistoricalStore()` and called `get_bars` (which can fetch and write `price_bars` even in its dry run), and under `--apply` rewrote `actual_price`/`squared_error` from today's dividend re-adjusted bars while ignoring `unscorable_reason`, which undoes the origin-scale scores of `scripts/rescore_forecast_ledger.py`. Its two jobs are now done by `scripts/score_pending_forecasts.py` (pending rows) and `scripts/rescore_forecast_ledger.py` (scored rows), both through `ForecastTracker`'s own rule on stored bars only. One thing the old script did that they do not: NULL an actual that was stamped before its due date. That was a one-time repair for the 2026-08 early-actualization bug, fixed in the tracker. Nothing active referenced the script (`docs/known_issues/audit_group_g_scripts_2026_11.md`).

| Moved | Why |
|---|---|
| `scripts/repair_forecast_errors_horizon.py` -> `legacy/scripts/repair_forecast_errors_horizon.py` | Superseded and unsafe (see above). It had no test. `tests/test_audit_group_g_repair_script_retired.py` pins that it stays out of `scripts/`. |

To restore: `git mv` it back, and first fix it as the audit said (resolve the DB via `db_config`, `HistoricalStore(readonly=True).read_stored_bars`, skip `unscorable_reason` rows, origin-scale rule).

## Streamlit leftovers and the `streamlit` dependency (2026-11)

Why: the Streamlit app was deleted in 2026-09, but `streamlit>=1.37.0` was still in
`requirements.txt` because two Streamlit-only helpers remained in `shared/`. Nothing active
imported either one; only their own tests and three Gravity checks did. `streamlit` is now
gone from `requirements.txt`. The packages it brought along that active code uses (`uvicorn`,
`websockets`, `pyarrow`, `pillow`, `protobuf`, ...) are pinned in their own right or come
from FastAPI.

| Moved | Why |
|---|---|
| `shared/help_widgets.py` -> `legacy/shared/help_widgets.py` | Streamlit wrappers (`explain`, `metric_with_help`, ...) around `shared/help_content.py`. The webapp renders its own help (`webapp/src/help/`). |
| `shared/progress_ui.py` -> `legacy/shared/progress_ui.py` | The Streamlit `busy(label)` spinner. The webapp has its own loading states. |
| `tests/test_help_widgets.py`, `tests/test_progress_ui.py` -> `legacy/tests/` | Their suites. |

Gravity: step 76 check C2 and step 77 checks C7 and C9 (C9 read the deleted
`legacy/streamlit_command_center/panels/` folder, so it could never pass) and step 74's soft
check 5 for `shared.progress_ui.busy` are retired, with a comment where each was.

To restore: `git mv` the files back and re-add `streamlit` to `requirements.txt`.

## Step 5.5: main.py retired (2026-10)

Why: the orchestrator daemon (`python -m desktop.orchestrator_daemon`) has been the one runtime and the real execution-queue writer (`DAEMON_AGENTIC_QUEUE_MODE=primary`) since 2026-10-12, so `main.py` and the advisory-only code that only it called were archived after the soak. One cycle is now `POST /run` (or `shared.daemon_client.trigger_run()`); `main.py --refresh-account` is gone (use the daemon's 08:40 ET scheduled login or Settings -> Brokers -> Refresh).

| Moved | Why |
|---|---|
| `main.py` -> `legacy/main.py` | The advisory cycle entry point (`run_once()`, `--interval`, `--agent`, `--refresh-account`). Replaced by the daemon. |
| `pipeline/steps.py` -> `legacy/pipeline/steps.py` | The `main.py` step classes; the daemon uses `pipeline/production_steps.py`. |
| `reporting/html_publisher.py` -> `legacy/reporting/html_publisher.py` | Wrote `output/daily_report.html` (retired). Use `daily_report_dashboard.html` or the webapp. |
| `engine/trade_signals.py` -> `legacy/engine/trade_signals.py` | Advisory push-notification sender used only by `main.py` and the agent loop. |
| `engine/advisory_agent.py` -> `legacy/engine/advisory_agent.py` | The `main.py --agent` market-hours loop. Its market-hours helpers moved to the active `shared/market_hours.py`. |
| `reporting/state_snapshot.py` -> `legacy/reporting/state_snapshot.py` | The advisory `write_state_snapshot` / `load_snapshot_diff`. The active `reporting/state_snapshot.py` is a new, smaller file that keeps only the symbol-rating helpers. |
| `scripts/com.investyo.daily-advisory.plist` -> `legacy/scripts/` | The rollback-only 08:45 launchd job. `scripts/install_schedule.command` no longer has `--with-daily-advisory`. |
| Test files whose subject was archived -> `legacy/tests/` | The suites for the modules above (they still import the original paths; restore the module first to run one). |

New active files: `shared/market_hours.py` (the market-hours helpers split out of the agent loop), with `tests/test_shared_market_hours.py` and `tests/test_main_py_archive_import_smoke.py`.

To restore: `git revert` the step 5.5 PR (puts `main.py`, the plist and the moved tests back in one step), or `git mv` the individual files back to their original paths. A rollback of the queue-writer cutover also needs RUNBOOK section 3.15's steps (set `DAEMON_AGENTIC_QUEUE_MODE` to `off`/`shadow`, reload `com.investyo.daily-advisory`).

## Step 4d: ETF volatility transmission (2026-09)

Why: the operator decided to archive it. Every ETF flag
(`ETF_TRANSMISSION_ENABLED`, `ETF_TRANSMISSION_SIZING_ENABLED`,
`ETF_TRANSMISSION_PORTFOLIO_ENABLED`, `ETF_HOLDINGS_ENABLED`,
`ETF_HOLDINGS_ISSUER_CSV_ENABLED`) was off in the live config, so the feature
never ran and removing it did not change a pipeline cycle.

Moved:
- `risk/__init__.py`, `risk/etf_transmission.py` (the package held nothing else)
- `data/etf_holdings.py`
- `tests/test_etf_holdings.py`, `tests/test_etf_transmission.py`,
  `tests/test_etf_transmission_lookahead.py`, `tests/test_etf_transmission_portfolio.py`,
  `tests/test_etf_transmission_sensitivity_sweep.py`,
  `tests/test_production_steps_etf_transmission.py`,
  `tests/test_production_steps_etf_transmission_multiplier.py`,
  `tests/test_production_steps_etf_transmission_portfolio.py`
- `tests/fixtures/nport_sample.xml` (used only by `test_etf_holdings.py`)
- `tests/test_etf_transmission_multiplier_shape.py`: new file holding the former
  section 8 of `tests/test_position_sizer.py`, which tested
  `transmission_multiplier` directly
- `webapp/src/screens/EtfTransmissionSettings.tsx` and its `.test.tsx`

The pipeline functions that called these (`_apply_etf_transmission`,
`_apply_etf_transmission_multiplier`, `_build_etf_transmission_cov_matrix` in
`pipeline/production_steps.py`) were deleted rather than moved; git history has
them. Still in the active tree until step 4f: the four `ETF_*`
`config.COLUMN_SCHEMA` columns (written as NaN), the `ETF_*` settings fields,
`size_position()`'s `etf_transmission_multiplier` kwarg, and the
`etf_holdings` table in `data/historical_store.py`.

## Step 4e: Google Sheet publisher (2026-09)

The operator decided to retire the Google Sheet output sink — the Pilots PWA
(`webapp/`) is the platform's only frontend, and nothing reads the Sheet
anymore.

- `reporting/sheet_publisher.py` → `legacy/reporting/sheet_publisher.py`
  (the `RunResult` → Sheet row mapping, `write_recommendations()`, and the
  conditional-formatting rules).
- `reporting/sheets_client.py` → `legacy/reporting/sheets_client.py` (the
  `gspread` service-account client + `SHEET_NAME`/`TAB_NAME_OUTPUT`
  constants).
- The Sheets half of `tests/test_reporting_package.py`
  (`TestSheetsClient`, `TestSheetPublisher`) → `legacy/tests/test_sheet_publisher.py`.
  The HTML-publisher tests in that file (`TestHtmlPublisher`) are unaffected
  and stayed in `tests/`.
- `tests/test_config.py`'s `TestAdvisoryColumnCoverage` (exercised
  `rec_to_sheet_row`) → `legacy/tests/test_advisory_column_coverage.py`.

`main.py` no longer imports `reporting.sheet_publisher`/`reporting.sheets_client`,
no longer calls the Sheet sink, and no longer has a Sheet2-column-A universe
fallback (`_load_tickers_from_sheet2`) — an empty `held ∪ watchlist ∪
discovered` universe now falls straight through to
`compute_tracked_universe()`'s existing `DEFAULT_TICKERS` fallback, and stays
empty if that's empty too. `pipeline/steps.py` no longer imports `SHEET_NAME`.
`requirements.txt` no longer lists `gspread`/`gspread-dataframe` (nor
`google-auth-oauthlib`, which only `gspread` needed); `google-auth` itself is
kept — it's still a transitive dependency of `google-genai` (Gemini) and
`google-cloud-language`.

**`credentials.json` is no longer used by any active code.** It was the
Google Sheets service-account key; the real-vs-mock `DataEngine` gate that
used to key off its presence was already switched to
`data_engine.live_data_configured()` (a FRED-key check) in PR #1065, before
this Sheets retirement landed. The file itself was never tracked by git and
is left alone — the operator manages it and may still hold a copy on disk,
but nothing reads it anymore.

## Step 4b: options desk (2026-09)

Per `.claude/shrink_step4_archive_implementation_plan.md`'s operator
decision to archive the options desk, 0DTE, ETF volatility transmission, the
Google Sheet publisher, and Follow-a-Pilot (PRs 4a-4f). This PR (4b) moved
the 50 modules and 50 dedicated test files below — the orphans, the
cluster-only modules, and the "still wired" modules 4a (`#1067`) already
unwired — plus deleted `conftest.py`'s `_isolate_execution_audit_db_in_tests`
fixture (its subject, `data/execution_audit_store.py`, moved with the rest).
`data/option_symbols.py` (the OCC parser + Black-Scholes pricer 4a extracted
for paper option marking) and `volatility/garch.py`/`trend_indicators.py`
(GJR-GARCH and Aroon/Coppock/Chandelier, extracted from
`technical_options_engine.py` back in step 3d) are **not** archived — both
are core, actively used by the kept equity pipeline and paper broker.

Modules (with their `legacy/`-relative path unchanged from their original
repo-root-relative path):

- `data/execution_audit_store.py`
- `execution/almgren_chriss_router.py`, `execution/dynamic_circuit_breaker.py`,
  `execution/fix_gateway.py`, `execution/multi_broker_gateway.py`,
  `execution/options_analytics.py`, `execution/options_lifecycle.py`,
  `execution/options_paper_executor.py`, `execution/options_queue_builder.py`,
  `execution/sec_rule_606_reporter.py`
- `llm/research_copilot.py`
- `ml/drl_market_maker.py`, `ml/drl_market_maker_ppo.py`,
  `ml/options_meta_labeler.py`, `ml/transformer_vol_forecaster.py`,
  `ml/vrp_premium_selling_proxy_signal.py`
- `options_ondemand.py`, `technical_options_engine.py` (both repo-root)
- `pilots/copula_stat_arb.py`, `pilots/dispersion_trading.py`,
  `pilots/earnings_crush.py`, `pilots/gamma_scalper.py`,
  `pilots/har_volatility.py`, `pilots/lob_simulator.py`,
  `pilots/multi_leg_pricing.py`, `pilots/options.py`,
  `pilots/options_alerts.py`, `pilots/options_gex.py`,
  `pilots/options_hedging.py`, `pilots/options_risk.py`,
  `pilots/options_sor.py`, `pilots/options_vpin.py`,
  `pilots/paper_broker_options_order.py`, `pilots/realtime_risk_streamer.py`,
  `pilots/scenario_matrix.py`, `pilots/unusual_options_flow.py`,
  `pilots/vol_mispricing.py`, `pilots/volatility_surface.py`,
  `pilots/zero_dte_engine.py`
- `reporting/options_snapshot.py`
- `scripts/purge_corrupt_paper_options.py`
- `signals/options_flow_sentiment.py`, `signals/vrp_premium_selling.py`
- `sizing/hrp_cvar_optimizer.py`
- `validation/autonomous_backtest_runner.py`, `validation/options_harness.py`,
  `validation/options_selling_backtest.py`,
  `validation/synthetic_diffusion_engine.py`
- `volatility/bootstrap_iv_history.py`, `volatility/iv_engine.py`

Their 50 dedicated test files moved to `legacy/tests/` alongside them (same
filenames, e.g. `legacy/tests/test_options_risk.py`). Two of those weren't
pure 1:1 moves:

- `legacy/tests/test_dynamic_circuit_breaker.py` had one test,
  `test_soft_halt_alert_dispatch`, extracted out FIRST (it exercises
  `GlobalKillSwitch`/`observability.alerts`, not the archived circuit
  breaker) — it now lives in the active `tests/test_kill_switch.py`.
- `legacy/tests/test_options_selling_backtest_margin.py` is a new file, split
  out of the active `tests/test_walk_forward.py` (which mixed kept
  `validation/walk_forward.py` coverage with two
  `validation/options_selling_backtest.py`-only tests).

`tests/test_options_archive_import_smoke.py` (kept, active) is the
regression guard proving no active entry point (`main.py`,
`main_orchestrator.py`, `investyo_mcp_server.py`,
`broker_live_execution_mcp.py`, the three `api/*.py` services,
`execution/fmp_paper_broker.py`, `data/paper_account_store.py`,
`pipeline/production_steps.py`) needs any of the 50 modules above.

## Step 4c: Follow-a-Pilot (2026-09)

The operator dropped Follow-a-Pilot and every follow had already been
cancelled. The Pilots catalog/marketplace (browse, compare, pilot detail), the
advisory execution queue, agentic Robinhood trading and the MCP server all
stay; `FOLLOW_API_TOKEN` stays as the general command token.

| Moved | Why |
|---|---|
| `pilots/mirror.py` | Follow planner (`plan_follow`, `build_follow_targets`/`_intents`). Its only callers were the removed `/pilots/{id}/follow` route and the retired `follow_pilot` MCP tool. |
| `pilots/follows_store.py` | `output/follows.json` store. Readers were the removed `/follows` routes, the `/pilots` AUM/follower proxies, `/agentic/status`'s follows block, `execution/compose.py`'s follow enumeration, the NotebookLM export's follow sections and the retired MCP tools. |
| `pilots/portfolio_attribution.py` | Per-Pilot P&L attribution built from follow targets; only used by the retired `get_portfolio_by_pilot` MCP tool. |
| `tests/test_pilots_mirror.py`, `tests/test_pilots_follows.py`, `tests/test_pilots_portfolio_attribution.py` | The suites for the three modules above. |

## Step 4f: settings and schema trim (2026-09)

The last step-4 PR removed settings fields, `COLUMN_SCHEMA` columns and
helpers that only archived code still used (see CLAUDE.md's step-4f bullet for
the full list). One test file moved because every key it pinned is gone:

| Moved | Why |
|---|---|
| `tests/test_gui_env_io_etf_transmission_keys.py` | Pinned the 19 `ETF_TRANSMISSION_*`/`ETF_HOLDINGS_*` keys as GUI-writable `shared/env_io.py` allowlist entries. Those `Settings` fields and allowlist entries were retired in 4f. |

`data/historical_store.py` no longer creates or reads the `etf_holdings`
table (its `save_etf_holdings`/`get_etf_holdings`/`latest_etf_holdings_date`
accessors were deleted, not moved; git history has them). Nothing drops the
table: an existing `quant_platform.db` keeps it and its rows as they were.

## Vendor removal: Finnhub, Reddit, Sentry (2026-09)

Operator-approved removal of unused third-party integrations. Each was dormant or an unreached fallback on the live config (`FMP_NEWS_ENABLED=true` with an FMP key, no `REDDIT_CLIENT_ID`, no `SENTRY_DSN`), so no pipeline cycle changed. Finnhub (`FinnhubProvider`, `FinnhubSentimentSource`, `build_finnhub_client`, the `FINNHUB_*` settings, `finnhub-python`) and Reddit (`RedditSource`, the `REDDIT_*` settings) were deleted rather than moved (git history has them). Only Sentry was archived:

| Moved | Why |
|---|---|
| `observability/sentry_integration.py` -> `legacy/observability/sentry_integration.py` | `init_sentry()` was called once at daemon startup and was a no-op without `SENTRY_DSN`. The `SENTRY_*` settings, their `shared/env_io.py` entries and the `sentry-sdk` optional dependency were removed with it. |
| `tests/test_sentry_integration.py` -> `legacy/tests/test_sentry_integration.py` | The suite for the module above (still imports `observability.sentry_integration`; put the module back first to run it). |

## Alpaca removal (2026-09-30)

Operator-approved removal of Alpaca (broker and market data). The pipeline's
only automated broker is now the local FMP paper ledger
(`execution/fmp_paper_broker.py`); `BROKER_BACKEND` accepts only `fmp_paper`,
and going live (`ADVISORY_ONLY=False` and `PAPER_TRADING=False`) places no
pipeline orders at all: real trades go only through the Robinhood execution
queue. `ALPACA_PAPER` was renamed `PAPER_TRADING` (the old name is still read
as an alias). Quotes/bars are FMP with a yfinance fallback. The `ALPACA_*` and
`MARKET_DATA_WS_*` settings, the two Alpaca preflight checks
(`alpaca_configured`, `alpaca_key_rotation_recent`) and the `alpaca-py`
dependency were removed; `shared/env_io.py` keeps `ALPACA_API_KEY` /
`ALPACA_SECRET_KEY` in `SECRET_KEYS` only so a key left in an old `.env` stays
masked.

| Moved | Why |
|---|---|
| `execution/alpaca_broker.py` -> `legacy/execution/alpaca_broker.py` | `AlpacaBroker`, the only live broker. `resolve_broker_backend()` now returns `None` when going live instead of forcing Alpaca. |
| `data/alpaca_http.py` -> `legacy/data/alpaca_http.py` | `mount_timeout_adapter` for alpaca-py's REST session; its only users were `AlpacaBroker` and `AlpacaProvider`. |
| `data/market_data_ws.py` -> `legacy/data/market_data_ws.py` | Opt-in Alpaca `StockDataStream` quote cache (`MARKET_DATA_WS_ENABLED`, default off). |
| `data/websocket_streamer.py` -> `legacy/data/websocket_streamer.py` | Alpaca WebSocket streamer wired into the daemon, `api/data_api.py`'s lifespan and `api/ws_api.py`'s tick fast path (`source: "alpaca-ws"`). Ticks now always come from the quote provider. |
| `AlpacaProvider` (from `data/market_data.py`) -> `legacy/data/alpaca_provider.py` | The Alpaca quote/bar provider, cut out of `data/market_data.py`. The FMP fallback tail is now `[YFinanceProvider]` and `MARKET_DATA_PROVIDER='alpaca'` raises "unknown value". |
| `tests/test_alpaca_broker.py`, `tests/test_alpaca_http.py`, `tests/test_alpaca_paper_smoke.py`, `tests/test_alpaca_stream.py`, `tests/test_market_data_ws.py`, `tests/test_websocket_streamer.py` -> `legacy/tests/` | The suites for the modules above (they still import the original module paths; put the module back first to run one). The `AlpacaProvider` tests in `tests/test_market_data.py` were deleted, not moved. |

## Dead webapp tabs (2026-10)

Operator-approved removal of three Pilots PWA tabs that were switched on but never produced anything on the live install (`output/pairs.json` held 0 pairs; `cache_ls_positions` and `cache_ls_tax_lots` were empty), plus the SVI stitching demo. The `cache_ls_*` DB tables were left in place, untouched. The `CACHE_LONG_SHORT_*` and `PAIRS_SNAPSHOT_*` settings, their `shared/env_io.py` entries and their settings editors were removed (an old `.env` that still sets them is ignored). The demo endpoint `GET /data/trends/stitch-demo`, `POST /data/pairs/{analyze,scan}`, `POST /data/cache-long-short/simulate`, `GET /pairs` and the `/pilots/cache-long-short/*` and `/settings/cache-long-short` routes were deleted, not moved.

| Moved | Why |
|---|---|
| `engine/cache_long_short_engine.py` -> `legacy/engine/cache_long_short_engine.py` | Cache Long/Short tax-loss-harvesting advisory engine; its background worker in `main_orchestrator.py::main()` was removed. |
| `data/cache_long_short_store.py` -> `legacy/data/cache_long_short_store.py` | Its position / tax-lot / proxy store. |
| `pilots/cache_long_short.py` -> `legacy/pilots/cache_long_short.py` | The Pilots API read helper for its dashboard. |
| `pilots/pairs.py` -> `legacy/pilots/pairs.py` | The `GET /pairs` reader for `output/pairs.json`. |
| `reporting/pairs_snapshot.py` -> `legacy/reporting/pairs_snapshot.py` | The pipeline writer of `output/pairs.json` (called from `StateSnapshotStep`). `pairs_ondemand.py` stays for the MCP pairs tools. |
| `tests/test_cache_long_short_{api,engine,store}.py` -> `legacy/tests/` | The suites for the modules above. |

## Forecasting rebuild F4 part 1 (2026-10)

Operator-approved archival of the BERT-LLA forecaster, the CNN-LSTM attention diagnostic, the Monte Carlo drift shrinkage setting (`FORECAST_DRIFT_SHRINKAGE`), and the sector-forecast settings loader (`SECTOR_FORECAST_CONFIG_PATH`/`SECTOR_FORECAST_CONFIGS`). The dynamic `forecasting/sector_configs.json` dictionary is now frozen directly inside `forecasting_engine.py` as `SECTOR_FORECAST_CONFIGS_FROZEN`. A frozen-input run showed zero moved predictions. 

The 5 `BERT_LLA_*` and 2 `SECTOR_FORECAST_CONFIG*` settings were removed from `settings.py` and the GUI, and `lstm_baseline`, `lstm_attention`, and `bert_lla` were removed from `ForecastTracker.ALL_MODEL_NAMES`.

| Moved | Why |
|---|---|
| `forecasting/bert_lla.py` -> `legacy/forecasting/bert_lla.py` | The BERT-LLA forecaster logic (`_sentiment_daily_for_symbol`, `run_bert_lla_forecast`). |
| `forecasting/sector_configs.json` -> `legacy/forecasting/sector_configs.json` | The former dynamic sector-model preference map artifact. |
| `ml/asvi_feature_engineering.py` -> `legacy/ml/asvi_feature_engineering.py` | ASVI feature engineering, unused since the ML pipeline was detached. |
| `pilots/lstm_diagnostic.py` -> `legacy/pilots/lstm_diagnostic.py` | The attention diagnostic for `run_lstm_attention_forecast`. |
| `scripts/backtest_sector_configs.py` -> `legacy/scripts/backtest_sector_configs.py` | The CLI tool for generating `sector_configs.json`. |
| `validation/sector_config_io.py`, `validation/sector_forecast_backtest.py`, `validation/sector_forecast_types.py`, `validation/forecast_accuracy_metrics.py` -> `legacy/validation/` | The validation backtest harness that produced the sector configurations. |
| `tests/test_bert_lla.py`, `tests/test_bert_lla_lookahead.py`, `tests/test_pilots_lstm_attention_forecast_sector_proxy.py`, `tests/test_asvi_feature_engineering.py`, `tests/test_lstm_attention_lookahead.py`, `tests/test_sector_config_io.py`, `tests/test_sector_forecast_backtest.py`, `tests/test_forecast_accuracy_metrics.py`, `tests/test_sector_backtest_settings.py`, `tests/test_forecasting_engine_config_loader.py`, `tests/test_backtest_sector_configs_cli.py` -> `legacy/tests/` | The suites for the modules above. |

## CNN-LSTM forecaster archive (2026-12)

Why: the CNN-LSTM never reached a published forecast after the naive-gate fix (0 `gated_blend` rows ever admitted it, 0 `blend` rows ever included it), it needs 60 non-overlapping scored outcomes the best symbol will not have for months, its median |log error| was 5.5x naive's at h=10 (0.158 vs 0.029) and 2.6x at h=30, a live refit never gets a purged validation split (embargo 149 windows, about 105 exist), and it was the largest forecasting cost (12-10 09:06: 92 of 149 worker-seconds). Operator decision 2026-12-10. Plan `.claude/cnn_lstm_archive_implementation_plan.md`; write-up `docs/known_issues/cnn_lstm_unvalidated_in_published_blend_2026_11.md`. PR A stopped calling it; PR B moved the code (`.claude/cnn_lstm_archive_pr_b_walkthrough.md`).

What stayed active: the forecast ledger keeps its historical `cnn_lstm` rows (pending ones are still scored, nothing is deleted), `forecast_tracker.MODEL_CNN_LSTM` stays in `ALL_MODEL_NAMES`, `RETIRED_MODEL_NAMES` makes the naive gate say "retired (archived 2026-12)", and the forecasting phase log line still prints `cnn_lstm=0.00s` (the cycle-profile parser reads it).

| Moved | Why |
|---|---|
| `cnn_lstm_worker.py` -> `legacy/cnn_lstm_worker.py` | The TensorFlow fit/predict worker (own `__main__` process; model LRU cache). |
| `cnn_lstm_process_pool.py` -> `legacy/cnn_lstm_process_pool.py` | Its persistent subprocess pool (the TF/pyarrow deadlock isolation). |
| `ml/models/sf_garch_lstm.py` -> `legacy/ml/models/sf_garch_lstm.py` | Shared the worker and pool; no production caller (`api/metrics_api.py` only says it is not deployed). |
| `ForecastingEngine`'s CNN-LSTM pipeline (`slice_sequences`, `build_lstm_features`, the scaler and window helpers, `purged_train_val_split`, `run_cnn_lstm_forecast`, the cache stamp helpers) and the TensorFlow import guard -> `legacy/forecasting/cnn_lstm_forecaster.py` (class `CnnLstmForecaster`, moved verbatim) | The forecaster itself. |
| `tests/test_cnn_lstm_{import_order,isolation_dispatch,leakage_audit,model_cache,process_pool,worker}.py`, `tests/test_sf_garch_lstm.py`, `tests/test_tensorflow_lazy_import.py`, `tests/test_lstm_attention_worker.py`, `tests/_tensorflow_stub.py` -> `legacy/tests/` | Their suites and the fake-`tensorflow` helper. |
| CNN-LSTM parts of `tests/test_forecasting_engine.py`, `test_forecasting_lookahead.py`, `test_forecast_model_persistence.py`, `test_quantitative_models.py`, `test_lazy_heavy_imports.py`, `test_phase5_models.py` -> `legacy/tests/test_cnn_lstm_forecast_degradation.py`, `test_forecasting_lookahead_cnn_lstm.py`, `test_forecast_model_persistence_cnn_lstm.py`, `test_cnn_lstm_slicing_and_fallbacks.py`, `test_cnn_lstm_fit_scalers_on_train.py`, `test_phase5_sf_garch_lstm.py` | The split-out halves of mixed files. |

Removed (not moved): the five settings `FORECAST_CNN_LSTM_WALKFORWARD_SCALING` (default False), `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED` (True), `CNN_LSTM_PROCESS_POOL_WORKERS` (1), `CNN_LSTM_MODEL_CACHE_MAX_MODELS` (320), `CNN_LSTM_SUBPROCESS_TIMEOUT_SECONDS` (300), with their `shared/env_io.py` allowlist entries, the four Pilots API tunables, the `.env.example` lines, the mock entries and the keyset test counts (`_TUNABLE_INDEX` 86 to 82, editor keys 158 to 154); the TensorFlow import guards in `forecasting_engine.py`, `main_orchestrator.py` and `pipeline/production_steps.py`; `forecasting_engine.BLEND_REQUIRES_GATE_ADMISSION`, the static-blend CNN-LSTM branch (`ARIMA/MC` is the general static blend) and `guard_anchors["cnn_lstm"]`; the `blend_excluded_cnn_lstm` guard stat and its log line; `tensorflow` from `requirements-optional.txt`; the CNN-LSTM caches from `tests/_process_global_caches.py`. A leftover `.env` line or runtime-flags entry for a removed setting is ignored (`Settings` has `extra="ignore"`; `runtime_flags.apply_overrides` skips it as unknown; `tests/test_settings.py::TestCnnLstmSettingsRemovedAreHarmless`).

Model artifacts under `LOCAL_DATA_ROOT/ml_models/forecast_cache/cnn_lstm_*` are orphaned and left on disk (safe to delete).

To restore: revert PR B and then PR A (a plain revert; the ledger side never changed). A hand restore needs the `git mv`s reversed, `CnnLstmForecaster`'s methods mixed back into `ForecastingEngine`, the TensorFlow guard and the `_WorkerFunctionRef` helpers returned to `forecasting_engine.py`, the five settings re-added, the `run_cnn_lstm_forecast` call returned to `generate_forecast` (`lstm_multi`, the `cnn_lstm` phase timer), `RETIRED_MODEL_NAMES` emptied, `tensorflow>=2.19` re-added to `requirements-optional.txt` (TF < 2.19 caps numpy below 2.2 and would break numba), and the archived tests moved back.
