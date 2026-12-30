"""
env_io.py
=========
Safe, allowlist-bounded read/write layer for the project ``.env`` file.

Relocated from ``gui/env_io.py`` to the repo root (F13, docs/
module_efficiency_redundancy_audit.md): this module is a safety-critical
SECRET_KEYS/ALLOWED_KEYS credential-write registry, imported directly by
production API code entirely outside the decommissioned ``gui/`` package
(``api/pilots_api.py``, ``api/_redact.py``, ``api/data_api.py``,
``investyo_mcp_server.py``, ``runtime_flags_writer.py``, and others) —
living inside a frozen, no-new-development package was an architectural
inversion for code the live backend genuinely depends on. ``gui/env_io.py``
is now a thin re-export shim so the frozen Command Center's own internal
imports (``from gui import env_io`` / ``from shared.env_io import X``) keep
working unchanged; see that file's own docstring.

Originally written for, and still used by, the Command Center's **Settings
Manager** and **Strategy Matrix** tabs.

Why a dedicated module
----------------------
The GUI lets an operator tune non-secret runtime parameters (risk-free rate,
Kelly fraction, default tickers, signal weights, disabled modules, …) without
hand-editing ``.env``.  Doing this safely requires three guarantees that this
module centralizes and enforces:

1.  **Secrets are never written and never echoed in cleartext.**  Keys in
    :data:`SECRET_KEYS` (API keys, passwords, TOTP secrets, webhooks) are
    read-only from the GUI's perspective: :func:`read_settings` returns a masked
    placeholder (``"•••• set"`` / ``"(unset)"``) for them, and
    :func:`write_setting` raises :class:`SecretWriteError` if asked to modify one
    (CONSTRAINT #3).

2.  **Only known tunables are writable.**  :func:`write_setting` rejects any key
    not in :data:`ALLOWED_KEYS`, so a GUI bug or a crafted form value cannot
    inject arbitrary keys into ``.env``.

3.  **Values are serialized exactly as pydantic-settings expects.**  List/dict
    fields (``DEFAULT_TICKERS``, ``SIGNAL_WEIGHTS``, ``DISABLED_SIGNAL_MODULES``)
    are JSON-encoded so ``settings.Settings()`` re-parses them on the next
    launch; scalars are written verbatim.

The module uses ``python-dotenv`` (already a dependency) — ``dotenv_values`` for
reading and ``set_key`` for writing — so existing comments and unrelated keys in
``.env`` are preserved across edits.

Classification completeness
----------------------------
Every field on ``settings.Settings`` must appear in exactly one of
:data:`ALLOWED_KEYS`, :data:`SECRET_KEYS`, or :data:`EXCLUDED_FROM_GUI` (the
last for filesystem paths and fail-closed command flags that are deliberately
neither — see that set's own docstring). ``tests/test_gui_env_io.py::
test_every_settings_field_is_classified`` enforces this so a batch of new
``Settings`` fields can never again ship without a corresponding allowlist
decision (the gap this module accumulated before the 2026-08 audit).

Persistence model
------------------
Writes land in ``.env`` and therefore take effect on the **next** orchestrator /
GUI launch (``Settings()`` reads ``.env`` once at process start; there is no
hot-reload).  The Settings tab makes this explicit to the operator.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from dotenv import dotenv_values, set_key

from settings import ENV_PATH

logger = logging.getLogger(__name__)

# Repo root = this file's own directory (env_io.py lives at the repo root as
# of the F13 relocation above). ENV_PATH itself lives in settings.py — the
# single source of truth every `.env` locator in the codebase must import
# instead of re-deriving (see that module's comment for why three
# independent locators used to disagree with each other). Unused within
# this module today (kept correct rather than removed, in case a future
# caller needs it) -- was ``.parent.parent`` before the relocation, when
# this file lived one directory deeper at gui/env_io.py.
_REPO_ROOT = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Key classification
# ---------------------------------------------------------------------------
# NON-secret tunables the GUI may write. Each maps to a pydantic Settings field.
# Keep this list aligned with settings.py; anything not here is rejected.
ALLOWED_KEYS: tuple[str, ...] = (
    # Financial constants
    "RISK_FREE_RATE",
    "MARKET_RISK_PREMIUM",
    "REQUIRED_RETURN_RATE",
    "MAX_PORTFOLIO_HEAT",
    # Position sizing
    "KELLY_FRACTION",
    "KELLY_CAP",
    "VOL_TARGET",
    "MAX_LEVERAGE",
    "MAX_POSITION_WEIGHT",
    # Portfolio-level gross exposure cap + cap-aware escalation + cap-event
    # audit/alerting (sizing/position_sizer.py, sizing/cap_audit_store.py)
    "MAX_PORTFOLIO_GROSS",
    "SIZING_CAP_ESCALATION_ENABLED",
    "SIZING_CAP_ESCALATION_THRESHOLD_CYCLES",
    "SIZING_CAP_ESCALATION_FACTOR",
    "SIZING_CAP_AUDIT_ENABLED",
    "SIZING_CAP_ALERT_ENABLED",
    "SIZING_CAP_ALERT_THRESHOLD_PCT",
    # Symbol rating history (rating/symbol_rating.py, rating/symbol_rating_store.py)
    "SYMBOL_RATING_ENABLED",
    "SYMBOL_RATING_BAD_SCORE_THRESHOLD",
    "SYMBOL_RATING_AUTO_DROP_ENABLED",
    "SYMBOL_RATING_DROP_THRESHOLD_CYCLES",
    # Risk gate
    "MAX_CORRELATION",
    "DAILY_LOSS_LIMIT_PCT",
    "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION",  # float — unpriced paper marks written to $0 up to this share of equity (2026-11-30)
    "MAX_ORDER_RATE_PER_MIN",
    "EXECUTION_PRIORITY_QUEUE_ENABLED",
    "EXECUTION_QUEUE_LEAK_RATE_PER_SEC",
    "EXCURSION_INTRADAY_ENABLED",
    "FORWARD_TEST_ENABLED",
    "FORWARD_TEST_SLEEVE_CASH",
    "FORWARD_TEST_MAX_ACCOUNT_FRACTION",
    "FORWARD_TEST_REBALANCE_BAND",
    "FORWARD_TEST_SKIP_REGIME_GATES",
    "MODULE_SLEEVES_ENABLED",
    "MODULE_SLEEVE_TOP_K",
    "MODULE_SLEEVE_CASH",
    "MODULE_SLEEVE_MAX_HOLD_DAYS",
    "MODULE_SLEEVE_MAX_ACCOUNT_FRACTION",
    "RULE_STUDIES_ENABLED",  # bool — rule-study shadow ledger over main_pipeline entries (2026-11-23)
    "RULE_STUDY_MAX_UNIVERSE_SYMBOLS",  # int — universe cap for open rule-study shadow legs (2026-11-23)
    "RULE_ARM_SLEEVES_ENABLED",  # bool — S3 rule-arm paper sleeves (Stage 2, 2026-11-24); off = exits only
    "RULE_ARM_SLEEVE_CASH",  # float — fixed sizing base per rule-arm sleeve (2026-11-24)
    "RULE_ARM_SLEEVE_WEIGHT_SCALE",  # float — common factor on rule-arm sleeve weights (2026-11-24)
    "RULE_ARM_MAX_ACCOUNT_FRACTION",  # float — rule-arm sleeves' combined gross backstop (2026-11-24)
    "RULE_STUDY_AUTO_ADOPT_ENABLED",  # bool — Stage 3 auto-adoption of frozen ADOPT reads, paper keys only (2026-11-24)
    "RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED",  # bool — queued rule studies activate when a slot frees, paper shadow only (D1 PR 2)
    "PAPER_PIPELINE_REGIME_VETO_ENABLED",  # bool — paper-only full regime veto (S3 arm F's rule, 2026-11-24)
    "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER",  # Optional[float] — paper-only regime size floor; None = HMM_BEAR_MIN_SIZE_MULTIPLIER (2026-11-24)
    "EDGE_RATIO_SCORING_MIN_TRADES",
    "EDGE_RATIO_SCORING_LOOKBACK_TRADES",
    "EDGE_RATIO_SCORING_PRIOR_TRADES",
    "EDGE_RATIO_SCALE_TOLERANCE",
    "HMM_RISK_OFF_BLOCK_THRESHOLD",
    "HMM_REGIME_GATE_MODE",  # size_down | block -- DANGEROUS_KEYS member (settings_keysets.py)
    "HMM_BEAR_MIN_SIZE_MULTIPLIER",
    "ADVISORY_MACRO_SCORE_PENALTY",
    "RISK_GATE_ENFORCE_MARKET_HOURS",
    "MACRO_REGIME_GATE_ENABLED",
    # Meta-labeling
    "META_LABEL_MIN_CONFIDENCE",
    # Input-feature (PSI) drift detection (validation/covariate_drift.py,
    # scripts/preflight_check.py). Non-secret, warning-only diagnostic flag
    # -- carries no credential.
    "FEATURE_DRIFT_PSI_ENABLED",
    "FORECAST_BACKFILL_HORIZONS",
    "FORECAST_BACKFILL_LOOKBACK_YEARS",
    "FORECAST_BACKFILL_MOMENTUM_WINDOW",
    "FORECAST_BACKFILL_VOL_SHORT_WINDOW",
    "FORECAST_BACKFILL_VOL_LONG_WINDOW",
    "FORECAST_BACKFILL_RSI_WINDOW",
    "FORECAST_BACKFILL_MACD_FAST",
    "FORECAST_BACKFILL_MACD_SLOW",
    "FORECAST_BACKFILL_VOL_RATIO_WINDOW",
    "FORECAST_BACKFILL_TRAIN_SPLIT",
    "FORECAST_BACKFILL_N_ESTIMATORS",
    "FORECAST_BACKFILL_MAX_DEPTH",
    "FORECAST_BACKFILL_RANDOM_STATE",
    "FORECAST_BACKFILL_CLASSIFIER_TYPE",
    # Opt-in gate for a real SEC EDGAR fetch per ticker (accrual_ratio/
    # gross_profitability/sector) inside step 2 -- no credential, no
    # dangerous write; a GUI bug here can only make a training run slower.
    "FORECAST_BACKFILL_SNEQR_QUALITY_FACTS_ENABLED",
    # Opt-in live counterpart: feeds SNEQR's two raw inputs from SEC EDGAR
    # into the live cycle universe. A signal-input switch like
    # SIGNAL_WEIGHTS / DISABLED_SIGNAL_MODULES / FINBERT_ENABLED (all
    # GUI-writable, none in settings_keysets.DANGEROUS_KEYS): it changes
    # scores, not an execution or write gate.
    "SNEQR_LIVE_QUALITY_FACTS_ENABLED",
    # Wall-clock deadline for the async forecast-backfill job's worker
    # subprocess (ml/forecast_backfill_job.py) -- a timeout tunable, same
    # treatment as RH_LOGIN_DEADLINE_SECONDS below.
    "FORECAST_BACKFILL_DEADLINE_SECONDS",
    # Master switch for the async forecast-backfill job itself (spawns a
    # subprocess that retrains and OVERWRITES production ml/models/meta_*.pkl
    # artifacts read by live inference). GUI-writable like every other
    # non-secret tunable, but also a settings_keysets.DANGEROUS_KEYS member
    # (SAFETY_CRITICAL_KEY_REASONS), requiring typed confirmation on write
    # regardless of editor -- see its own settings.py Field docstring for
    # the full reasoning. POST /pilots/forecast_backfill/{run,cancel} remain
    # independently gated by the FOLLOW_API_TOKEN command token regardless
    # of this flag's own GUI-writability.
    "FORECAST_BACKFILL_ENABLED",
    "META_LABELING_BACKFILL_BRIDGE_ENABLED",
    # Non-secret tunables for the bridge above -- neither is a master
    # enable/execution switch itself (that's the flag above, the
    # DANGEROUS_KEYS member), so these three are plain ALLOWED_KEYS: which
    # signals opt in, and the live horizon default/per-signal override.
    "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS",  # JSON-encoded list[str]; see _JSON_KEYS
    "META_LABELING_BACKFILL_DEFAULT_HORIZON_DAYS",
    "META_LABELING_BACKFILL_LIVE_HORIZON_DAYS",  # JSON-encoded dict[str, int]; see _JSON_KEYS
    # Observability / runtime
    # Heuristic multiplier the check_overnight_liquidity MCP tool uses to
    # approximate depth notional from ADV (e.g. 0.01 = 1% ADV). Non-secret,
    # plain float tunable -- no credential material.
    "OVERNIGHT_LIQUIDITY_DEPTH_HEURISTIC",
    "LOG_LEVEL",
    "DRY_RUN",
    # Total seconds budgeted for the daemon's graceful teardown (see
    # settings.py's own field docstring for the full shutdown-budget ladder).
    # Non-secret; a GUI bug here can only make shutdown less graceful, never
    # leak a credential or enable a dangerous action.
    "DAEMON_SHUTDOWN_TIMEOUT_SECONDS",
    # The daemon's internal timer cadence. Writable via the Pilots API's
    # PUT /automation/schedule/interval (api/pilots_api.py) and the GUI.
    # Applied live via daemon_client.set_interval() -> the Control API ->
    # OrchestratorDaemon.set_interval() when the daemon is reachable over
    # loopback HTTP; degrades to "next_daemon_restart" only on an
    # unreachable/misconfigured daemon (the response's own `applies` field
    # reflects which actually happened, never assumed).
    "ORCHESTRATOR_INTERVAL_SECONDS",
    # Gate automatic pipeline runs to extended market hours.
    "ORCHESTRATOR_EXTENDED_HOURS_ONLY",
    # Read-only pipeline-stall watchdog (desktop/daemon_runtime.py's
    # maybe_alert_on_pipeline_stall). Non-secret; a GUI bug here can only
    # change whether/how soon a WARNING alert fires -- it never cancels a
    # run, restarts the daemon, or bypasses any write gate.
    "PIPELINE_STALL_ALERT_ENABLED",
    "PIPELINE_STALL_ALERT_SECONDS",
    # Read-only daemon memory watch (maybe_warn_on_memory, 2026-11-25). Same blast
    # radius as the stall watchdog: it can only change whether a WARNING fires.
    "DAEMON_MEMORY_GUARD_ENABLED",
    "DAEMON_MEMORY_WARN_RSS_GB",
    "DAEMON_MEMORY_WARN_AVAILABLE_GB",
    # Structural per-step timeout for AsyncPipelineRunner.run() (pipeline/runner.py).
    # Non-secret; a GUI bug here can only change how soon a wedged step fails.
    "PIPELINE_STEP_TIMEOUT_SECONDS",
    # How long the daemon joins a finished cycle's threads before freeing the
    # run slot (desktop/daemon_runtime.py). Non-secret; leftover threads of a
    # closed cycle write nothing (pipeline/cycle_abandon.py).
    "DAEMON_CYCLE_THREAD_JOIN_SECONDS",
    # Cross-process settings hot-reload for the persistent orchestrator
    # daemon (desktop/orchestrator_daemon.py). Non-secret operational
    # tunables; a GUI bug here can only change how often/whether the daemon
    # notices a settings-store write made by another process, never leak a
    # credential or bypass a write gate.
    "RUNTIME_FLAGS_REFRESH_ENABLED",
    "RUNTIME_FLAGS_REFRESH_INTERVAL_SECONDS",
    # Robinhood device-approval login worker timing (data/robinhood_login.py).
    # Non-secret timeout tunables, no credential material — a GUI bug here can
    # only make a login attempt time out sooner/later or wait a different
    # grace period on cancel, never leak a credential or bypass a gate.
    "RH_LOGIN_DEADLINE_SECONDS",
    "RH_LOGIN_GRACE_SECONDS",
    "RH_LOGIN_STARTUP_SECONDS",
    # Broker closed-trade ingest (data/broker_fills_store.py) + universe
    # retention for recently-closed positions. All non-secret operator
    # tunables — no credential material, no dedicated write-endpoint gate.
    "BROKER_TRADE_INGEST_ENABLED",
    "RH_ORDER_INGEST_BUDGET_SECONDS",
    "RH_ORDER_SYMBOL_RESOLVE_MAX",
    "CLOSED_POSITION_RETENTION_DAYS",
    "CLOSED_POSITION_RETENTION_MAX_SYMBOLS",
    "EVAL_BROKER_TRADES_ENABLED",
    # Hosts api/pilots_api.py inside the orchestrator daemon process on
    # PILOTS_API_PORT. Non-secret; the follow write-path's command token
    # (FOLLOW_API_TOKEN) stays in SECRET_KEYS.
    "PILOTS_API_ENABLED",
    "PILOTS_API_PORT",
    "JOBS_API_ENABLED",
    # Public OAuth issuer hostname advertised by investyo_mcp_server.py
    # --auth-mode oauth (MCP_OAUTH_ENABLED). Non-secret -- a public URL, not a
    # credential; the actual OAuth trust boundary is MCP_OAUTH_PASSWORD
    # (SECRET_KEYS above). MCP_OAUTH_ENABLED itself stays out of ALLOWED_KEYS
    # -- see EXCLUDED_FROM_GUI below.
    "MCP_OAUTH_ISSUER_URL",
    # Execution mode toggle — pipeline paper trading (FMP paper ledger) vs.
    # going live (no automated orders; Robinhood queue only). Writeable from
    # the execution-mode selector. Never a secret.
    "PAPER_TRADING",
    "MARKET_DATA_PROVIDER",
    "MARKET_DATA_QUOTE_TTL_SECONDS",
    # float seconds: how old a usable FMP /quote a cycle step (CYCLE_...) or the
    # fundamentals refresh (FUNDAMENTALS_...) may reuse (data/market_data.py)
    "CYCLE_QUOTE_REUSE_SECONDS",
    "FUNDAMENTALS_QUOTE_REUSE_SECONDS",
    "MARKET_DATA_BARS_TTL_SECONDS",
    "API_BAR_CACHE_TTL_SECONDS",  # int — API-side read-only bar cache (shared/api_bar_cache.py)
    # In-process, never-persisted quote-latency instrumentation
    # (market_data_latency.py) feeding Mission Control's data-latency
    # heatmap. Non-secret, read-only diagnostic -- carries no credential.
    "MARKET_DATA_LATENCY_TRACKING_ENABLED",
    "BROWSER_DIAGNOSTICS_ENABLED",  # non-secret opt-in dependency flags, no credential material
    "BROWSER_DIAGNOSTICS_TIMEOUT_SECONDS",
    # Forecasting / fundamentals tunables (non-secret; see forecasting_engine.py
    # + data/market_data.py).
    "FORECAST_USE_GARCH_SIGMA",   # bool — GJR-GARCH sigma into Monte Carlo (rollback lever)
    "FORECAST_PROPHET_WEIGHT",    # float [0,1] — Prophet ensemble overlay weight
    # Math-calibration audit additions (docs/known_issues/forecast_ito_double_
    # correction_and_horizon_units.md). Non-secret modelling tunables, no
    # credential material.
    "FORECAST_MC_RANDOM_SEED",    # Optional[int] — Student-t MC shadow RNG seed (Gaussian MC is closed-form); None = non-deterministic
    "FORECAST_CLAMP_SIGMA_K",     # float — F2 clamp: drop a model whose |log-return| > k*sigma_GARCH*sqrt(h); <=0 disables
    "FORECAST_INPUT_PRICE_TOLERANCE",  # float — F2: drop a model whose anchor price is > this fraction off the last close; <=0 disables
    "FORECAST_NAIVE_GATE_ENABLED",  # bool — F3: publish the naive-gated forecast (default False = shadow-record only)
    "FORECAST_NAIVE_GATE_MIN_IMPROVEMENT",  # float — F3: required relative median |log error| improvement over naive (0.005 = 0.5%)
    "FORECAST_NAIVE_GATE_MIN_OBS",  # int — F3: min NON-overlapping scored outcomes (n_eff) per symbol x horizon before a model can be admitted
    "FORECAST_NAIVE_GATE_MAX_P_VALUE",  # float — naive gate: max one-sided p-value for beating naive, split over the models tested (0.05; 1.0 = test off)
    "FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK",  # float — F3: shrink inverse-error gate weights toward equal (0 = off, 1 = equal; default 0.5)
    "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED",  # bool — ForecastTracker looks up each row's own due-date close instead of today's price
    "FORECAST_SKILL_WEIGHTING_ENABLED",  # bool — opt-in inverse-RMSE skill-weighted blend
    "FORECAST_SKILL_WINDOW_DAYS", # int — rolling RMSE window (days) for skill weighting
    "FORECAST_MODEL_PERSISTENCE_ENABLED",  # bool — Prophet artifact persistence
    "FORECAST_MODEL_RETRAIN_DAYS",         # int — persisted-model staleness window (days)
    # lgbm_ranker native MultiIndex CPCV support (ml/lgbm_ranker.py, PR #650/#651).
    # Non-secret model-training tunable, no credential material.
    "LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED",  # bool — real t1-based purge instead of flatten+default-t1
    "ADVISORY_REUSE_PIPELINE_COMPUTE",     # bool — OUTPUT-CHANGING: reuse pipeline GARCH/forecast in advisory overlay
    "FUNDAMENTALS_SOURCE",        # "yahoo" | "yfinance_info"
    "BETA_LOOKBACK_DAYS",         # int — beta computation lookback (days)
    "ADVISORY_ONLY",              # bool — execution quarantine
    # Universe / signals (JSON-encoded)
    "DEFAULT_TICKERS",
    # NOTE: NO_VENV_REEXEC does not belong in this "JSON-encoded" comment group
    # (it's a plain scalar, not JSON) -- left here rather than reshuffled since
    # moving it risks a merge collision with concurrent edits to this list.
    # More importantly: a GUI/.env write to this key is structurally INERT for
    # its actual purpose. scripts/_bootstrap.py reads NO_VENV_REEXEC via a real
    # shell-exported environment variable BEFORE .env is ever parsed --
    # categorically, on every invocation -- so only an actually-exported shell
    # variable (e.g. `NO_VENV_REEXEC=1 python3 scripts/...`) has any effect;
    # writing it through this module only ever updates .env, which is read
    # too late to matter. It correctly stays in ALLOWED_KEYS rather than
    # EXCLUDED_FROM_GUI (that set is reserved for filesystem-path fields per
    # its own header comment, and NO_VENV_REEXEC is not a secret either, so
    # per this file's 2026-08-08 "GUI-writability is gated on secrecy alone"
    # policy it is correctly classified here) -- this comment documents the
    # limitation honestly rather than silently leaving a no-op GUI control.
    "NO_VENV_REEXEC",
    "SIGNAL_WEIGHTS",
    "DISABLED_SIGNAL_MODULES",
    # State API CORS policy — non-secret list of allowed browser origins
    # (JSON-encoded; see _JSON_KEYS). GUI-writable.
    "CORS_ALLOWED_ORIGINS",
    # Prompt Registry tunables (non-secret; credentials live in SECRET_KEYS below).
    # See docs/plans/PROMPT_REGISTRY_PLAN.md §8 and settings.PROMPT_REGISTRY_*.
    "PROMPT_REGISTRY_ENABLED",   # bool master switch (baseline-only when False)
    "PROMPT_REGISTRY_BACKEND",   # "http" | "local" | "firestore"
    "PROMPT_REGISTRY_PINS",      # JSON dict {"prompt_id": "version"} — rollback lever
    # Tier 9 — Claude + Gemini commentary toggles (non-secret).  Credentials
    # (ANTHROPIC_API_KEY / GEMINI_API_KEY) live in SECRET_KEYS below per
    # CONSTRAINT #3 — they are NEVER GUI-writable.
    "LLM_COMMENTARY_ENABLED",            # bool master switch (default False)
    "LLM_COMMENTARY_RATIONALE_PROVIDER", # "claude" | "none"
    "LLM_COMMENTARY_ALERT_PROVIDER",     # "gemini" | "none"
    "LLM_COMMENTARY_ALERT_CLAUDE_MODEL",  # str: Claude model for watch-alert commentary only
    "LLM_COMMENTARY_ALERT_BACKGROUND",    # bool: send alerts with commentary off the cycle (default True)
    "LLM_COMMENTARY_ALERT_MAX_CONCURRENCY",
    "LLM_COMMENTARY_ALERT_BATCH_DEADLINE_SECONDS",
    "WATCH_ALERT_OUTBOX_MAX_AGE_HOURS",   # float: drop outbox alerts older than this at replay
    "WATCH_ALERT_DIGEST_THRESHOLD",       # int: more alerts than this in a cycle go out as one digest
    # Age bound (hours) for TRANSIENT last-call verdicts in llm/status_store.py
    # (non-secret scalar; auth/ok verdicts are fingerprint-bound, not age-bound).
    "LLM_STATUS_MAX_AGE_HOURS",
    # AI Control Center toggles (non-secret).  These master switches were
    # previously settable only by hand-editing .env; the Control Center tab
    # surfaces them.  Provider credentials (ANTHROPIC/GEMINI/OPENAI keys) stay
    # in SECRET_KEYS below — CONSTRAINT #3, never GUI-writable.
    "GRAVITY_AI_RUNNER_ENABLED",         # bool — Gravity AI runner (Claude+Gemini)
    "OPAL_RESEARCH_ENABLED",             # bool — Opal research agent (OpenAI or Gemini)
    "OPAL_RESEARCH_PROVIDER",            # "openai" | "gemini" | "none"
    "OPAL_RESEARCH_MODEL",               # e.g. "gpt-4o" or "gemini-2.5-flash"
    # Gemini Live & Chat model tunables (non-secret). GEMINI_API_KEY is in SECRET_KEYS.
    # Client-level request timeout for the interactive AI chat endpoints
    # (POST /api/chat, /ws/chat/live). Non-secret; a GUI bug here can only
    # change how soon a stalled provider call is given up on.
    "AI_CHAT_TIMEOUT_SECONDS",
    "GEMINI_LIVE_CHAT_ENABLED",
    "GEMINI_LIVE_CHAT_MODEL",
    "GEMINI_LIVE_VOICE_NAME",
    "GEMINI_CHAT_MODEL",
    "ANTHROPIC_CHAT_MODEL",
    # Multi-model & Local Open Source LLM tunables (non-secret). LOCAL_LLM_API_KEY is in SECRET_KEYS.
    "LOCAL_LLM_BASE_URL",
    "LOCAL_LLM_MODEL",
    "AI_CHAT_DEFAULT_PROVIDER",
    "AI_CHAT_DEFAULT_MODEL",
    # AI-Assisted Credibility Filtering (Sentiment Pipeline Phase 2 PR2,
    # signals/credibility.py). Non-secret; provider credentials (ANTHROPIC/
    # GEMINI/OPENAI keys) stay in SECRET_KEYS below — CONSTRAINT #3.
    "SENTIMENT_LLM_VERIFICATION_ENABLED",            # bool master switch (default False)
    "SENTIMENT_LLM_VERIFICATION_PROVIDER",           # "claude" | "gemini" | "openai" | "none"
    "SENTIMENT_LLM_VERIFICATION_MAX_CALLS_PER_CYCLE",  # int — per-batch LLM call budget
    # RAG-Powered Portfolio Contextualizer (Phase 2 PR3; non-secret). Provider
    # credentials (ANTHROPIC/GEMINI/OPENAI keys) stay in SECRET_KEYS below —
    # CONSTRAINT #3, never GUI-writable.
    "RAG_PORTFOLIO_CONTEXT_ENABLED",      # bool — master switch
    "RAG_PORTFOLIO_CONTEXT_PROVIDER",     # "claude" | "gemini" | "none"
    "RAG_EMBEDDING_PROVIDER",             # "openai" | "gemini"
    "RAG_INDEX_MAX_DOCUMENTS",            # int — FAISS index FIFO eviction cap
    "RAG_RETRIEVAL_TOP_K",                # int — nearest-neighbor count per query
    "RAG_INDEX_LOOKBACK_DAYS",            # int — indexing scan window (days)
    # FRED (data_engine.py). Non-secret timeout tunable -- FRED_API_KEY itself
    # is in SECRET_KEYS. fredapi has no timeout of its own; this is scoped via
    # socket.setdefaulttimeout() around each call (see _bounded_fred_timeout).
    "FRED_REQUEST_TIMEOUT_SECONDS",
    # Financial Modeling Prep (data/fmp_client.py + its consumers). All 27 keys
    # below are non-secret operational tunables; the credential itself
    # (FMP_API_KEY) is in SECRET_KEYS — CONSTRAINT #3, never GUI-writable.
    # Every default reproduces today's exact behavior: the nine feed master
    # switches default False, and the client-tuning knobs are only ever
    # consulted once a request is actually being made. FMP_ECON_INDICATORS is a
    # comma-separated STRING (the SENTIMENT_SOURCES convention), NOT a
    # _JSON_KEY — do not add it there.
    "FMP_BASE_URL",                       # str  — API base (the '/stable' family)
    "FMP_TIMEOUT_SECONDS",                # float — per-request HTTP timeout
    "FMP_MIN_REQUEST_INTERVAL_SECONDS",   # float — issuance spacing (0.25 = 240/min)
    "FMP_MAX_RETRIES",                    # int  — retries on 429/5xx only
    "FMP_RETRY_BACKOFF_SECONDS",          # float — exponential-backoff base
    "FMP_COOLDOWN_THRESHOLD",             # int  — consecutive failures that open the breaker
    "FMP_COOLDOWN_SECONDS",               # float — how long the breaker stays open
    "FMP_USAGE_METER_ENABLED",            # bool — byte ledger + bulk admission + EOD runaway cap
    "FMP_PLAN_30D_LIMIT_MB",              # int  — BASE plan 30-day data limit (MB)
    "FMP_PLAN_BOOST_MB",                  # int  — temporary boost MB (0 = none)
    "FMP_PLAN_BOOST_UNTIL",               # str  — ISO datetime the boost ends (naive = US/Eastern)
    "FMP_BULK_DAILY_BUDGET_MB",           # int  — bulk-job MB per noon-to-noon ET day
    "FMP_BULK_WEEKLY_BUDGET_MB",          # int  — bulk-job MB per trailing 7 days
    "FMP_QUOTES_ENABLED",                 # bool — also needs MARKET_DATA_PROVIDER=fmp
    "FMP_BARS_ENABLED",                   # bool — also needs MARKET_DATA_PROVIDER=fmp
    "FMP_FUNDAMENTALS_ENABLED",           # bool — also needs FUNDAMENTALS_SOURCE=fmp
    "FMP_ANALYST_ENABLED",                # bool — diagnostic analyst columns
    "FMP_EARNINGS_ENABLED",               # bool — Earnings_Date second source + surprises
    "FMP_NEWS_ENABLED",                   # bool — company-news primary source (news_catalyst + sentiment_sources)
    "FMP_MACRO_ENABLED",                  # bool — treasury/econ into macro_history
    "FMP_ECON_CALENDAR_ENABLED",           # bool — economics calendar diagnostic feed
    "FMP_INSIDER_ENABLED",                # bool — per-symbol insider statistics
    "FMP_SECTOR_SNAPSHOT_ENABLED",        # bool — 2 dated sector snapshots per cycle
    "FMP_PEERS_ENABLED",                  # bool — on-demand GET /data/peers/{symbol} lookup
    "FMP_UNIVERSE_ENABLED",               # bool — S&P 500 historical constituent-changes primary source (universe_engine.py)
    "FMP_SCREENER_ENABLED",               # bool — symbol search + sector/industry screener (GET /data/symbol-search, /data/screener, /data/screener/filters)
    "FMP_PROFILE_ENABLED",                # bool — master switch for FMP company profile wrapper (/profile)
    "FMP_FALLBACK_ENABLED",               # bool — fall through to yfinance/Yahoo
    "FMP_QUOTES_REALTIME",                # bool — label FMP quotes real-time (unverified on Starter)
    "FMP_BARS_ADJUSTMENT",                # str  — EOD variant; 'dividend-adjusted' matches yfinance
    "EOD_BAR_STORE_ENABLED",              # bool — studies read FMP bar history via data/eod_bar_store.py; false stops the lab
    "FMP_ANALYST_REFRESH_HOURS",          # int  — analyst cadence gate
    "FMP_EARNINGS_REFRESH_HOURS",         # int  — earnings cadence gate (near a stored event)
    "FMP_EARNINGS_NEAR_EVENT_DAYS",       # int  — days either side of an event that use the near cadence
    "FMP_EARNINGS_STALE_HOURS",           # int  — earnings cadence away from an event (<= 48)
    "FMP_EARNINGS_FETCH_LIMIT",           # int  — rows per /earnings call, newest first (0 = full history)
    "FMP_DIVIDENDS_RECENT_LIMIT_ENABLED", # bool — /dividends limit=N for corporate actions + catalyst calendar
    "FMP_INSIDER_REFRESH_DAYS",           # int  — insider cadence gate
    "FMP_INSIDER_MIN_LAG_DAYS",           # int  — quarter-close lag before an aggregate is read
    "FMP_ECON_INDICATORS",                # str  — comma-separated series names (not JSON)
    "FMP_NEWS_PAGE_LIMIT",                # int  — articles per /news/stock page
    "FMP_NEWS_MAX_PAGES",                 # int  — pagination ceiling per symbol per call
    "FMP_NEWS_INCREMENTAL_PAGE_LIMIT",    # int  — articles per page for the news store's newest-gap fetch
    "FMP_NEWS_BATCH_SYMBOLS",             # int  — symbols per merged news stream request (<= 1 disables batching)
    "FMP_NEWS_BATCH_PAGE_LIMIT",          # int  — articles per page of the merged batch stream
    "NEWS_HEADLINE_FULL_REFRESH_SECONDS", # float — FMP news store safety re-walk period
    "FMP_MAX_SECONDS_PER_CYCLE",          # float — per-cycle wall-clock budget
    # Jules coding-agent API (data/jules_client.py). The credential itself
    # (JULES_API_KEY) is in SECRET_KEYS — CONSTRAINT #3, never GUI-writable.
    "JULES_ENABLED",                      # bool — Jules coding-agent master switch; also a DANGEROUS_KEYS member (settings_keysets.py)
    "JULES_REQUEST_TIMEOUT_SECONDS",      # int — HTTP timeout for data/jules_client.py requests
    "JULES_APPROVAL_TTL_SECONDS",         # int — pending dispatch-approval TTL (data/jules_client.py)
    "JULES_DISPATCH_COOLDOWN_SECONDS",    # float — min seconds between dispatch_session() calls
    # Robinhood execution bridge & portfolio controls
    "ROBINHOOD_EXECUTION_MODE",
    # off | shadow | primary -- which process writes the Robinhood queue
    # (step 5.2). Non-secret; a DANGEROUS_KEYS member (settings_keysets.py).
    "DAEMON_AGENTIC_QUEUE_MODE",
    "ROBINHOOD_MAX_NOTIONAL_PER_ORDER",
    "ROBINHOOD_MIN_NOTIONAL_PER_ORDER",   # float — BUY round-up floor (only within cap, 5% name cap, buying power); DANGEROUS_KEYS member (settings_keysets.py)
    "ROBINHOOD_LIMIT_BUFFER_BPS",
    "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED",  # bool — agentic preflight HMM/regime BUY veto; DANGEROUS_KEYS member (settings_keysets.py)
    "ROBINHOOD_AUTO_REFRESH_ENABLED",
    "ROBINHOOD_SCHEDULED_LOGIN_ENABLED",  # bool — daemon's daily login prompt; DANGEROUS_KEYS member (settings_keysets.py)
    "ROBINHOOD_SCHEDULED_LOGIN_TIME_ET",  # str  — "HH:MM" US/Eastern for the scheduled login
    "ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET",  # str  — "HH:MM" US/Eastern evening cut-off (no login started after it)
    # GUI-writable by operator decision (previously excluded as a "hand-set
    # only" master switch -- see settings.py's own BROKERAGE_CONNECT_ENABLED
    # field docstring). The brokerage-credential connect/disconnect endpoints
    # remain gated by two further independent checks regardless of this
    # flag's own writability: FOLLOW_API_TOKEN and a loopback-only request
    # check (api/pilots_api.py::require_brokerage_connect_enabled).
    "BROKERAGE_CONNECT_ENABLED",
    # Concurrency limits
    "ADVISORY_MAX_CONCURRENCY",
    # Spread-out downloads (#1613) and advisory live quotes (#1615/#1620):
    # non-secret download-volume tunables, classified 2026-12-02 after the
    # nightly's test_every_settings_field_is_classified caught them.
    "ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY",  # bool — live /quote only for buy-side/held candidates
    "BARS_INTRADAY_REFRESH_MINUTES",        # float — min minutes between refetches of today's in-progress bar
    "YAHOO_RSS_MIN_REFETCH_HOURS",          # float — per-symbol Yahoo RSS refetch interval
    "YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE",      # int — Yahoo RSS symbols fetched per cycle
    "FORECAST_MAX_CONCURRENCY",
    "DATA_FETCH_MAX_CONCURRENCY",
    # Per-sub-fetch timeout bounding fetch_all_data_async()'s three concurrent
    # tasks -- see docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md.
    "DATA_FETCH_TASK_TIMEOUT_SECONDS",
    "DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT",  # bool — opt-in keep of symbols finished before a batch timeout (2026-11-16)
    "DATA_FETCH_PARTIAL_MIN_COVERAGE",  # float 0-1 — coverage floor for a salvaged technical batch
    # Wall-clock ceiling on ProcessingEngine.calculate_fundamental_metrics()'s
    # per-ticker HistoricalStore.get_fundamentals() refresh loop -- see the same
    # known-issues doc's "Follow-up 3" section.
    "PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE",
    # Historical persistence & DB controls
    "HISTORICAL_STORE_ENABLED",
    "BARS_BACKFILL_DAYS",
    "FUNDAMENTALS_REFRESH_DAYS",
    "MACRO_REFRESH_HOURS",
    "PIT_CAPTURE_ENABLED",
    "SNAPSHOT_HISTORY_DAYS",
    "SNAPSHOT_CONVICTION_DELTA_THRESHOLD",
    # GUI-writable by operator decision (previously excluded from this
    # allowlist as "hand-set only" master switches -- see settings.py's own
    # UNIVERSE_SYNC_ENABLED/AGENTIC_DISCOVERY_ENABLED field docstrings for the
    # endpoint-level safeguards that remain independent of this flag:
    # STATE_API_TOKEN / FOLLOW_API_TOKEN command-token guards respectively).
    "UNIVERSE_SYNC_ENABLED",
    "AGENTIC_DISCOVERY_ENABLED",
    "NEWS_HISTORY_CAPTURE_ENABLED",
    "DB_POOL_SIZE",
    "DB_MAX_OVERFLOW",
    # Multi-source sentiment & attention pipeline (webapp /settings/sentiment,
    # api/pilots_api.py's _SENTIMENT_GROUPS). Every key here is a REAL
    # settings.py Field verified against Settings.model_fields — see that
    # module's _SENTIMENT_GROUPS comment for why this matters (extra="ignore"
    # means a fabricated key would silently do nothing on write).
    # SENTIMENT_LLM_VERIFICATION_ENABLED/_PROVIDER/_MAX_CALLS_PER_CYCLE are
    # already listed above (pre-dating this block) and also served by this
    # editor — not repeated here.
    "SENTIMENT_INGESTION_ENABLED",
    "SENTIMENT_SOURCES",
    "SENTIMENT_COMMENT_SOURCES",
    "SENTIMENT_MAX_DOCUMENTS_PER_CYCLE",
    "SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE",
    # Share of that budget after which EDGAR starts no new SEC downloads
    # (float, 0 < x <= 1; edgar_sentiment_budget_starvation_2026_12.md).
    "SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE",
    "SENTIMENT_INGESTION_LOOKBACK_DAYS",
    "SENTIMENT_CIRCUIT_BREAKER_THRESHOLD",
    "SENTIMENT_PIT_MIN_MONTHS",
    "SENTIMENT_AUDIT_ENABLED",
    "SENTIMENT_DESENTENCIZE_ENABLED",
    "SENTIMENT_INDEX_ENABLED",
    "SENTIMENT_SOCIAL_BLEND_WEIGHT",
    # Heuristic credibility-composite band that qualifies a document for LLM
    # verification (SENTIMENT_LLM_VERIFICATION_ENABLED's own gate). Plain
    # float thresholds, no credential material -- siblings of the already-
    # allowlisted SENTIMENT_LLM_VERIFICATION_ENABLED/_PROVIDER/_MAX_CALLS_PER_CYCLE.
    "SENTIMENT_LLM_VERIFICATION_BORDERLINE_LOW",
    "SENTIMENT_LLM_VERIFICATION_BORDERLINE_HIGH",
    "STOCKTWITS_ENABLED",
    "EDGAR_MAX_CONCURRENCY",
    "EDGAR_COOLDOWN_THRESHOLD",
    "EDGAR_COOLDOWN_SECONDS",
    "GDELT_MIN_REQUEST_INTERVAL_SECONDS",
    "GDELT_REQUEST_TIMEOUT_SECONDS",
    "GDELT_COOLDOWN_CLEAR_SUCCESSES",
    "GDELT_COOLDOWN_BACKOFF_FACTOR",
    "GDELT_COOLDOWN_MAX_SECONDS",
    "YAHOO_RSS_COOLDOWN_BACKOFF_FACTOR",
    "YAHOO_RSS_COOLDOWN_MAX_SECONDS",
    "SENTIMENT_INGESTION_HWM_OVERLAP_HOURS",
    "GDELT_MAX_RETRIES",
    "GDELT_RETRY_BACKOFF_SECONDS",
    "GDELT_COOLDOWN_THRESHOLD",
    "GDELT_COOLDOWN_SECONDS",
    "NEWS_LOOKBACK_DAYS",
    "FINBERT_ENABLED",
    "FINBERT_BATCH_SIZE",
    "FINBERT_SCORE_CACHE_ENABLED",
    "NEWS_EARNINGS_SUPPRESS_HOURS",
    "NEWS_EARNINGS_DAMPEN_DAYS",
    "GOOGLE_NEWS_LOOKBACK_WINDOW",
    "EDGAR_FULLTEXT_ENABLED",
    "EDGAR_FULLTEXT_FORMS",
    "EDGAR_FULLTEXT_CHUNK_TOKENS",
    "SECTOR_HEAT_ENABLED",
    "SECTOR_HEAT_SMOOTHING_SIGMA",
    "SECTOR_HEAT_CACHE_TTL_SECONDS",
    "SECTOR_HEAT_MAX_SECONDS_PER_CYCLE",
    "SECTOR_HEAT_LOOKBACK_DAYS",
    "WIKIPEDIA_ATTENTION_ENABLED",
    "WIKIPEDIA_ATTENTION_LOOKBACK_DAYS",
    "PYTRENDS_ENABLED",
    "ATTENTION_INGESTION_MAX_SECONDS_PER_CYCLE",
    "ATTENTION_CIRCUIT_BREAKER_THRESHOLD",
    # Google Trends live SVI fetch + persistence (data/google_trends_client.py,
    # data/trends_store.py, desktop/daemon_runtime.py::maybe_refresh_google_trends,
    # pipeline/production_steps.py's Google_Trends_ASVI diagnostic column).
    # All 9 keys are non-secret -- pytrends is unauthenticated, no credential
    # material anywhere in this family. Master switch defaults False; every
    # tunable below is only ever consulted once GOOGLE_TRENDS_ENABLED is True.
    "GOOGLE_TRENDS_ENABLED",
    "GOOGLE_TRENDS_WINDOW_DAYS",
    "GOOGLE_TRENDS_OVERLAP_DAYS",
    "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS",
    "GOOGLE_TRENDS_MIN_REQUEST_INTERVAL_SECONDS",
    "GOOGLE_TRENDS_MAX_RETRIES",
    "GOOGLE_TRENDS_COOLDOWN_THRESHOLD",
    "GOOGLE_TRENDS_COOLDOWN_SECONDS",
    "GOOGLE_TRENDS_MAX_SECONDS_PER_CYCLE",
    "GOOGLE_TRENDS_RAW_RETENTION_BATCHES",
    "GOOGLE_TRENDS_MAX_TERMS_PER_PASS",
    "GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED",
    "GOOGLE_TRENDS_FULL_REFRESH_DAYS",
    "GOOGLE_TRENDS_INCREMENTAL_MIN_OVERLAP_DAYS",
    # Related Sector Selection tunables (webapp /settings/sector-selection,
    # api/pilots_api.py's _SECTOR_SELECTION_GROUPS) — data/sector_selection_heat.py's
    # semantic-similarity feature backing the SectorSelection.tsx screen.
    "SECTOR_SELECTION_ENABLED",
    "SECTOR_SELECTION_TOP_N",
    "SECTOR_SELECTION_W1",
    "SECTOR_SELECTION_W2",
    "SECTOR_SELECTION_HEAT_LOOKBACK_DAYS",
    "SECTOR_SELECTION_HEAT_A",
    "SECTOR_SELECTION_HEAT_B",
    "SECTOR_SELECTION_HEAT_C",
    "SECTOR_SIMILARITY_EMBEDDER",
    "SECTOR_SIMILARITY_MODEL",
    "SECTOR_SIMILARITY_POOLING",
    # Additional Observability & Dual Momentum controls
    "NTFY_DASHBOARD_URL",
    "RATIONALE_VERBOSITY",
    "ALERT_DEDUP_WINDOW_SECONDS",
    "USE_DUAL_MOMENTUM_OVERLAY",
    "DUAL_MOMENTUM_SAFE_ASSET",
    "DUAL_MOMENTUM_RISKY_ASSETS",
    "FLATTEN_ON_KILL",
    # --- 2026-08 allowlist audit residual (post PR #560 merge) ----------------
    # PR #560 independently classified most of the settings-parity audit's
    # original 138-field gap; everything below is what was STILL unclassified
    # after that merge (enforced by
    # tests/test_gui_env_io.py::test_every_settings_field_is_classified).
    "AGENTIC_MAX_CANDIDATES",
    "DISCOVERY_AUTO_WATCH_ENABLED",  # bool: the daemon adds/trims watchlist.txt from the discovery scan
    "DISCOVERY_AUTO_WATCH_MAX_ACTIVE",
    "DISCOVERY_AUTO_WATCH_SELL_DAYS",
    "ALERT_CHANNELS",
    "ALERT_SMTP_PORT",
    "ALERT_EMAIL_SMTP_PORT",
    "FRED_KEY_ROTATED_DATE",
    "PAPER_TRADING_START_DATE",
    "CORRELATION_CLUSTER_LOOKBACK_DAYS",
    "CORRELATION_CLUSTER_THRESHOLD",
    "DATA_FRESHNESS_TTL_SECONDS",
    "FORECAST_SKILL_MIN_OBS",
    "FUNDAMENTALS_CACHE_TTL_SECONDS",
    "FUNDAMENTALS_NEG_CACHE_TTL_SECONDS",
    "FUNDAMENTALS_STATIC_TTL_SECONDS",
    "FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS",
    "FMP_DIVIDENDS_STATIC_TTL_SECONDS",
    "HMM_N_STATES",
    "HMM_RETRAIN_FREQ_DAYS",
    "HMM_COVARIANCE_TYPE",
    "HMM_N_ITER",
    "HMM_TOL",
    "HMM_RISK_ON_DOWNGRADE_THRESHOLD",
    "HMM_RISK_OFF_AGREEMENT_THRESHOLD",
    "HMM_CREDIT_SPREAD_FEATURE_ENABLED",
    "HMM_CREDIT_SPREAD_SERIES",
    # HMM fit ensemble (regime/hmm_regime.py::combine_calibrated): list[int] each.
    "HMM_ENSEMBLE_SEEDS",
    "HMM_ENSEMBLE_WINDOW_DAYS",
    "HMM_INFLATION_FEATURE_ENABLED",
    "HMM_VOL_TERM_SPREAD_FEATURE_ENABLED",
    "HMM_STANDARDIZE_FEATURES_ENABLED",
    "HMM_N_INITS",
    "HMM_REGIME_CALIBRATION_ENABLED",  # bool — calibrated HMM risk-on measure for all four consumers; DANGEROUS_KEYS member (settings_keysets.py)
    "HMM_CALIBRATION_TEMPERATURE",
    "HMM_CALIBRATION_TRANSITION_FLOOR",
    "HMM_CALIBRATION_SMOOTHING_SESSIONS",
    "HMM_SIDEWAYS_RISK_WEIGHT",
    "KILLSWITCH_VIX_THRESHOLD_AGREED",
    "KILLSWITCH_SAHM_THRESHOLD_AGREED",
    "LLM_COMMENTARY_TIMEOUT_SECONDS",
    "META_LABELING_ENABLED",
    "MULTIFACTOR_MICROCAP_THRESHOLD",
    "OPAL_RESEARCH_TIMEOUT_SECONDS",
    "ORCHESTRATOR_API_PORT",
    "PILOTS_TOP_N",
    "PROMPT_CACHE_KEEP_VERSIONS",
    "PROMPT_MAX_CHARS",
    "PROMPT_REGISTRY_REFRESH_SECONDS",
    "QUEUE_SOURCE_MAX_AGE_SECONDS",
    # Per-regime signal weight overrides merged onto SIGNAL_WEIGHTS (JSON dict;
    # see _JSON_KEYS).
    "REGIME_SIGNAL_WEIGHTS",
    # Dynamic signal weights (signals/dynamic_weights.py). The mode is a
    # DANGEROUS_KEYS member (typed confirmation; settings_keysets.py).
    "DYNAMIC_SIGNAL_WEIGHTS_MODE",
    "DYNAMIC_SIGNAL_WEIGHTS_MIN_MULTIPLIER",
    "DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS",
    "DYNAMIC_SIGNAL_WEIGHTS_IC_WINDOW_DAYS",
    "DYNAMIC_WEIGHTS_PAPER_PRIOR_N",
    "VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED",
    "VALIDATION_HARNESS_OOS_GATE_ENABLED",
    # RLHF Calibration Review Queue operator tunables (rlhf_calibration_store.py).
    # RLHF_CALIBRATION_ENABLED is GUI-writable here (created directly in
    # ALLOWED_KEYS, not reclassified into it -- see AGENTS.md's 2026-08-03
    # convention: a new admin/write capability with no capital/execution
    # risk ships active by default AND doesn't need the old "hand-set only"
    # treatment). Mirrors AGENTIC_DISCOVERY_ENABLED/BROKERAGE_CONNECT_ENABLED/
    # UNIVERSE_SYNC_ENABLED above: the endpoint stays independently gated by
    # FOLLOW_API_TOKEN regardless of this flag's GUI-writability.
    "RLHF_CALIBRATION_ENABLED",
    "RLHF_CALIBRATION_CONFIDENCE_THRESHOLD",
    "RLHF_CALIBRATION_AUTO_APPROVE_ENABLED",
    "RLHF_CALIBRATION_AUTO_EXPORT_SFT_ENABLED",
    "BROKER_BACKEND",
    "LIVE_TRADE_EXECUTION_ENABLED",
    "LIVE_TRADE_APPROVAL_ENABLED",
    "PAPER_BROKER_WRITES_ENABLED",
    "FMP_PAPER_STARTING_CASH",
    # Paper-lab ledger (execution/paper_lab_ledger.py, 2026-11-25) — paper only.
    # PAPER_LAB_DATABASE_URL is NOT here: a DSN, in SECRET_KEYS below.
    "PAPER_LAB_LEDGER_ENABLED",
    "PAPER_LAB_STARTING_CASH",
    "PAPER_LAB_ARM_CASH",
    "PAPER_LAB_START_DATE",
    "LAB_COVERAGE_COOLING_DAYS",  # int — lab scheduler's coverage-to-read wait (#1531; was unclassified)
    "LAB_SLEEVES_ENABLED",  # bool — LabSleeveStep places lab-ledger paper orders (C1 PR 3, 2026-11-27)
    "OPTIONS_SHADOW_ENABLED",  # bool — study O1 options recorder and no-cash shadow book
    "PAPER_LAB_MAX_ORDER_RATE_PER_MIN",  # int — the lab ledger's own order-rate limit (2026-11-27)
    "PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN",  # int — the paper sleeves' own order-rate limit (2026-12-22)
    # Paper-sleeves ledger (execution/paper_sleeves_ledger.py, 2026-12-01) — paper only.
    # PAPER_SLEEVES_DATABASE_URL is NOT here (a DSN, in SECRET_KEYS below), and
    # neither is PAPER_SLEEVES_LEDGER_SWITCH_DATE (EXCLUDED_FROM_GUI + BOOTSTRAP_KEYS).
    "PAPER_SLEEVES_LEDGER_ENABLED",
    "PAPER_SLEEVES_STARTING_CASH",
    # Agent paper test (execution/paper_agent_ledger.py) — paper only.
    # PAPER_AGENT_DATABASE_URL is NOT here: a DSN, in SECRET_KEYS below.
    "AGENT_PAPER_ENABLED",
    "PAPER_AGENT_ARM_CASH",
    "PAPER_AGENT_MAX_ORDER_RATE_PER_MIN",
    # Fields flagged by scripts/auditor/stockpy_codebase_auditor.py's
    # undeclared_env_var check (2026-08) — non-secret tunables.
    "WATCHLIST",                # comma-separated ticker list; see main._load_watchlist()
    "GRAVITY_REQUIRE_NATIVE",   # bool — mirrors GRAVITY_AI_RUNNER_ENABLED's precedent above
    "QDRANT_COLLECTION",        # str — collection name, not itself sensitive (see QDRANT_URL in SECRET_KEYS)
    # --- Fail-closed command/write flags -- reclassified 2026-08-08 --------
    # Per explicit operator decision (PR #630 audit): "not secret information"
    # is the sole bar for GUI-writability going forward. These 11 flags
    # previously lived in
    # EXCLUDED_FROM_GUI specifically because each is a dedicated,
    # own-risk-class fail-closed master switch (see each's own
    # `require_*_enabled` docstring in api/pilots_api.py / api/data_api.py /
    # api/_jobs.py for what it individually guards) -- none holds credential
    # material, so none belongs in SECRET_KEYS either. The write/execution
    # endpoint each one gates remains independently protected by its own
    # command token (and, where applicable, a loopback/confirmation check)
    # regardless of the flag's own GUI-writability -- a GUI bug can flip the
    # boolean, but cannot bypass the endpoint's separate auth. This mirrors
    # the precedent already established above for BROKERAGE_CONNECT_ENABLED /
    # UNIVERSE_SYNC_ENABLED / AGENTIC_DISCOVERY_ENABLED (PR #560) and
    # RLHF_CALIBRATION_ENABLED. Flag DEFAULT VALUES are unchanged (still
    # `False`) -- this is a GUI-visibility change only, not a behavior
    # change, per this codebase's "new settings default to today's exact
    # behavior" convention.
    "AI_GENERATION_API_ENABLED",
    "AUTOMATION_WRITES_ENABLED",
    "BROKERAGE_REFRESH_ENABLED",
    "COMMAND_EXECUTION_ENABLED",
    "DEAD_LETTER_RETRY_ENABLED",
    "GENERAL_SETTINGS_WRITES_ENABLED",
    "LLM_WRITES_ENABLED",
    "MACRO_GATE_WRITES_ENABLED",
    "MCP_OAUTH_ENABLED",
    # Switches the OAuth /login form from the single-passphrase check to
    # per-user credentials in oauth_users (mcp_oauth_store.py). Non-secret
    # (no credential material of its own -- password hashes live in the DB
    # via DATABASE_URL, already SECRET_KEYS); same DANGEROUS_KEYS treatment
    # as MCP_OAUTH_ENABLED itself, since flipping it changes the entire
    # auth trust boundary.
    "MCP_OAUTH_MULTI_USER_ENABLED",
    "PROMPT_REGISTRY_WRITES_ENABLED",
    "RAG_QUERY_API_ENABLED",
    "STRATEGY_WRITES_ENABLED",
    # --- Paper broker (data/paper_account_store.py) -- non-secret tunables. ---
    # The options-desk keys that used to sit here were retired with the desk
    # (2026-09, step 4f); OPTIONS_RISK_FREE_RATE and PAPER_OPTION_MARK_CACHE_SECONDS
    # stay because paper option marking still reads them.
    "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED",
    "PAPER_TRADES_BRIDGE_EXCLUDED_STRATEGIES",
    "PAPER_PIPELINE_PROBE_WEIGHT",
    "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY",  # bool — paper probe keeps acting as a zero-Kelly floor after cold start (2026-11-23)
    "PAPER_PIPELINE_FLAT_PROBE_SIZING",  # bool — paper-only: size every main_pipeline paper BUY at the probe (rule study S6's adoption key, 2026-11-28)
    "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY",  # int — daily main_pipeline paper entry cap, 0 = off (2026-11-20)
    "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",  # int — per-sector main_pipeline paper position cap, 0 = off
    "PAPER_PIPELINE_ATR_STOP_MULTIPLE",  # float — protective ATR stop multiple for main_pipeline paper positions, 0 = off
    "PAPER_PIPELINE_TRAILING_STOP_ENABLED",  # bool — paper-only: trailing stop at high-water mark - ATR multiple x ATR (rule study S5 arm B's adoption key, 2026-11-29)
    "PAPER_PIPELINE_TIME_STOP_SESSIONS",  # int — paper-only: time stop after N NYSE sessions, 0 = off (rule study S5 arm C's adoption key, 2026-11-29)
    "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS",  # int — re-entry cooldown after an ATR stop, read only while the stop is on
    "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS",  # int — withhold main_pipeline paper BUYs 0..N ET days before earnings, 0 = off (2026-11-20)
    "PAPER_PIPELINE_MAX_RUNUP_20D",  # float — withhold main_pipeline paper BUYs whose ROC_20 is above this, 0 = off
    "PAPER_PIPELINE_SKIP_REGIME_GATES",  # bool — main_pipeline paper orders skip the HMM/macro regime vetoes (2026-11-23)
    "ENTRY_DECISION_LOG_ENABLED",  # bool — record every main_pipeline paper BUY candidate (taken/skipped) to entry_decisions (2026-11-23)
    "ADVICE_LOG_ENABLED",  # bool — save every BUY/SELL/HOLD call to advice_calls for the advice scorecard (2026-12-29)
    "RISK_GATE_VALIDATION_OWNER_ENABLED",  # bool — withhold main_pipeline paper BUYs unless the live config's validation passes (2026-11-21); DANGEROUS_KEYS member
    "PAPER_CORPORATE_ACTIONS_ENABLED",  # bool — paper splits/dividends ledger, once per ET session (2026-11-25)
    "PAPER_CA_SPLIT_CALENDAR_ENABLED",  # bool — paper-lab split calendar gate: skip redundant per-symbol /splits calls (2026-12-03)
    "PAPER_CA_DIVIDEND_CALENDAR_ENABLED",  # bool — paper-lab dividend calendar gate: skip redundant per-symbol /dividends calls (2026-12-04)
    "PAPER_FILL_MAX_QUOTE_AGE_SECONDS",
    "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED",  # bool — opt-in yfinance fallback for a stale FMP paper-fill quote (2026-11-16)
    "PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED",  # bool — price a stale-quote paper order at the cycle quote book's fresh bid/ask (2026-11-25)
    "PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED",  # bool — regular-hours paper fills at Yahoo's last trade while FMP is unavailable (2026-12-01)
    "PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE",  # int — cap on that fallback's Yahoo fetches per cycle (2026-12-01)
    "PAPER_EXT_MAX_SPREAD_BPS",  # float — extended-hours paper fills skip quotes wider than this (bps over the mid)
    "PAPER_EXT_LIMIT_BUFFER_BPS",  # float — extended-hours paper LIMIT price buffer beyond the ask/bid (bps)
    "PAPER_EXT_EXIT_LIMIT_BUFFER_BPS",  # float — wider extended-hours paper buffer below the bid for exits (bps)
    "PAPER_EXT_EXIT_MAX_SPREAD_BPS",  # float — widest spread (bps) an extended-hours paper EXIT may fill against
    "PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS",  # float — max age of the aftermarket bid that decides an extended-hours ATR stop triggered
    "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED",  # bool — a triggered extended-hours paper stop may fill on the session's standing (older) quote
    "PAPER_FILL_MAX_ADV_PARTICIPATION",  # float — paper fill cap: one symbol's daily fills as a share of its average daily volume (#1461)
    "PAPER_EXT_MAX_ADV_PARTICIPATION",  # float — the same cap in the extended sessions (#1461)
    "PAPER_FILL_MARKET_IMPACT_ENABLED",  # bool — paper fills pay square-root market impact (#1461)
    "PAPER_EXT_STOP_CHECK_MAX_SPREAD_BPS",  # float — widest spread whose bid may decide an extended-hours ATR stop triggered
    "PAPER_EXT_MAX_QUOTE_AGE_SECONDS",  # float — max age of an extended-hours paper-fill quote; cannot be disabled
    "PAPER_EXT_CYCLE_QUOTE_BUDGET_SECONDS",  # float — one wall-clock budget (s) for all of a cycle's extended-hours quote prefetches
    "PAPER_OPTION_MARK_CACHE_SECONDS",
    "OPTIONS_RISK_FREE_RATE",
    # --- Weekly Digest (pilots/weekly_digest.py, desktop/daemon_runtime.py::
    # maybe_dispatch_weekly_digest) --- Both non-secret tunables; no
    # credential material. WEEKLY_DIGEST_ENABLED only takes effect while the
    # persistent orchestrator daemon is
    # running -- see that field's own settings.py description.
    "WEEKLY_DIGEST_ENABLED",
    "WEEKLY_DIGEST_INTERVAL_HOURS",
)

# Keys whose VALUES must never be returned in cleartext nor written by the GUI.
# These are credentials / webhooks; they remain editable only by hand-editing
# .env outside the app (CONSTRAINT #3).
SECRET_KEYS: tuple[str, ...] = (
    "FRED_API_KEY",
    # Retired Alpaca broker credentials. The Settings fields were removed when
    # Alpaca was (2026-09-30), but they stay here so a key still set in an
    # operator's .env keeps being masked by read_settings() (same treatment as
    # OPTIONS_ALERT_WEBHOOK_URL below) instead of being shown in cleartext.
    "ALPACA_API_KEY",
    "ALPACA_SECRET_KEY",
    # Retired legacy Robinhood client credentials (data/robinhood_client.py was
    # removed 2026-11, and its Settings fields with it). Kept for the same
    # reason as the Alpaca keys: a value left in an old .env stays masked.
    "ROBINHOOD_USERNAME",
    "ROBINHOOD_PASSWORD",
    "RH_USERNAME",
    "RH_PASSWORD",
    # Postgres DSN — may embed user:pass@host; never logged, never
    # returned in cleartext by the GUI (CONSTRAINT #3).
    "DATABASE_URL",
    # Optional dedicated read-only Postgres DSN (a restricted ROLE with no write
    # grants) for db_config.create_readonly_db_engine(). Same treatment as
    # DATABASE_URL — may embed credentials, never logged, never GUI-writable.
    "MCP_DATABASE_URL_RO",
    # The paper-lab ledger's own database (execution/paper_lab_ledger.py). Same
    # treatment as DATABASE_URL — may embed credentials, never GUI-writable.
    "PAPER_LAB_DATABASE_URL",
    # The paper-sleeves ledger's own database (execution/paper_sleeves_ledger.py).
    # Same treatment as DATABASE_URL.
    "PAPER_SLEEVES_DATABASE_URL",
    # The agent paper test's own database (execution/paper_agent_ledger.py).
    "PAPER_AGENT_DATABASE_URL",
    "ALERT_WEBHOOK_URL",
    # Bearer token for the read-only State API (api/state_api.py). Treated like a
    # webhook/token secret — masked, never GUI-writable (CONSTRAINT #3).
    "STATE_API_TOKEN",
    # Bearer token guarding POST /run on the orchestrator Control API
    # (api/control_api.py). Same secret treatment as STATE_API_TOKEN.
    "ORCHESTRATOR_DAEMON_TOKEN",
    # Bearer token guarding the follow WRITE-path on the Pilots API (PUT
    # /follows, POST /pilots/{id}/follow) and reused as the fail-closed
    # command-token gate for every *_WRITES_ENABLED/*_ENABLED master switch
    # above (BROKERAGE_CONNECT_ENABLED, AGENTIC_DISCOVERY_ENABLED, etc.). Its
    # own settings.py Field docstring already states "SECRET -- never
    # GUI-writable... Like ORCHESTRATOR_DAEMON_TOKEN" -- this was a pre-existing
    # gap (present in neither list, so read_settings() would have echoed it in
    # cleartext if ever set in .env) rather than a deliberate omission.
    "FOLLOW_API_TOKEN",
    # Bearer token gating the entire streamable-http MCP transport
    # (investyo_mcp_server.py --transport streamable-http). Same secret
    # treatment as STATE_API_TOKEN/ORCHESTRATOR_DAEMON_TOKEN/FOLLOW_API_TOKEN.
    "MCP_HTTP_BEARER_TOKEN",
    # Passphrase gating the OAuth /login form (investyo_mcp_server.py
    # --auth-mode oauth). Same secret treatment as MCP_HTTP_BEARER_TOKEN.
    "MCP_OAUTH_PASSWORD",
    "DISCORD_WEBHOOK_URL",
    "SLACK_WEBHOOK_URL",
    # Webhook URL for the archived options alerts (legacy/pilots/options_alerts.py).
    # The Settings field was retired in 2026-09 (step 4f), but it stays here so
    # a value still set in an operator's .env keeps being masked by read_settings().
    "OPTIONS_ALERT_WEBHOOK_URL",
    # ntfy.sh push topic (alerting.notify(), also used by the Tier 8 Robinhood
    # execution-queue notifier in execution/queue_builder.py). Functions like a
    # bearer token: anyone who knows the topic name can publish to or read it —
    # alerting.py's own docstring says to "keep the topic unguessable" — so it
    # is classified alongside the webhook URLs, never GUI-writable.
    "NTFY_TOPIC",
    "ALERT_EMAIL_FROM",
    "ALERT_EMAIL_TO",
    "ALERT_SMTP_HOST",
    "ALERT_SMTP_USER",
    "ALERT_SMTP_PASSWORD",
    # alerting_mcp/notifier.py's own SMTP credential — distinct from
    # ALERT_SMTP_PASSWORD above (observability/alerts.py's channel).
    "ALERT_EMAIL_SMTP_PASSWORD",
    # Prompt Registry credentials — 4 separate roles (read / publish / sign / url).
    # Never GUI-writable; edit .env by hand only (CONSTRAINT #3).
    "PROMPT_REGISTRY_URL",           # protected HTTPS manifest endpoint
    # Qdrant vector DB connection (agents/rag_orchestrator.py). Treated as
    # secret like DATABASE_URL above: a hosted-cluster URL commonly embeds an
    # API key, and "this may be a DSN" is the conservative call even though
    # the default local ("http://localhost:6333") is not itself sensitive.
    "QDRANT_URL",
    "PROMPT_REGISTRY_TOKEN",         # bearer read-token
    "PROMPT_REGISTRY_PUBLISH_TOKEN", # higher-privilege publish credential
    "PROMPT_REGISTRY_SIGNING_KEY",   # HMAC-SHA256 verification key
    "PROMPT_REGISTRY_CREDENTIALS",   # Firestore service-account JSON blob
    # Tier 9 — Claude + Gemini commentary credentials.  CONSTRAINT #3 — these
    # are NEVER GUI-writable; hand-edit .env to set / rotate them.
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    # OpenAI credential for Opal, the research agent (Tier 9 Scope 4,
    # llm/research.py).  CONSTRAINT #3 — never GUI-writable; hand-edit .env.
    "OPENAI_API_KEY",
    # Optional API key for local or self-hosted OpenAI-compatible server (OpenRouter, vLLM).
    "LOCAL_LLM_API_KEY",
    # SEC EDGAR requires this to identify the requester per its fair-access
    # policy — not a credential in the auth sense, but a per-operator value
    # that shouldn't be GUI-editable any more than the other source configs
    # above; classified here rather than ALLOWED_KEYS for the same reason.
    "EDGAR_USER_AGENT",
    # Financial Modeling Prep credential (data/fmp_client.py). CONSTRAINT #3 —
    # masked in the GUI, never GUI-writable; hand-edit .env to set/rotate it.
    # Its 24 non-secret operational tunables live in ALLOWED_KEYS above.
    "FMP_API_KEY",
    # Jules coding-agent API credential (data/jules_client.py). CONSTRAINT #3 —
    # masked in the GUI, never GUI-writable; hand-edit .env to set/rotate it.
    "JULES_API_KEY",
    # --- 2026-08 allowlist audit residual (post PR #560 merge) ----------------
    # alerting_mcp/notifier.py family (distinct from observability/alerts.py's
    # ALERT_SMTP_HOST/ALERT_WEBHOOK_URL/NTFY_TOPIC, all already secret above) —
    # mirrors those exact siblings: a webhook/topic/hostname in this alerting
    # channel is treated as sensitive alongside the credential fields it's
    # grouped with in settings.py, even though a hostname/topic alone isn't a
    # credential in the strict sense (same judgment call already made for
    # ALERT_SMTP_HOST and NTFY_TOPIC). ALERT_EMAIL_SMTP_PORT/ALERT_SMTP_PORT stay
    # non-secret in ALLOWED_KEYS above — only the host/webhook/topic move here.
    "ALERT_EMAIL_SMTP_HOST",
    "ALERT_NTFY_TOPIC",
    "ALERT_SLACK_WEBHOOK_URL",  # description literally says "Secret"
    "OPTIONS_ALERT_WEBHOOK_URL",
)

# ---------------------------------------------------------------------------
# Deliberately excluded from BOTH allowlists
# ---------------------------------------------------------------------------
# Fields on settings.Settings that are neither GUI-writable non-secret tunables
# nor secrets to mask -- today that means one class: filesystem paths, where
# editing from the GUI has no clear safety benefit and risks pointing the app
# at a bogus location.
#
# HISTORY (2026-08-08): a second class used to live here too -- 12 fail-closed
# master switches gating a real side effect (arbitrary command execution, a
# paid LLM call exposed over a fail-open HTTP API, a .env-writing endpoint),
# kept hand-set-only on the theory that "a GUI bug must never flip this on."
# Per explicit operator decision (PR #630 audit) that theory was replaced with
# a narrower one: GUI-writability is now gated on secrecy alone, not on the
# flag's capability class -- see the dated "Fail-closed command/write flags"
# block near the end of ALLOWED_KEYS above for the full list and reasoning.
# Each write/execution endpoint those flags guard remains independently
# protected by its own command token regardless, so this was a GUI-visibility
# change, not a new capability. This mirrors the PR #560 precedent already
# noted throughout this file for BROKERAGE_CONNECT_ENABLED /
# UNIVERSE_SYNC_ENABLED / AGENTIC_DISCOVERY_ENABLED / RLHF_CALIBRATION_ENABLED.
#
# This set exists purely so tests/test_gui_env_io.py can assert every
# settings.py field is accounted for -- it grants no capability and is not
# consulted by read_settings/write_setting/write_many (unclassified access
# stays rejected via ALLOWED_KEYS/SECRET_KEYS exactly as before).
EXCLUDED_FROM_GUI: frozenset[str] = frozenset(
    {
        # --- Filesystem paths -------------------------------------------------
        "OUTPUT_DIR",
        "LOCAL_DATA_ROOT",
        "PROMPT_CACHE_DIR",
        "WATCH_RULES_FILE",
        "ALERT_FILE_PATH",
        "GRAVITY_AI_RUNNER_OUTPUT_PATH",
        "LLM_COMMENTARY_CACHE_PATH",
        "SYNC_WATCHLIST_FILES",  # colon-separated local filesystem paths
        "GCLOUD_BIN",  # path/name of the gcloud binary override
        # --- Model-evidence policy (2026-11-23) ------------------------------
        # Which closed trades count as model evidence for production Kelly
        # (paper AND the live Robinhood queue), the scoring Edge Ratio and the
        # ML paper_* features (execution/model_trade_policy.py). Set by hand
        # in .env only: a GUI typo (an unparseable date, "Manual Trade" in the
        # allowlist) would silently change real-money sizing, and the Feature
        # Flags screen has no list/string kind to confirm them safely.
        "MODEL_TRADE_STRATEGIES",
        "KELLY_SAMPLE_START_DATE",
        # --- Paper-sleeves ledger switch (2026-12-01) -------------------------
        # Which paper ledger a sleeve ENTRY may trade on, per ET session
        # (execution/paper_sleeves_ledger.py). Also BOOTSTRAP_KEYS: read at
        # process start, set by hand in .env before a daemon restart; a GUI
        # write mid-session would split one session's routing across ledgers.
        "PAPER_SLEEVES_LEDGER_SWITCH_DATE",
    }
)

# Keys whose values are JSON-encoded structures (lists/dicts) in .env.
_JSON_KEYS: frozenset[str] = frozenset(
    {
        "DEFAULT_TICKERS",
        "SIGNAL_WEIGHTS",
        "DISABLED_SIGNAL_MODULES",
        "PAPER_TRADES_BRIDGE_EXCLUDED_STRATEGIES",  # list[str] of strategy_ids
        "CORS_ALLOWED_ORIGINS",  # list[str] of allowed browser origins
        "PROMPT_REGISTRY_PINS",  # dict[str, str] {"prompt_id": "version"}
        # Multi-horizon forecast backfill list
        "FORECAST_BACKFILL_HORIZONS",
        "DUAL_MOMENTUM_RISKY_ASSETS",
        # HMM fit ensemble (list[int] each)
        "HMM_ENSEMBLE_SEEDS",
        "HMM_ENSEMBLE_WINDOW_DAYS",
        # Per-regime signal weight overrides (dict[str, dict[str, float]])
        "REGIME_SIGNAL_WEIGHTS",
        # Forecast Backfill live meta-labeler bridge (ml/forecast_backfill_registry_bridge.py)
        "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS",  # list[str]
        "META_LABELING_BACKFILL_LIVE_HORIZON_DAYS",  # dict[str, int]
    }
)

_MASK_SET = "•••• set"
_MASK_UNSET = "(unset)"


class SecretWriteError(RuntimeError):
    """Raised when the GUI attempts to write a key classified as a secret."""


class DisallowedKeyError(RuntimeError):
    """Raised when the GUI attempts to write a key outside :data:`ALLOWED_KEYS`."""


def _raw_env() -> Dict[str, Optional[str]]:
    """Return the raw ``.env`` key→value mapping (empty dict if no file)."""
    if not ENV_PATH.exists():
        return {}
    try:
        return dict(dotenv_values(ENV_PATH))
    except Exception as exc:  # pragma: no cover - dotenv parse failure is rare
        logger.warning("Failed to parse %s: %s", ENV_PATH, exc)
        return {}


def mask_secret(value: Optional[str]) -> str:
    """Return a masked placeholder for a secret value (never the cleartext)."""
    return _MASK_SET if value else _MASK_UNSET


def read_settings() -> Dict[str, str]:
    """Read displayable settings from ``.env``.

    Secret keys are masked; allowlisted (non-secret) keys are returned verbatim.
    Keys present in ``.env`` but in neither list are returned verbatim too, so
    the operator can still see them — but :func:`write_setting` will refuse to
    edit anything outside :data:`ALLOWED_KEYS`.

    Returns
    -------
    dict[str, str]
        Mapping of env key → display string.  Always safe to render in the GUI:
        no secret cleartext is ever included.
    """
    raw = _raw_env()
    display: Dict[str, str] = {}
    for key, value in raw.items():
        if key in SECRET_KEYS:
            display[key] = mask_secret(value)
        else:
            display[key] = "" if value is None else str(value)
    return display


def get_value(key: str, default: str = "") -> str:
    """Return the cleartext value of a NON-secret allowlisted key from ``.env``.

    Raises
    ------
    SecretWriteError
        If ``key`` is a secret — secret cleartext must never leave this module.
    """
    if key in SECRET_KEYS:
        raise SecretWriteError(
            f"Refusing to return cleartext for secret key '{key}'."
        )
    raw = _raw_env()
    value = raw.get(key)
    return default if value is None else str(value)


def read_raw() -> Dict[str, Optional[str]]:
    """Public, single-parse snapshot of the raw ``.env`` file.

    For callers that need to check MANY keys in one pass (e.g. drift-detection
    across N settings — see ``api/pilots_api.py``'s ``_env_drift``/
    ``_tunables_env_drift``), prefer this over N calls to :func:`get_value`:
    ``get_value`` re-parses the whole file on every call, which is fine for a
    single lookup but turns an N-key loop into N full-file re-parses of an
    ``.env`` that can run to hundreds of keys. Call this once, then look up
    each key against the returned dict.

    Unlike :func:`get_value`, this returns values verbatim with no per-key
    default substitution and includes secret keys unmasked — it is a raw file
    read, not a display-safe one. Callers that render secrets to a user must
    apply :func:`mask_secret` themselves; callers that need per-key defaulting
    should do ``raw.get(key, default)`` (or ``"" if raw.get(key) is None else
    str(raw.get(key))`` to match :func:`get_value`'s exact semantics).

    Returns
    -------
    dict[str, str | None]
        The same mapping :func:`dotenv_values` returns — empty dict if
        ``.env`` doesn't exist or fails to parse (never raises).
    """
    return _raw_env()


def is_secret(key: str) -> bool:
    """True if ``key`` is classified as a secret (masked, never GUI-writable)."""
    return key in SECRET_KEYS


def _encode_value(key: str, value: Any) -> str:
    """Serialize a Python value to its ``.env`` string form for ``key``.

    JSON keys (lists/dicts) are ``json.dumps``-encoded so pydantic-settings
    re-parses them; booleans become lowercase ``true``/``false``; everything
    else is ``str()``-coerced.
    """
    if key in _JSON_KEYS:
        return json.dumps(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def write_setting(key: str, value: Any) -> str:
    """Write a single NON-secret tunable to ``.env`` (preserving other lines).

    Parameters
    ----------
    key:
        Must be in :data:`ALLOWED_KEYS`; must NOT be in :data:`SECRET_KEYS`.
    value:
        Python value.  JSON keys accept list/dict; scalars accept str/number/bool.

    Returns
    -------
    str
        The encoded string actually written to ``.env`` (handy for confirmation
        messages / tests).

    Raises
    ------
    SecretWriteError
        If ``key`` is a secret.
    DisallowedKeyError
        If ``key`` is not in the allowlist.
    """
    if key in SECRET_KEYS:
        raise SecretWriteError(
            f"Refusing to write secret key '{key}' from the GUI. "
            "Edit secrets directly in .env (CONSTRAINT #3)."
        )
    if key not in ALLOWED_KEYS:
        raise DisallowedKeyError(
            f"Key '{key}' is not in the GUI-writable allowlist (ALLOWED_KEYS)."
        )

    encoded = _encode_value(key, value)
    # Ensure the file exists so set_key can operate on it.
    ENV_PATH.touch(exist_ok=True)
    # quote_mode="auto" keeps simple scalars unquoted and quotes JSON/space values.
    set_key(str(ENV_PATH), key, encoded, quote_mode="auto")
    logger.info("Wrote .env setting %s (value length=%d).", key, len(encoded))
    return encoded


def write_many(updates: Dict[str, Any]) -> List[str]:
    """Write multiple allowlisted settings; returns the keys successfully written.

    Each entry is validated independently by :func:`write_setting`; a single bad
    key raises before any subsequent writes, so callers should pre-validate with
    :func:`is_secret` / membership in :data:`ALLOWED_KEYS` if partial writes are
    undesirable.  This dead-letter-free behavior is intentional: settings writes
    are cheap to retry and we prefer a loud failure over silent partial state.
    """
    written: List[str] = []
    for key, value in updates.items():
        write_setting(key, value)
        written.append(key)
    return written


def write_many_atomic(updates: Dict[str, Any]) -> List[str]:
    """All-or-nothing multi-key ``.env`` write.

    :func:`write_many` validates each key lazily and applies ``set_key`` one at a
    time, so a failure on key *N* leaves keys ``1..N-1`` written — a half-applied
    config. That is tolerable for independent scalars, but NOT for a logical unit
    like ``SIGNAL_WEIGHTS`` + ``DISABLED_SIGNAL_MODULES``: new weights paired with
    a stale disabled-set silently changes what the platform recommends.

    This variant validates EVERY key first (same :class:`SecretWriteError` /
    :class:`DisallowedKeyError` rules as :func:`write_setting`), then applies each
    ``set_key`` to a temporary COPY of ``.env`` and ``os.replace``\\ s it into place
    — the same write-then-rename idiom as ``execution/kill_switch.py::activate`` and
    ``reporting/options_snapshot.py``. ``python-dotenv``'s ``set_key`` is reused
    verbatim (same quoting / comment preservation), only pointed at the temp path.
    :func:`write_many` is left unchanged.

    Residual limitation (documented, not fixed here): there is no file lock, so a
    concurrent writer (e.g. the Streamlit Settings tab) can still last-writer-wins
    clobber this write. That race pre-exists for every ``.env`` writer in the repo
    and is not introduced by this function.

    Returns
    -------
    list[str]
        The keys written (in input order).

    Raises
    ------
    SecretWriteError
        If any key is a secret. Raised before any write; ``.env`` is untouched.
    DisallowedKeyError
        If any key is outside the allowlist. Raised before any write.
    """
    # Validate EVERY key up front — nothing is written unless all pass.
    for key in updates:
        if key in SECRET_KEYS:
            raise SecretWriteError(
                f"Refusing to write secret key '{key}' from the GUI. "
                "Edit secrets directly in .env (CONSTRAINT #3)."
            )
        if key not in ALLOWED_KEYS:
            raise DisallowedKeyError(
                f"Key '{key}' is not in the GUI-writable allowlist (ALLOWED_KEYS)."
            )

    target = ENV_PATH.resolve()  # follow symlinks — replace the real file
    target.touch(exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    # copy2 preserves mode/timestamps so a 0600 .env stays 0600.
    shutil.copy2(target, tmp)
    try:
        for key, value in updates.items():
            set_key(str(tmp), key, _encode_value(key, value), quote_mode="auto")
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise
    logger.info("Atomically wrote .env settings: %s", ", ".join(updates.keys()))
    return list(updates.keys())


def allowlisted_keys() -> Iterable[str]:
    """Return the GUI-writable keys (stable order) for rendering the form."""
    return ALLOWED_KEYS
