# Settings field census

> **Generated file — do not hand-edit.** Every number below is produced by
> `scripts/measure_settings_census.py` and re-derived on each run. Regenerate with:
> `python3 scripts/measure_settings_census.py --write`

- Measured at commit: `f4b8a50eb2bb19c179d1997080c404cbb3ad26cb`
- Machine-readable companion: [`settings_field_census.json`](settings_field_census.json)
- Prose triage of these findings: [`settings_partition_notes.md`](settings_partition_notes.md)

This is a point-in-time snapshot of `settings.Settings` and every mechanism that can
currently change a setting. It exists so that later work (a static liveness classifier,
a key-partition design) can build on measured numbers instead of re-deriving them.

## 1. Field-type breakdown

`len(Settings.model_fields)` = **513**

| Annotation | Count |
|---|---|
| `bool` | 145 |
| `int` | 139 |
| `float` | 117 |
| `str` | 46 |
| `Optional[str]` | 44 |
| `list[str]` | 7 |
| `list[int]` | 3 |
| `Literal[BAA10Y, BAMLH0A0HYM2]` | 1 |
| `Literal[fmp_paper]` | 1 |
| `Literal[size_down, block]` | 1 |
| `Optional[Path]` | 1 |
| `Optional[datetime]` | 1 |
| `Optional[float]` | 1 |
| `Optional[int]` | 1 |
| `Path` | 1 |
| `dict[str, dict[str, float]]` | 1 |
| `dict[str, float]` | 1 |
| `dict[str, int]` | 1 |
| `dict[str, str]` | 1 |

Fields whose name ends in `_ENABLED`: **126**

Distinct `dict[...]` shapes: **4**

| dict shape | Count |
|---|---|
| `dict[str, dict[str, float]]` | 1 |
| `dict[str, float]` | 1 |
| `dict[str, int]` | 1 |
| `dict[str, str]` | 1 |

### other/unhandled bucket — **7** field(s)

A future kind-derivation switch needs an explicit branch for each of these:

| Field | Annotation |
|---|---|
| `BROKER_BACKEND` | `Literal[fmp_paper]` |
| `FMP_PLAN_BOOST_UNTIL` | `Optional[datetime]` |
| `FORECAST_MC_RANDOM_SEED` | `Optional[int]` |
| `HMM_CREDIT_SPREAD_SERIES` | `Literal[BAA10Y, BAMLH0A0HYM2]` |
| `HMM_REGIME_GATE_MODE` | `Literal[size_down, block]` |
| `OUTPUT_DIR` | `Optional[Path]` |
| `PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER` | `Optional[float]` |

## 2. `env_io.py` list sizes

| Name | len() | len(set()) | Note |
|---|---|---|---|
| `ALLOWED_KEYS` | 461 | 461 | 0 duplicate entries (clean) |
| `SECRET_KEYS` | 44 | 43 | 1 duplicate entries |
| `_JSON_KEYS` | 13 | 13 | frozenset |
| `EXCLUDED_FROM_GUI` | 12 | 12 | frozenset; third classification bucket |

`ALLOWED_KEYS ∩ SECRET_KEYS` overlap: **0** (clean — no key is both writable and secret)

## 3. The partition

Every `Settings.model_fields` name classified into exactly one bucket.

| Bucket | Count | Definition |
|---|---|---|
| `SECRET` | 36 | in `env_io.SECRET_KEYS` |
| `IN_ALLOWED_KEYS` | 461 | in `env_io.ALLOWED_KEYS` |
| `UNCLASSIFIED` | 16 | in neither |

Of the 16 `UNCLASSIFIED` fields, **12** are accounted for by the third `EXCLUDED_FROM_GUI` bucket and **4** are accounted for nowhere.

### Every `UNCLASSIFIED` field

| Field | settings.py | In `EXCLUDED_FROM_GUI` | What it is |
|---|---|---|---|
| `ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY` | L3726 | **no** | Ships on (2026-12-01). AdvisoryOverlayStep fetches a live /quote only for symbols we might trade: held (Robinhood, Agentic, open main_pipeline paper positions), pipeline buy-side this cycle (Action... |
| `ALERT_FILE_PATH` | L3014 | yes | Absolute path for JSON-lines alert log file. None = disabled. |
| `BARS_INTRADAY_REFRESH_MINUTES` | L4368 | **no** | Minutes an in-progress daily bar (today's partial bar, stored before the 16:30 ET final cutoff) is served from the DB before HistoricalStore refetches it (default 180, since 2026-12-01). Before thi... |
| `GCLOUD_BIN` | L6819 | yes | Path to the gcloud binary for environment integrations. NOTE: the LIVE read of this value (mcp_remote_adapter.py, a standalone stdio-proxy script) is deliberately a raw os.environ.get('GCLOUD_BIN')... |
| `GRAVITY_AI_RUNNER_OUTPUT_PATH` | L6002 | yes | Where the runner writes the per-step Claude + Gemini verdicts. Lives under output/ which is gitignored. |
| `KELLY_SAMPLE_START_DATE` | L1207 | yes | Production Kelly (StrategyEngine aggregate path and the advisory/live-queue path) estimates p and b only from model trades ENTERED on or after this date (YYYY-MM-DD, UTC). Default: the 2026-11-17 s... |
| `LLM_COMMENTARY_CACHE_PATH` | L5803 | yes | JSON cache for LLM commentary results. Day-bucketed; safe to delete manually. Lives under output/ which is gitignored. |
| `LOCAL_DATA_ROOT` | L3259 | yes | Machine-global root for ALL locally-generated model/data artifacts (trained models, SQLite DBs, caches, logs) -- lives OUTSIDE every git worktree/checkout on purpose. This repo runs many worktrees ... |
| `MODEL_TRADE_STRATEGIES` | L1195 | yes | ALLOWLIST of strategy ids whose closed trades count as model outcomes (execution/model_trade_policy.py): only these are bridged from the paper ledger into the transactions_store 'trades' ledger, an... |
| `OUTPUT_DIR` | L3276 | yes | Directory for generated reports. Defaults to <LOCAL_DATA_ROOT>/output when unset. |
| `PAPER_SLEEVES_LEDGER_SWITCH_DATE` | L348 | yes | ISO date (YYYY-MM-DD, ET session) from which paper-sleeve ENTRIES trade only on the paper-sleeves ledger: the main account refuses a sleeve fill that opens or adds exposure, while sleeve positions ... |
| `PROMPT_CACHE_DIR` | L6154 | yes | Directory for the signed-version disk cache. Each prompt ID gets a sub-directory; up to PROMPT_CACHE_KEEP_VERSIONS signed .json files are kept per ID for offline rollback. |
| `SYNC_WATCHLIST_FILES` | L3302 | yes | Colon-separated paths (shell PATH convention) to additional plain-text watchlist files (one ticker per line, '#' = comment) consumed by data.portfolio_sync.build_sync_report(). Missing files are to... |
| `WATCH_RULES_FILE` | L5689 | yes | Path to watch_rules.yaml. Defines per-symbol ntfy push-alert rules (action_change, conviction_above, conviction_below). Missing file = no rules active (silent no-op). |
| `YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE` | L4759 | **no** | Most symbols whose Yahoo RSS feed is requested in one ingestion cycle (default 20; with hourly cycles over 16 h that covers ~320 symbols a day). Due symbols are taken stalest first when the caller ... |
| `YAHOO_RSS_MIN_REFETCH_HOURS` | L4746 | **no** | Hours before the Yahoo RSS headline feed is requested again for the same symbol (default 24: about once a day per symbol, since 2026-12-01; before it every symbol was fetched every hourly cycle and... |

## 4. `SECRET_KEYS` sanity check

**Phantom entries** (in `SECRET_KEYS` but not a real `model_fields` name): **7**

- `ALPACA_API_KEY`
- `ALPACA_SECRET_KEY`
- `NTFY_TOPIC`
- `OPTIONS_ALERT_WEBHOOK_URL`
- `PROMPT_REGISTRY_CREDENTIALS`
- `ROBINHOOD_PASSWORD`
- `ROBINHOOD_USERNAME`

### Credential-shaped name sweep — pattern `TOKEN|SECRET|PASSWORD|API_KEY|CREDENTIAL|MFA` (case-insensitive)

- matches already in `SECRET_KEYS`: **17**
- matches NOT in `SECRET_KEYS`: **1**
- of those, genuinely credential-shaped (`str` / `Optional[str]`): **0**

A field typed `int` / `float` / `bool` cannot hold secret material regardless of a name
match, so those are listed as filtered false positives rather than gaps.

| Field | Type | In `ALLOWED_KEYS` | Verdict |
|---|---|---|---|
| `EDGAR_FULLTEXT_CHUNK_TOKENS` | `int` | yes | false positive (non-string type) |

### Supplementary wider sweep — pattern `TOTP|PASSPHRASE|PRIVATE_KEY|WEBHOOK|CLIENT_ID|CLIENT_SECRET|_PW\b|AUTH`

Not requested by the brief, run because the primary pattern misses several credential
shapes by construction. Extra string-shaped, unprotected matches: **1**

| Field | Type | In `ALLOWED_KEYS` |
|---|---|---|
| `MCP_OAUTH_ISSUER_URL` | `Optional[str]` | yes |

## 5. Hand-set-only write-gate flags

Fields whose `settings.py` comment or `Field(description=...)` claims they are
deliberately never GUI-writable, cross-referenced against **actual** current
`ALLOWED_KEYS` membership.

- fields carrying such a marker: **11**
- markers **contradicted** by current `ALLOWED_KEYS` membership: **0**

| Field | Marker site(s) | In `ALLOWED_KEYS` now | In `SECRET_KEYS` | Claim holds |
|---|---|---|---|---|
| `FMP_API_KEY` | `settings.py:1733` | no | yes | yes |
| `FOLLOW_API_TOKEN` | `settings.py:1285` | no | yes | yes |
| `JULES_API_KEY` | `settings.py:1442` | no | yes | yes |
| `MCP_HTTP_BEARER_TOKEN` | `settings.py:1299` | no | yes | yes |
| `MCP_OAUTH_PASSWORD` | `settings.py:1347` | no | yes | yes |
| `ORCHESTRATOR_DAEMON_TOKEN` | `settings.py:1266` | no | yes | yes |
| `PROMPT_REGISTRY_PUBLISH_TOKEN` | `settings.py:6119` | no | yes | yes |
| `PROMPT_REGISTRY_SIGNING_KEY` | `settings.py:6127` | no | yes | yes |
| `PROMPT_REGISTRY_TOKEN` | `settings.py:6111` | no | yes | yes |
| `PROMPT_REGISTRY_URL` | `settings.py:6103` | no | yes | yes |
| `STATE_API_TOKEN` | `settings.py:1258` | no | yes | yes |

## 6. Live-write endpoint inventory — `api/pilots_api.py`

- `PUT`/`POST`/`PATCH`/`DELETE` routes total: **45**
- routes that mutate a setting: **20**

Three *distinct* mutation mechanisms exist — a liveness model that only considers
"this process's singleton" would miss two of them:

| Mechanism | Routes | Effect |
|---|---|---|
| `.env` write via `env_io.write_*` | 20 | durable; takes effect on the **next** process launch |
| in-process `setattr(settings, ...)` | 0 | patches THIS process's singleton only |
| push to the daemon via `daemon_client.set_*` | 1 | HTTP call into a **separately running** daemon process |

Routes declaring an `applies` value in their response: **5** of 20.

Resolution is AST-based and follows one level of indirection: a handler that only calls a
module-level helper which itself calls `env_io.write_*` (or builds the response carrying
`applies`) is still attributed correctly. `applies` values are resolved through `Constant`,
`IfExp`, and locally-bound `Name` expressions — a Constant-only check reports
`(none)` for most of this table.

| Route | Method | Handler | Line | `.env` | `setattr` | daemon push | `applies` claims |
|---|---|---|---|---|---|---|---|
| `/observability/macro-gate` | PUT | `put_macro_gate` | 1970 | yes | no | no | `next_daemon_restart` |
| `/llm/setting` | PUT | `set_llm_setting` | 3779 | yes | no | no | `immediately`, `next_daemon_restart` |
| `/automation/schedule/interval` | PUT | `set_automation_interval` | 4532 | yes | no | yes | `immediately`, `next_daemon_restart` |
| `/strategy/modules` | PUT | `set_strategy_modules` | 4615 | yes | no | no | `next_daemon_restart` |
| `/automation/execution-mode` | PUT | `update_execution_mode` | 4702 | yes | no | no | _(none)_ |
| `/settings/tunables` | PUT | `put_settings_tunables` | 5268 | yes | no | no | _(none)_ |
| `/settings/tunables` | PATCH | `put_settings_tunables` | 5268 | yes | no | no | _(none)_ |
| `/settings/sentiment` | PUT | `put_settings_sentiment` | 5964 | yes | no | no | _(none)_ |
| `/settings/sentiment` | PATCH | `put_settings_sentiment` | 5964 | yes | no | no | _(none)_ |
| `/settings/sector-selection` | PUT | `put_settings_sector_selection` | 5989 | yes | no | no | _(none)_ |
| `/settings/sector-selection` | PATCH | `put_settings_sector_selection` | 5989 | yes | no | no | _(none)_ |
| `/settings/paper-broker` | PUT | `put_settings_paper_broker` | 6012 | yes | no | no | _(none)_ |
| `/settings/paper-broker` | PATCH | `put_settings_paper_broker` | 6012 | yes | no | no | _(none)_ |
| `/settings/feature-flags` | PUT | `put_feature_flags_settings` | 6127 | yes | no | no | _(none)_ |
| `/settings/feature-flags` | PATCH | `put_feature_flags_settings` | 6127 | yes | no | no | _(none)_ |
| `/settings/fmp` | PUT | `put_settings_fmp` | 6156 | yes | no | no | _(none)_ |
| `/settings/fmp` | PATCH | `put_settings_fmp` | 6156 | yes | no | no | _(none)_ |
| `/settings/reference` | PUT | `put_settings_reference` | 6368 | yes | no | no | _(none)_ |
| `/settings/reference` | PATCH | `put_settings_reference` | 6368 | yes | no | no | _(none)_ |
| `/prompts/pin` | PUT | `put_prompts_pin` | 6709 | yes | no | no | `next_daemon_restart` |

### Existing in-process hot-reload beachhead — `shared/ai_control_center.py::LIVE_PATCHABLE_KEYS`

`PUT /llm/setting` is the only route that patches the live singleton, and it does so only
for the **11** keys on this allowlist (all of which are real `Settings` fields:
`True`). Everything else in the table above is `.env`-only.

```
GRAVITY_AI_RUNNER_ENABLED
LLM_COMMENTARY_ALERT_PROVIDER
LLM_COMMENTARY_ENABLED
LLM_COMMENTARY_RATIONALE_PROVIDER
OPAL_RESEARCH_ENABLED
OPAL_RESEARCH_MODEL
OPAL_RESEARCH_PROVIDER
RAG_PORTFOLIO_CONTEXT_ENABLED
RAG_PORTFOLIO_CONTEXT_PROVIDER
SENTIMENT_LLM_VERIFICATION_ENABLED
SENTIMENT_LLM_VERIFICATION_PROVIDER
```

Module-level helpers in this file that write `.env` directly: `_validate_and_write_payload`

### Other `api/*.py` modules (supplementary — not requested, included for the "how many ways can a setting change" count)

| File | Mutating routes | Writes `.env` | Live `setattr` |
|---|---|---|---|
| `api/data_api.py` | 1 | 1 | 0 |

## 7. Read-form census

Scope: **515** production `.py` files (excludes `tests/`, `test_*.py`, `conftest.py`, `.venv/`, `webapp/`, `node_modules/`).

Files that could not be parsed: **0**

The singleton is bound under **27** distinct local names
across the tree, which is why this is an AST pass and not a grep:

```
_S.settings, _dsr_settings, _gravity_settings, _guard_settings, _mt_settings, _oos_gate_settings, _rh_settings, _s, _s2, _s_cal, _sett, _settings, _settings.settings, _settings93, _settings93_ro, _settings_local, _settings_mod.settings, _settings_singleton, _tf_guard_settings, _wf_settings, cfg, live, platform_settings, s, settings, settings_module.settings, settings_obj
```

| Form | Total reads | Distinct fields reached |
|---|---|---|
| (a) `settings.KEY` | 966 | 296 |
| (b) `getattr(settings, "KEY", default)` | 500 | 269 |
| (c) `getattr(settings, <var>)` (dynamic) | 38 sites | n/a — key not statically known |
| (d) `os.environ` / `os.getenv("KEY")` | 2 | 2 |

Fields reached by at least one form: **496** of 513.

### Fields with NO statically-attributable read — **17**

**These are not necessarily dead.** A field whose name is passed as a *string literal* to a
factory that then does a dynamic `getattr` is read at runtime while being invisible to every
form above. The name-literal column is the evidence: a non-empty value means the key is
referenced by name somewhere and is probably read dynamically.

| Field | Name-literal sites | Verdict |
|---|---|---|
| `BROKER_BACKEND` | `api/pilots_api.py:5808`, `settings_keysets.py:388` | likely read dynamically |
| `CORRELATION_CLUSTER_LOOKBACK_DAYS` | `api/pilots_api.py:4952` | likely read dynamically |
| `EDGAR_FULLTEXT_CHUNK_TOKENS` | `api/pilots_api.py:5759` | likely read dynamically |
| `EDGAR_FULLTEXT_FORMS` | `api/pilots_api.py:5758` | likely read dynamically |
| `FMP_BULK_DAILY_BUDGET_MB` | `data/fmp_usage.py:747`, `settings_keysets.py:446` | likely read dynamically |
| `FMP_BULK_WEEKLY_BUDGET_MB` | `data/fmp_usage.py:748`, `settings_keysets.py:450` | likely read dynamically |
| `FMP_ECON_INDICATORS` | `api/pilots_api.py:5923` | likely read dynamically |
| `FMP_INSIDER_MIN_LAG_DAYS` | `api/pilots_api.py:5927`, `pipeline/production_steps.py:3296` | likely read dynamically |
| `FMP_INSIDER_REFRESH_DAYS` | `api/pilots_api.py:5926`, `pipeline/production_steps.py:3295` | likely read dynamically |
| `FMP_PLAN_30D_LIMIT_MB` | `data/fmp_usage.py:499`, `settings_keysets.py:433` | likely read dynamically |
| `FMP_PLAN_BOOST_MB` | `data/fmp_usage.py:500`, `settings_keysets.py:438` | likely read dynamically |
| `FMP_PLAN_BOOST_UNTIL` | `api/pilots_api.py:6054`, `data/fmp_usage.py:501`, `settings_keysets.py:442` | likely read dynamically |
| `FMP_USAGE_METER_ENABLED` | `data/fmp_usage.py:175`, `settings_keysets.py:428` | likely read dynamically |
| `PROMPT_MAX_CHARS` | _none_ | no read and no name reference found |
| `PROMPT_REGISTRY_REFRESH_SECONDS` | `Gravity AI Review Suite.py:10542` | likely read dynamically |
| `SENTIMENT_PIT_MIN_MONTHS` | _none_ | no read and no name reference found |
| `UNIVERSE_SYNC_ENABLED` | `api/data_api.py:1675`, `pilots/feature_flags.py:49` | likely read dynamically |

### Fields reachable ONLY via form (b) or (d), never via (a) — **200**

These are exactly the keys an attribute-only static analysis would miss entirely.

| Field | Reached via | (b) count | (d) count |
|---|---|---|---|
| `ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY` | b | 2 | 0 |
| `ADVISORY_MACRO_SCORE_PENALTY` | b | 1 | 0 |
| `ADVISORY_MAX_CONCURRENCY` | b | 1 | 0 |
| `AI_CHAT_DEFAULT_MODEL` | b | 1 | 0 |
| `AI_CHAT_DEFAULT_PROVIDER` | b | 2 | 0 |
| `AI_GENERATION_API_ENABLED` | b | 1 | 0 |
| `ALERT_WEBHOOK_URL` | b | 1 | 0 |
| `ATTENTION_CIRCUIT_BREAKER_THRESHOLD` | b | 1 | 0 |
| `ATTENTION_INGESTION_MAX_SECONDS_PER_CYCLE` | b | 1 | 0 |
| `CLOSED_POSITION_RETENTION_DAYS` | b | 2 | 0 |
| `DATABASE_URL` | b | 1 | 0 |
| `DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT` | b | 2 | 0 |
| `DATA_FETCH_MAX_CONCURRENCY` | b | 3 | 0 |
| `DATA_FETCH_PARTIAL_MIN_COVERAGE` | b | 1 | 0 |
| `DB_MAX_OVERFLOW` | b | 2 | 0 |
| `DB_POOL_SIZE` | b | 2 | 0 |
| `DYNAMIC_SIGNAL_WEIGHTS_MODE` | b | 1 | 0 |
| `EDGAR_COOLDOWN_SECONDS` | b | 2 | 0 |
| `EDGAR_COOLDOWN_THRESHOLD` | b | 1 | 0 |
| `EDGAR_MAX_CONCURRENCY` | b | 1 | 0 |
| `EDGE_RATIO_SCALE_TOLERANCE` | b | 1 | 0 |
| `EDGE_RATIO_SCORING_LOOKBACK_TRADES` | b | 1 | 0 |
| `EDGE_RATIO_SCORING_MIN_TRADES` | b | 1 | 0 |
| `EDGE_RATIO_SCORING_PRIOR_TRADES` | b | 1 | 0 |
| `ENTRY_DECISION_LOG_ENABLED` | b | 4 | 0 |
| `EOD_BAR_STORE_ENABLED` | b | 1 | 0 |
| `EVAL_BROKER_TRADES_ENABLED` | b | 1 | 0 |
| `EXCURSION_INTRADAY_ENABLED` | b | 1 | 0 |
| `EXECUTION_PRIORITY_QUEUE_ENABLED` | b | 1 | 0 |
| `EXECUTION_QUEUE_LEAK_RATE_PER_SEC` | b | 1 | 0 |
| `FEATURE_DRIFT_PSI_ENABLED` | b | 1 | 0 |
| `FINBERT_BATCH_SIZE` | b | 1 | 0 |
| `FINBERT_SCORE_CACHE_ENABLED` | b | 1 | 0 |
| `FMP_ANALYST_ENABLED` | b | 1 | 0 |
| `FMP_ANALYST_REFRESH_HOURS` | b | 1 | 0 |
| `FMP_BARS_ENABLED` | b | 1 | 0 |
| `FMP_BASE_URL` | b | 1 | 0 |
| `FMP_COOLDOWN_SECONDS` | b | 1 | 0 |
| `FMP_COOLDOWN_THRESHOLD` | b | 1 | 0 |
| `FMP_DIVIDENDS_RECENT_LIMIT_ENABLED` | b | 2 | 0 |
| `FMP_EARNINGS_ENABLED` | b | 3 | 0 |
| `FMP_EARNINGS_FETCH_LIMIT` | b | 1 | 0 |
| `FMP_EARNINGS_NEAR_EVENT_DAYS` | b | 1 | 0 |
| `FMP_EARNINGS_REFRESH_HOURS` | b | 2 | 0 |
| `FMP_EARNINGS_STALE_HOURS` | b | 2 | 0 |
| `FMP_ECON_CALENDAR_ENABLED` | b | 1 | 0 |
| `FMP_FALLBACK_ENABLED` | b | 4 | 0 |
| `FMP_FUNDAMENTALS_ENABLED` | b | 1 | 0 |
| `FMP_INSIDER_ENABLED` | b | 1 | 0 |
| `FMP_MACRO_ENABLED` | b | 1 | 0 |
| `FMP_MAX_RETRIES` | b | 1 | 0 |
| `FMP_MAX_SECONDS_PER_CYCLE` | b | 5 | 0 |
| `FMP_MIN_REQUEST_INTERVAL_SECONDS` | b | 1 | 0 |
| `FMP_NEWS_BATCH_PAGE_LIMIT` | b | 1 | 0 |
| `FMP_NEWS_BATCH_SYMBOLS` | b | 1 | 0 |
| `FMP_NEWS_ENABLED` | b | 9 | 0 |
| `FMP_NEWS_INCREMENTAL_PAGE_LIMIT` | b | 1 | 0 |
| `FMP_NEWS_MAX_PAGES` | b | 4 | 0 |
| `FMP_NEWS_PAGE_LIMIT` | b | 3 | 0 |
| `FMP_PEERS_ENABLED` | b | 1 | 0 |
| `FMP_PROFILE_ENABLED` | b | 2 | 0 |
| `FMP_QUOTES_ENABLED` | b | 1 | 0 |
| `FMP_QUOTES_REALTIME` | b | 1 | 0 |
| `FMP_RETRY_BACKOFF_SECONDS` | b | 1 | 0 |
| `FMP_SCREENER_ENABLED` | b | 4 | 0 |
| `FMP_SECTOR_SNAPSHOT_ENABLED` | b | 1 | 0 |
| `FMP_TIMEOUT_SECONDS` | b | 1 | 0 |
| `FMP_UNIVERSE_ENABLED` | b | 1 | 0 |
| `FORECAST_BACKFILL_CLASSIFIER_TYPE` | b | 1 | 0 |
| `FORECAST_BACKFILL_HORIZONS` | b | 3 | 0 |
| `FORECAST_BACKFILL_LOOKBACK_YEARS` | b | 1 | 0 |
| `FORECAST_BACKFILL_MACD_FAST` | b | 1 | 0 |
| `FORECAST_BACKFILL_MACD_SLOW` | b | 1 | 0 |
| `FORECAST_BACKFILL_MAX_DEPTH` | b | 1 | 0 |
| `FORECAST_BACKFILL_MOMENTUM_WINDOW` | b | 1 | 0 |
| `FORECAST_BACKFILL_N_ESTIMATORS` | b | 1 | 0 |
| `FORECAST_BACKFILL_RANDOM_STATE` | b | 1 | 0 |
| `FORECAST_BACKFILL_RSI_WINDOW` | b | 1 | 0 |
| `FORECAST_BACKFILL_SNEQR_QUALITY_FACTS_ENABLED` | b | 1 | 0 |
| `FORECAST_BACKFILL_TRAIN_SPLIT` | b | 1 | 0 |
| `FORECAST_BACKFILL_VOL_LONG_WINDOW` | b | 1 | 0 |
| `FORECAST_BACKFILL_VOL_RATIO_WINDOW` | b | 1 | 0 |
| `FORECAST_BACKFILL_VOL_SHORT_WINDOW` | b | 1 | 0 |
| `FORECAST_CLAMP_SIGMA_K` | b | 1 | 0 |
| `FORECAST_CNN_LSTM_WALKFORWARD_SCALING` | b | 1 | 0 |
| `FORECAST_INPUT_PRICE_TOLERANCE` | b | 1 | 0 |
| `FORECAST_MAX_CONCURRENCY` | b | 2 | 0 |
| `FORECAST_MC_RANDOM_SEED` | b | 1 | 0 |
| `FORECAST_MODEL_PERSISTENCE_ENABLED` | b | 2 | 0 |
| `FORECAST_PROPHET_WEIGHT` | b | 2 | 0 |
| `FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED` | b | 1 | 0 |
| `FORWARD_TEST_ENABLED` | b | 3 | 0 |
| `FORWARD_TEST_SKIP_REGIME_GATES` | b | 1 | 0 |
| `FRED_KEY_ROTATED_DATE` | b | 1 | 0 |
| `GCLOUD_BIN` | d | 0 | 1 |
| `GDELT_COOLDOWN_CLEAR_SUCCESSES` | b | 1 | 0 |
| `GDELT_COOLDOWN_SECONDS` | b | 1 | 0 |
| `GDELT_COOLDOWN_THRESHOLD` | b | 1 | 0 |
| `GDELT_MAX_RETRIES` | b | 1 | 0 |
| `GDELT_MIN_REQUEST_INTERVAL_SECONDS` | b | 1 | 0 |
| `GDELT_REQUEST_TIMEOUT_SECONDS` | b | 1 | 0 |
| `GDELT_RETRY_BACKOFF_SECONDS` | b | 1 | 0 |
| `GEMINI_CHAT_MODEL` | b | 2 | 0 |
| `GEMINI_LIVE_CHAT_ENABLED` | b | 1 | 0 |
| `GEMINI_LIVE_CHAT_MODEL` | b | 1 | 0 |
| `GEMINI_LIVE_VOICE_NAME` | b | 1 | 0 |
| `GOOGLE_TRENDS_INCREMENTAL_MIN_OVERLAP_DAYS` | b | 1 | 0 |
| `GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED` | b | 1 | 0 |
| `GRAVITY_AI_RUNNER_ENABLED` | b | 4 | 0 |
| `HMM_BEAR_MIN_SIZE_MULTIPLIER` | b | 5 | 0 |
| `HMM_INFLATION_FEATURE_ENABLED` | b | 3 | 0 |
| `HMM_REGIME_GATE_MODE` | b | 8 | 0 |
| `JULES_APPROVAL_TTL_SECONDS` | b | 1 | 0 |
| `JULES_DISPATCH_COOLDOWN_SECONDS` | b | 1 | 0 |
| `KILLSWITCH_SAHM_THRESHOLD_AGREED` | b | 1 | 0 |
| `KILLSWITCH_VIX_THRESHOLD_AGREED` | b | 1 | 0 |
| `LAB_SLEEVES_ENABLED` | b | 2 | 0 |
| `LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED` | b | 2 | 0 |
| `LLM_COMMENTARY_CACHE_PATH` | b | 1 | 0 |
| `LLM_STATUS_MAX_AGE_HOURS` | b | 1 | 0 |
| `LOCAL_LLM_API_KEY` | b | 1 | 0 |
| `LOCAL_LLM_BASE_URL` | b | 4 | 0 |
| `LOCAL_LLM_MODEL` | b | 2 | 0 |
| `META_LABELING_BACKFILL_BRIDGE_ENABLED` | b | 2 | 0 |
| `META_LABELING_BACKFILL_DEFAULT_HORIZON_DAYS` | b | 1 | 0 |
| `META_LABELING_BACKFILL_ELIGIBLE_SIGNALS` | b | 3 | 0 |
| `META_LABELING_BACKFILL_LIVE_HORIZON_DAYS` | b | 1 | 0 |
| `META_LABELING_ENABLED` | b | 1 | 0 |
| `MODEL_TRADE_STRATEGIES` | b | 1 | 0 |
| `MODULE_SLEEVES_ENABLED` | b | 2 | 0 |
| `MODULE_SLEEVE_CASH` | b | 1 | 0 |
| `MODULE_SLEEVE_MAX_ACCOUNT_FRACTION` | b | 1 | 0 |
| `MODULE_SLEEVE_MAX_HOLD_DAYS` | b | 1 | 0 |
| `MODULE_SLEEVE_TOP_K` | b | 1 | 0 |
| `NEWS_HEADLINE_FULL_REFRESH_SECONDS` | b | 1 | 0 |
| `NO_VENV_REEXEC` | d | 0 | 1 |
| `OPAL_RESEARCH_MODEL` | b | 1 | 0 |
| `OPAL_RESEARCH_PROVIDER` | b | 2 | 0 |
| `OPAL_RESEARCH_TIMEOUT_SECONDS` | b | 1 | 0 |
| `OPTIONS_RISK_FREE_RATE` | b | 2 | 0 |
| `PAPER_CORPORATE_ACTIONS_ENABLED` | b | 1 | 0 |
| `PAPER_EXT_CYCLE_QUOTE_BUDGET_SECONDS` | b | 1 | 0 |
| `PAPER_EXT_EXIT_LIMIT_BUFFER_BPS` | b | 1 | 0 |
| `PAPER_EXT_EXIT_MAX_SPREAD_BPS` | b | 1 | 0 |
| `PAPER_EXT_LIMIT_BUFFER_BPS` | b | 1 | 0 |
| `PAPER_EXT_MAX_ADV_PARTICIPATION` | b | 1 | 0 |
| `PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS` | b | 1 | 0 |
| `PAPER_EXT_STOP_CHECK_MAX_SPREAD_BPS` | b | 1 | 0 |
| `PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED` | b | 3 | 0 |
| `PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED` | b | 1 | 0 |
| `PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE` | b | 1 | 0 |
| `PAPER_FILL_MARKET_IMPACT_ENABLED` | b | 1 | 0 |
| `PAPER_FILL_MAX_ADV_PARTICIPATION` | b | 1 | 0 |
| `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` | b | 5 | 0 |
| `PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED` | b | 1 | 0 |
| `PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED` | b | 2 | 0 |
| `PAPER_LAB_DATABASE_URL` | b | 2 | 0 |
| `PAPER_LAB_LEDGER_ENABLED` | b | 1 | 0 |
| `PAPER_LAB_MAX_ORDER_RATE_PER_MIN` | b | 1 | 0 |
| `PAPER_OPTION_MARK_CACHE_SECONDS` | b | 1 | 0 |
| `PAPER_PIPELINE_ATR_STOP_MULTIPLE` | b | 3 | 0 |
| `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS` | b | 2 | 0 |
| `PAPER_PIPELINE_FLAT_PROBE_SIZING` | b | 3 | 0 |
| `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY` | b | 2 | 0 |
| `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR` | b | 2 | 0 |
| `PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY` | b | 1 | 0 |
| `PAPER_PIPELINE_PROBE_WEIGHT` | b | 2 | 0 |
| `PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER` | b | 2 | 0 |
| `PAPER_PIPELINE_REGIME_VETO_ENABLED` | b | 2 | 0 |
| `PAPER_PIPELINE_SKIP_REGIME_GATES` | b | 3 | 0 |
| `PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS` | b | 2 | 0 |
| `PAPER_PIPELINE_TIME_STOP_SESSIONS` | b | 2 | 0 |
| `PAPER_PIPELINE_TRAILING_STOP_ENABLED` | b | 2 | 0 |
| `PAPER_SLEEVES_DATABASE_URL` | b | 1 | 0 |
| `PAPER_SLEEVES_LEDGER_ENABLED` | b | 1 | 0 |
| `PAPER_SLEEVES_LEDGER_SWITCH_DATE` | b | 1 | 0 |
| `PAPER_TRADES_BRIDGE_EXCLUDED_STRATEGIES` | b | 1 | 0 |
| `PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED` | b | 3 | 0 |
| `RAG_EMBEDDING_PROVIDER` | b | 1 | 0 |
| `RAG_INDEX_LOOKBACK_DAYS` | b | 1 | 0 |
| `RAG_INDEX_MAX_DOCUMENTS` | b | 1 | 0 |
| `RAG_PORTFOLIO_CONTEXT_ENABLED` | b | 3 | 0 |
| `RAG_PORTFOLIO_CONTEXT_PROVIDER` | b | 1 | 0 |
| `RAG_RETRIEVAL_TOP_K` | b | 1 | 0 |
| `RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION` | b | 3 | 0 |
| `RISK_GATE_VALIDATION_OWNER_ENABLED` | b | 1 | 0 |
| `ROBINHOOD_LIMIT_BUFFER_BPS` | b | 1 | 0 |
| `ROBINHOOD_MIN_NOTIONAL_PER_ORDER` | b | 1 | 0 |
| `RULE_ARM_MAX_ACCOUNT_FRACTION` | b | 1 | 0 |
| `RULE_ARM_SLEEVES_ENABLED` | b | 1 | 0 |
| `RULE_ARM_SLEEVE_CASH` | b | 2 | 0 |
| `RULE_ARM_SLEEVE_WEIGHT_SCALE` | b | 1 | 0 |
| `RULE_STUDIES_ENABLED` | b | 2 | 0 |
| `RULE_STUDY_MAX_UNIVERSE_SYMBOLS` | b | 1 | 0 |
| `RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED` | b | 2 | 0 |
| `SECTOR_HEAT_CACHE_TTL_SECONDS` | b | 1 | 0 |
| `SENTIMENT_LLM_VERIFICATION_ENABLED` | b | 2 | 0 |
| `SENTIMENT_LLM_VERIFICATION_PROVIDER` | b | 1 | 0 |
| `VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED` | b | 2 | 0 |
| `VALIDATION_HARNESS_OOS_GATE_ENABLED` | b | 1 | 0 |

### Dynamic `getattr` sites (form c) — **38**

The key is not a literal, so no static analysis can attribute these to a field name.

| Site | Expression |
|---|---|
| `Gravity AI Review Suite.py:2689` | `getattr(_rh_settings, _MISSING_ATTR, None)` |
| `api/_redact.py:38` | `getattr(settings, k, None)` |
| `api/auth.py:165` | `getattr(settings, token_setting_name, None)` |
| `api/data_api.py:166` | `getattr(settings, flag_name, False)` |
| `api/pilots_api.py:2135` | `getattr(settings, name, None)` |
| `api/pilots_api.py:3855` | `getattr(settings, body.key)` |
| `api/pilots_api.py:5205` | `getattr(settings, key, None)` |
| `api/pilots_api.py:5310` | `getattr(settings, key, None)` |
| `api/pilots_api.py:6287` | `getattr(settings, key, None)` |
| `data/brokerage_credentials.py:125` | `getattr(_settings, k, None)` |
| `data/robinhood_portfolio.py:85` | `getattr(_settings, name, None)` |
| `db_config.py:207` | `getattr(settings, setting, None)` |
| `execution/agentic_preflight.py:1194` | `getattr(settings, name)` |
| `execution/extended_quotes.py:1018` | `getattr(settings, key, default)` |
| `execution/rule_shadow.py:670` | `getattr(live, name, None)` |
| `execution/rule_studies.py:261` | `getattr(settings_obj, PAPER_REGIME_FLOOR_KEY, None)` |
| `execution/rule_studies.py:1227` | `getattr(settings_obj, study.control_setting, None)` |
| `execution/rule_studies.py:1255` | `getattr(settings_obj, EXIT_RULES_TRAILING_KEY, False)` |
| `execution/rule_studies.py:1258` | `getattr(settings_obj, EXIT_RULES_TIME_STOP_KEY, 0)` |
| `execution/rule_studies.py:1304` | `getattr(settings_obj, DEFERRAL_LIVE_MULTIPLE_KEY, None)` |
| `execution/rule_studies.py:1332` | `getattr(settings_obj, SIZING_PROBE_KEY, None)` |
| `execution/rule_studies.py:1409` | `getattr(settings_obj, field_name)` |
| `execution/rule_studies.py:1425` | `getattr(settings_obj, name)` |
| `execution/rule_studies.py:1437` | `getattr(settings_obj, PAPER_REGIME_VETO_KEY, False)` |
| `execution/rule_study_queue.py:168` | `getattr(settings_obj, rs.EXIT_RULES_MULTIPLE_KEY, None)` |
| `execution/rule_study_queue.py:299` | `getattr(settings_obj, k, None)` |
| `execution/validation_owner.py:267` | `getattr(settings_obj, setting, None)` |
| `execution/validation_owner.py:292` | `getattr(settings_obj, setting, None)` |
| `llm/status_store.py:212` | `getattr(settings, attr, None)` |
| `observability/data_health.py:585` | `getattr(settings, name)` |
| `pilots/experiments.py:195` | `getattr(settings, name, None)` |
| `pilots/lab_scoreboard.py:713` | `getattr(_s, name, None)` |
| `pipeline/production_steps.py:3227` | `getattr(settings, name, None)` |
| `runtime_flags_writer.py:969` | `getattr(settings_module.settings, key, None)` |
| `runtime_flags_writer.py:978` | `getattr(settings_module.settings, key, None)` |
| `scripts/scoring_parity_diff.py:453` | `getattr(settings, key)` |
| `scripts/step5_4_verify_cycle.py:167` | `getattr(settings, key, None)` |
| `scripts/step5_4_verify_cycle.py:275` | `getattr(settings, name)` |

### Fields read via `os.environ` (form d) — 2 field(s)

`.env` is loaded into the `Settings` model directly by pydantic-settings; it is only
copied into the real `os.environ` when something calls `load_dotenv()`. A field read
this way therefore reads a *different source* than `settings.KEY` does — see CLAUDE.md's
"Credential reads MUST go through `settings.X`" convention for the class of bug this causes.

| Field | Reads | Also read via (a) |
|---|---|---|
| `GCLOUD_BIN` | 1 | **no** |
| `NO_VENV_REEXEC` | 1 | **no** |

---

_Regenerate: `python3 scripts/measure_settings_census.py --write`_
