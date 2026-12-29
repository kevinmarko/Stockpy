"""
api/pilots_api.py
==================
STANDALONE FastAPI service (port 8602) serving the Autopilot "Pilots"
marketplace — the read/write API the mobile-first PWA under ``webapp/``
consumes.

Why a THIRD, separate app (not an extension of ``api/state_api.py``)
--------------------------------------------------------------------
``api/state_api.py`` is deliberately pure: a test-enforced AST guard proves it
NEVER imports engine/calculation OR broker/execution modules. That purity is
load-bearing and must never regress. This module, by contrast, needs
command-token-gated writes and the kill switch (``execution.kill_switch``), so
it gets its own file — mirroring exactly how ``api/control_api.py`` split off
from ``state_api.py`` for the same reason. (It also used to host the
Follow-a-Pilot write-path, ``pilots.mirror``; that was archived to ``legacy/``
in 2026-09, step 4c.)

What this module MAY import (and its own AST guard test enforces): the pure
``pilots.*`` package, ``execution.kill_switch``, ``data.historical_store``,
``data.robinhood_portfolio``, ``data.brokerage_credentials``. What it must
NEVER import directly: the heavy calculation engines (``processing_engine``,
``strategy_engine``, ``forecasting_engine``, ``macro_engine``,
``technical_options_engine``, ``main_orchestrator``) — all Pilot reads run off
already-persisted state.

Brokerage-connect credential intake (``/brokerage/*``)
--------------------------------------------------------
A deliberate, narrowly-scoped exception to this codebase's normal
hand-edit-``.env`` posture for secrets — see ``data/brokerage_credentials.py``
for the full rationale. Gated behind THREE independent controls, all of which
must pass: (1) ``settings.BROKERAGE_CONNECT_ENABLED`` (default ``False``,
GUI-writable), (2) the fail-closed ``FOLLOW_API_TOKEN`` command
token, (3) ``require_loopback`` — the request must
originate from ``127.0.0.1``/``::1``. ``POST /brokerage/connect`` and
``POST /brokerage/refresh`` are asynchronous, job-based endpoints (202 +
``job_id``, polled via ``GET /brokerage/login/status/{job_id}``) — Robinhood
device-approval login needs a human to tap "approve" in the Robinhood app,
which can take up to ``RH_LOGIN_DEADLINE_SECONDS``, too long to hold an HTTP
request open. Login itself runs in an isolated, killable subprocess
(``data.robinhood_login_worker``, launched via ``data.robinhood_login`` and
glued to this API by ``api._rh_login``) — never in this process. Credentials
are persisted to ``.env`` by a background watcher thread ONLY once a
"connect" job's login actually succeeds, and are never logged, cached, or
echoed back (CONSTRAINT #3). This remains a single-operator, single-machine
model — not a multi-user credential vault.

Run standalone:
    uvicorn api.pilots_api:app --port 8602

Auth
----
Two independent bearer-token guards (both ``HTTPBearer(auto_error=False)`` +
``hmac.compare_digest`` — constant-time, token never logged, CONSTRAINT #3):

  * ``require_read_token`` — reads ``settings.STATE_API_TOKEN`` live per
    request. FAIL-OPEN when unset (mirrors ``api/state_api.py`` exactly). Guards
    every GET *read* endpoint.
  * ``require_command_token`` — reads ``settings.FOLLOW_API_TOKEN`` live per
    request. FAIL-CLOSED when unset: every command/write endpoint it guards is
    disabled entirely (403), because a persisted write is a materially
    different risk than reading persisted state (mirrors
    ``api/control_api.py``'s ``ORCHESTRATOR_DAEMON_TOKEN`` posture). The
    token's name is historical: it was introduced for the Follow-a-Pilot
    endpoints (archived 2026-09, step 4c) and is now the general command
    token.

Several additional FAIL-CLOSED master-switch guards stack ON TOP of the command
token for the writes with real persistence/rollback cost, each a dedicated
``settings`` flag: ``require_brokerage_connect_enabled``
(``/brokerage/connect`` — its ``BROKERAGE_CONNECT_ENABLED`` flag is
GUI-writable by operator decision; the endpoint remains gated by the command
token and loopback check below regardless), ``require_automation_writes_enabled``
(``PUT /automation/schedule/interval``, ``POST /automation/resume``,
``PUT /automation/execution-mode`` — deliberately kept out of
``gui/env_io.py``'s ALLOWED_KEYS, surfaced in the Feature Flags screen),
``require_strategy_writes_enabled`` (``PUT /strategy/modules`` — signal weights +
disabled-module set to ``.env``; its own flag so signal tuning cannot ride in on
the automation flag), ``require_llm_writes_enabled`` (``PUT /llm/setting`` —
AI-capability toggle + provider-selection writes to ``.env``; its own flag so
AI-capability writes cannot ride in on either of the other two), and
``require_macro_gate_writes_enabled`` (``PUT /observability/macro-gate`` —
flips ``MACRO_REGIME_GATE_ENABLED``, the recession/credit-event BUY-veto
bypass, to ``.env``; its own flag so this genuine risk-management kill switch
cannot ride in on any sibling flag), and ``require_brokerage_refresh_enabled``
(``POST /brokerage/refresh`` — forces a live Robinhood re-login + snapshot
fetch bypassing the daily cache; its own flag, distinct from
``require_brokerage_connect_enabled``, since refresh re-uses already-configured
credentials rather than intaking new ones). ``GET /strategy/matrix``, ``GET
/llm/status``, and ``GET /observability/summary`` are read-only
(``require_read_token``).

CORS mirrors ``state_api.py`` (``settings.CORS_ALLOWED_ORIGINS``) but allows
GET, POST and PUT (state_api is GET-only).

Honesty (CONSTRAINT #4): read endpoints 404 honestly on a cold start (no
snapshot / no account yet) and never fabricate a curve, a metric, or an equity
figure.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
import typing
from typing import Any, Dict, List, Literal, Optional, Union

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from api._redact import install_redacting_exception_handler, redact_line
from numeric_utils import safe_float as _safe_float

from dotenv import load_dotenv as _load_dotenv

from settings import ENV_PATH, Settings, settings
from settings import INTERVAL_MAX_SECONDS as _INTERVAL_MAX_SECONDS
from settings import validate_interval_seconds as _validate_interval_seconds

# Load .env before any subsequent project import that reads credentials
# (e.g. data.robinhood_portfolio, data.brokerage_credentials). Standalone
# `uvicorn api.pilots_api:app` (this module's normal launch — see module
# docstring) has no main()-style entry point to hook this into the way
# main_orchestrator.py does, so it runs here, at true
# module top, anchored to ENV_PATH (settings.py) rather than a bare
# load_dotenv() — bare load_dotenv() uses find_dotenv(), which walks UP from
# this file's directory and, in a git worktree with no .env of its own,
# silently finds a PARENT checkout's .env instead. Without this, RH-backed
# endpoints raised "RH_USERNAME is missing" even with a correct .env,
# because the daemon-hosted path (desktop/orchestrator_daemon.py) was the
# only one that ever called load_dotenv().
_load_dotenv(ENV_PATH, override=False)
from api.auth import (
    require_follow_command_token as require_command_token,
    require_read_token,
)

from api.cors import LAN_TAILSCALE_ORIGIN_REGEX

# Deployability-gate thresholds — a pure, import-free leaf module (see its own
# docstring: "Never hard-code these numbers elsewhere"). Backs GET /thresholds
# so the PWA's education panels render the SAME numbers the validation harness
# actually enforces, mirroring gui/help_content.py's live-import discipline.
from validation.thresholds import (
    DSR_MIN,
    MAX_DRAWDOWN_MAX,
    NET_SHARPE_MIN,
    PBO_MAX,
    STRESS_MAX_DRAWDOWN,
)

# Pilot layer (pure, persisted-state readers).
from pilots import (
    advice_scorecard,
    agentic,
    alerts_feed,
    attribution,
    brinson,
    calibration,
    catalog,
    commands as commands_reader,
    discovery as discovery_reader,
    forecast_skill,
    forecasts as forecasts_reader,
    forward_tests as forward_tests_reader,
    gravity_audit as gravity_audit_reader,
    models,
    news_catalyst,
    observability,
    performance,
    radar_ranking,
    realized,
    retrospective_composer,
    retrospective_insights,
    retrospective_narrative,
    rlhf_review_queue,
    rolling_beta,
    run_status,
    scoring,
    sector_selection,
    simulation,
    dynamic_weights as dynamic_weights_reader,
    strategy_health,
    strategy_matrix as strategy_matrix_reader,
    strategy_report_card,
    symbols,
    trade_history,
    validation_trend as validation_trend_reader,
    weekly_digest,
)
from pilots.portfolio import serialize_portfolio as _serialize_portfolio
from pilots.scan_config_store import ScanConfigStore

# RLHF Calibration Review Queue write path (POST /rlhf/proposals,
# POST /rlhf/proposals/{id}/review, POST /rlhf/export-sft) — a dedicated,
# non-``pilots``-package store (see its own module docstring for why it is
# NOT a TransactionsStore extension). Imported at module top, mirroring
# ScanConfigStore above, so tests can
# ``mock.patch.object(pilots_api, "RlhfCalibrationStore", ...)``. Not on the
# AST guard's heavy-engine deny-list — its own imports are db_config/settings/
# stdlib only.
from rlhf_calibration_store import (
    ProposalAlreadyReviewedError,
    ProposalNotFoundError,
    RlhfCalibrationStore,
)

# Per-field liveness/safety metadata for the five /settings/* editors below
# (what actually happens when this field is written: applies now, needs a
# restart, does nothing, or is pinned by a real shell export). Stdlib +
# runtime_flags + settings_keysets only — see its module docstring.
import pilots.settings_meta as settings_meta
import pilots.feature_flags as feature_flags
import pilots.settings_domains as settings_domains
import settings_keysets

# Execution / persistence — explicitly ALLOWED here (unlike state_api.py),
# forbidden only for the heavy calculation engines (see this module's AST guard
# test). ``data.historical_store`` and ``execution.kill_switch`` are imported at
# module top so tests can ``mock.patch.object(pilots_api, "HistoricalStore", ...)``.
from data.historical_store import HistoricalStore
# Best-effort live-quote enrichment for POST /rlhf/proposals when the caller
# doesn't supply a price — same provider every other market-data read in this
# codebase goes through (see settings.py's "Market-data layer" convention).
from data.market_data import MarketDataError, get_provider
# Durable "which symbol did the operator last look at" log for the Weekly
# Digest's personalization filter (data/symbol_view_store.py) — recorded
# best-effort from get_symbol_detail below.
from data.symbol_view_store import SymbolViewStore
from execution.kill_switch import GlobalKillSwitch

# The Data & Automation surface (GET/POST/PUT /automation/*) reaches the
# orchestrator daemon ONLY over loopback HTTP via shared.daemon_client — never by
# importing the daemon object directly (api.control_api.get_daemon() only
# works in the single co-hosted-process deployment shape, not the documented
# standalone one; see gui/daemon_client.py's module docstring). ``desktop.*``
# is a forbidden import for this module (see this file's AST guard test)
# precisely because it would pull main_orchestrator in transitively. Imported
# at module top, aliased, so tests can ``mock.patch.object(pilots_api, "daemon_client", ...)``.
import shared.daemon_client as daemon_client
# The interval WRITE (PUT /automation/schedule/interval) goes through the same
# allowlist-bounded .env writer the GUI Settings tab uses — NOT a bespoke file
# write — so it inherits the exact same ALLOWED_KEYS/SECRET_KEYS enforcement
# (CONSTRAINT #3) with zero new code. env_io.py (relocated from gui/env_io.py
# to the repo root -- F13, docs/module_efficiency_redundancy_audit.md,
# since this is exactly the kind of production dependency that had no
# business living inside the decommissioned gui/ package) has imports that
# are stdlib + dotenv only (see this file's gui-import-inertness test's
# sibling reasoning).
import shared.env_io as env_io
from reporting.progress import read_progress

# Brokerage-connect credential intake — read-only verification + the dedicated,
# hard-scoped .env writer (see data/brokerage_credentials.py). Imported at
# module top (not lazily) so tests can `mock.patch.object(pilots_api, ...)`.
import data.robinhood_portfolio as robinhood_portfolio
import data.brokerage_credentials as brokerage_credentials

# Device-approval login job primitive (start/poll/cancel a killable, isolated
# login-worker subprocess) — see data/robinhood_login.py and
# data/robinhood_login_worker.py. api._rh_login is the thin Pilots-API-specific
# glue that also arranges for RH_USERNAME/RH_PASSWORD to be persisted on a
# successful "connect" job (see its own module docstring). Neither
# data.robinhood_login nor data.robinhood_login_worker is on this module's
# AST-guard deny-list. Imported at module top so tests can
# `mock.patch.object(pilots_api, "rh_login", ...)`.
import api._rh_login as rh_login
from data.robinhood_login import RobinhoodLoginInProgress

# Forecast-backfill job primitive (start/poll/cancel a killable, isolated
# training-worker subprocess) — see ml/forecast_backfill_job.py and
# ml/forecast_backfill_worker.py. Mirrors the rh_login wiring immediately
# above; unlike api._rh_login, no separate glue module is needed here (there
# is no Pilots-API-specific side effect to own — export_results() already
# writes its own output artifacts directly from inside the engine). Neither
# ml.forecast_backfill_job nor ml.forecast_backfill_worker imports
# AgenticForecastBackfiller itself (only the worker, in its own process,
# does) or anything on this module's AST-guard deny-list, so this stays a
# lightweight module-top import. Imported so tests can
# `mock.patch.object(pilots_api, "forecast_backfill_job", ...)`.
import ml.forecast_backfill_job as forecast_backfill_job

# LLM configuration status (GET /llm/status). `shared.ai_control_center` is
# stdlib-only + Streamlit-free (the headless status logic); `llm.status_store`
# is a leaf module that imports no SDK. Neither is on the AST-guard deny-list.
# NOTE: control_center_overview() calls importlib.util.find_spec on the backing
# modules (e.g. "engine.gravity_ai_runner"), which imports the `engine` package
# — kept import-inert by tests precisely so this stays safe (see the
# test_engine_package_init_stays_import_inert guard). Imported at module top so
# tests can `mock.patch.object(pilots_api, ...)`.
import shared.ai_control_center as ai_control_center
import llm.status_store as llm_status_store

# AI Gravity audit runner READ side (GET /gravity/audit-status). `shared.gravity_ai_panel`
# is Streamlit-free + dependency-light by design (json/logging/dataclasses/pathlib/
# typing at module top; `settings` imported lazily inside each function) — the SAME
# reasoning as `shared.ai_control_center` above, so it's imported directly here rather
# than duplicated under `pilots/`. It never constructs a provider or makes a network
# call; it only reads `output/gravity_ai_audit.json` (written by a separate, opt-in
# CLI/GUI-triggered run — this API exposes no trigger for it, see the endpoint's own
# docstring). Imported at module top so tests can `mock.patch.object(pilots_api, ...)`.
import shared.gravity_ai_panel as gravity_ai_panel

# Robinhood execution-queue READ side (GET /execution-queue). Reuses the
# existing Streamlit-free, dependency-light reader the GUI Launcher tab already
# uses (json/logging/dataclasses/datetime/pathlib/typing at module top; settings
# imported lazily inside one function) — same reasoning as daemon_client/env_io
# above: don't duplicate a tested parser. This module NEVER contacts the
# Robinhood MCP and NEVER places an order — see execution/queue_builder.py's
# module docstring: a live Claude Code agent session is the ONLY actor that
# ever calls the MCP place_equity_order tool. Imported at module top so tests
# can `mock.patch.object(pilots_api, "execution_panel", ...)`.
import shared.robinhood_execution_panel as execution_panel
# Four-agent cycle read side (GET /agentic/approvals); module alias so tests can patch it.
import shared.agentic_approvals as agentic_approvals

# Portfolio-aware RAG query (POST /rag/query). agents/rag_orchestrator.py's
# own optional heavy deps (langgraph, qdrant_client, sentence-transformers)
# are each self-guarded with try/except ImportError at ITS module top, so
# importing it here is safe with none of them installed -- run_rag_query()
# degrades to an honest "(RAG unavailable — langgraph not installed)" string
# rather than raising. Not on the AST-guard deny-list (agents/, langgraph,
# qdrant_client are none of the seven forbidden heavy-engine names).
from agents.rag_orchestrator import run_rag_query

logger = logging.getLogger(__name__)

app = FastAPI(
    title="InvestYo Pilots API",
    description=(
        "Read/command API for the Autopilot 'Pilots' marketplace. Serves Pilot "
        "catalog, holdings, sector allocation, recent signal-change trades, "
        "honest backtest headlines, and the account portfolio. Reads only "
        "already-persisted state; never calls the heavy calculation engines."
    ),
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ALLOWED_ORIGINS,
    allow_origin_regex=LAN_TAILSCALE_ORIGIN_REGEX,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT"],
    allow_headers=["Authorization", "Content-Type"],
)

# Structural backstop for exception-message leakage: redacts every
# HTTPException.detail before it reaches the client, so a future endpoint
# that raises HTTPException(detail=str(exc)) directly is covered even if it
# forgets an explicit redact_line() call. See api/_redact.py.
install_redacting_exception_handler(app)

# The performance ?range= toggles the PWA exposes (echoed for API symmetry — no
# per-range curve is persisted yet, see pilots/performance.py).
_ALLOWED_RANGES = ("1W", "1M", "3M", "6M", "1Y", "2Y")

# Approx calendar days per range, for the equity-curve ``since`` cutoff.
_RANGE_DAYS: Dict[str, int] = {
    "1W": 7,
    "1M": 31,
    "3M": 93,
    "6M": 186,
    "1Y": 366,
    "2Y": 731,
}

_MISSING_SNAPSHOT_DETAIL = "No state snapshot yet — run the pipeline first."
_MISSING_PORTFOLIO_DETAIL = "No account snapshot yet — run the pipeline first."
_UNKNOWN_PILOT_DETAIL = "No such pilot."
_UNKNOWN_SYMBOL_DETAIL = "No such symbol in the latest snapshot."
_DEFAULT_TRADES_LIMIT = 20
_DETAIL_TRADES_LIMIT = 10


# ---------------------------------------------------------------------------
# Auth guards — require_read_token / require_command_token are imported from
# api/auth.py at module top (require_command_token bound to FOLLOW_API_TOKEN
# specifically). require_loopback stays local: it's a defense-in-depth guard
# unique to the brokerage-credential intake path, not shared across services.
# ---------------------------------------------------------------------------

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def require_loopback(request: Request) -> None:
    """Defense-in-depth for brokerage-credential intake ONLY: reject any
    request whose client host is not loopback. ``request.client`` can be
    ``None`` under some ASGI transports — treated as NOT loopback (fail
    closed), never assumed safe. Tests override this dependency or construct
    ``TestClient(app, client=("127.0.0.1", <port>))`` for the loopback case."""
    host = request.client.host if request.client else None
    if host not in _LOOPBACK_HOSTS:
        raise HTTPException(
            status_code=403,
            detail="Brokerage credential endpoints are loopback-only.",
        )


def require_brokerage_connect_enabled() -> None:
    """FAIL-CLOSED master-switch guard for ``/brokerage/connect`` and
    ``/brokerage/disconnect``. ``settings.BROKERAGE_CONNECT_ENABLED`` is
    GUI-writable (gui/env_io.py) — the endpoints remain gated by two further
    independent checks regardless: the ``FOLLOW_API_TOKEN`` command token and
    ``require_loopback``. ``/brokerage/status`` is read-only and NOT gated by
    this flag."""
    if not settings.BROKERAGE_CONNECT_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Brokerage connect is disabled (BROKERAGE_CONNECT_ENABLED=false).",
        )


def require_brokerage_refresh_enabled() -> None:
    """FAIL-CLOSED master-switch guard for ``POST /brokerage/refresh``. A
    DEDICATED flag, NOT ``require_brokerage_connect_enabled``: that one scopes
    credential INTAKE (verify + persist new username/password, or clear them on
    disconnect) — refresh receives no credential material and instead re-uses
    whatever is already configured, but it is still a real, live login against
    the operator's actual brokerage account and must not ride in on a flag
    named for a different action. GUI-writable (as of 2026-08-08) (gui/env_io.py) —
    surfaced in the Feature Flags screen. ``/brokerage/status`` and ``GET /portfolio``
    are read-only and NOT gated by this flag."""
    if not settings.BROKERAGE_REFRESH_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Brokerage refresh is disabled (BROKERAGE_REFRESH_ENABLED=false).",
        )


def require_automation_writes_enabled() -> None:
    """FAIL-CLOSED master-switch guard for the two Data & Automation writes
    with a real persistence/rollback cost: ``PUT /automation/schedule/interval``
    (an ``.env`` edit) and ``POST /automation/resume`` (re-enabling live order
    submission when ``ADVISORY_ONLY=False``). ``settings.AUTOMATION_WRITES_ENABLED``
    is GUI-writable (as of 2026-08-08) — surfaced in the Feature Flags screen.

    ``POST /automation/run`` and ``POST /automation/pause`` are NOT gated by
    this — they sit behind ``require_command_token`` alone (the posture the
    since-archived ``POST /pilots/{id}/follow`` order-queue write had:
    ``FOLLOW_API_TOKEN`` alone, no master flag)."""
    if not settings.AUTOMATION_WRITES_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Automation writes are disabled (AUTOMATION_WRITES_ENABLED=false).",
        )


def require_strategy_writes_enabled() -> None:
    """FAIL-CLOSED master-switch guard for ``PUT /strategy/modules`` (signal
    weights + disabled-module set -> ``.env``). A DEDICATED flag
    (``settings.STRATEGY_WRITES_ENABLED``), NOT ``AUTOMATION_WRITES_ENABLED``:
    that one was scoped to the daemon interval and kill-switch resume, and
    signal-weight tuning changes WHAT THE PLATFORM RECOMMENDS. Mirrors
    ``require_brokerage_connect_enabled`` exactly — GUI-writable (as of 2026-08-08),
    surfaced in the Feature Flags screen. ``GET /strategy/matrix`` is read-only and NOT gated
    by this flag (``require_read_token`` alone, matching ``/brokerage/status``)."""
    if not settings.STRATEGY_WRITES_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Strategy writes are disabled (STRATEGY_WRITES_ENABLED=false).",
        )


def require_llm_writes_enabled() -> None:
    """FAIL-CLOSED master-switch guard for ``PUT /llm/setting`` (AI-capability
    toggle + provider-selection writes -> ``.env``). A DEDICATED flag
    (``settings.LLM_WRITES_ENABLED``), NOT ``AUTOMATION_WRITES_ENABLED`` or
    ``STRATEGY_WRITES_ENABLED``: those were scoped to the daemon interval/
    kill-switch resume and to signal-weight tuning respectively — flipping
    which LLM provider narrates a rationale, or whether the Gravity AI runner
    / Opal research agent can fire, is its own risk class and must not ride
    in on either. Mirrors ``require_strategy_writes_enabled`` exactly —
    GUI-writable (as of 2026-08-08), surfaced in the Feature Flags screen. ``GET /llm/status``
    is read-only and NOT gated by this flag (``require_read_token`` alone,
    matching ``/brokerage/status`` and ``GET /strategy/matrix``)."""
    if not settings.LLM_WRITES_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="LLM writes are disabled (LLM_WRITES_ENABLED=false).",
        )


def require_agentic_discovery_enabled() -> None:
    """FAIL-CLOSED master-switch guard for ``PUT /agentic/scan-config`` (Robinhood
    broker-scan config -> ``output/scan_configs.json``, consumed by the
    ``agentic-discovery`` skill). A DEDICATED flag
    (``settings.AGENTIC_DISCOVERY_ENABLED``), NOT ``AUTOMATION_WRITES_ENABLED``,
    ``STRATEGY_WRITES_ENABLED``, or ``LLM_WRITES_ENABLED``: this changes WHAT THE
    AGENT DISCOVERS (which symbols get scanned and fed toward the gated order
    queue) and must not ride in on any of those. ``settings.AGENTIC_DISCOVERY_ENABLED``
    is GUI-writable by operator decision — the endpoint remains gated by the
    ``FOLLOW_API_TOKEN`` command token regardless. ``GET /agentic/status`` and ``GET
    /agentic/discovery`` are read-only and NOT gated by this flag
    (``require_read_token`` alone, matching ``GET /strategy/matrix`` and ``GET
    /llm/status``)."""
    if not settings.AGENTIC_DISCOVERY_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Agentic discovery writes are disabled (AGENTIC_DISCOVERY_ENABLED=false).",
        )


def require_general_settings_writes_enabled() -> None:
    """FAIL-CLOSED master-switch guard for ``PUT /settings/tunables`` (general
    runtime tunables — Kelly sizing, risk gate, forecasting, market data,
    runtime/ops -> ``.env``). A DEDICATED flag (``settings.GENERAL_SETTINGS_WRITES_ENABLED``),
    NOT ``AUTOMATION_WRITES_ENABLED``, ``STRATEGY_WRITES_ENABLED``,
    ``LLM_WRITES_ENABLED``, or ``AGENTIC_DISCOVERY_ENABLED``: this changes sizing
    and risk-gate behavior (how large a position gets, when the risk gate blocks
    an order), its own risk class, and must not ride in on any of those. Mirrors
    ``require_strategy_writes_enabled`` exactly — GUI-writable (as of 2026-08-08),
    surfaced in the Feature Flags screen. ``GET /settings/tunables`` is read-only and NOT
    gated by this flag (``require_read_token`` alone, matching ``GET
    /strategy/matrix``, ``GET /llm/status``, and ``GET /agentic/status``)."""
    if not settings.GENERAL_SETTINGS_WRITES_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Settings writes are disabled (GENERAL_SETTINGS_WRITES_ENABLED=false).",
        )


def require_macro_gate_writes_enabled() -> None:
    """FAIL-CLOSED master-switch guard for ``PUT /observability/macro-gate``
    (flips ``MACRO_REGIME_GATE_ENABLED`` -> ``.env``). A DEDICATED flag
    (``settings.MACRO_GATE_WRITES_ENABLED``), NOT
    ``GENERAL_SETTINGS_WRITES_ENABLED``/``STRATEGY_WRITES_ENABLED``/
    ``AUTOMATION_WRITES_ENABLED``/``LLM_WRITES_ENABLED``/
    ``AGENTIC_DISCOVERY_ENABLED``: this is the operator-controlled bypass for
    ``PreTradeRiskGate.macro_kill_switch_check`` (the recession/credit-event BUY
    veto), its own risk class, and must not ride in on any sibling flag. Mirrors
    ``require_general_settings_writes_enabled`` exactly — deliberately NOT
    GUI-writable, surfaced in the Feature Flags screen. ``GET /observability/summary`` is
    read-only and NOT gated by this flag (``require_read_token`` alone, matching
    every other GET here)."""
    if not settings.MACRO_GATE_WRITES_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Macro gate writes are disabled (MACRO_GATE_WRITES_ENABLED=false).",
        )

def require_paper_broker_writes_enabled() -> None:
    if not settings.PAPER_BROKER_WRITES_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Paper broker writes are disabled (PAPER_BROKER_WRITES_ENABLED=false)."
        )

def require_live_trade_approval_enabled() -> None:
    if not settings.LIVE_TRADE_APPROVAL_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Live trade approval is disabled (LIVE_TRADE_APPROVAL_ENABLED=false).",
        )

def require_rag_query_enabled() -> None:
    """FAIL-CLOSED master-switch guard for ``POST /rag/query``. A DEDICATED
    flag (``settings.RAG_QUERY_API_ENABLED``), NOT ``AI_GENERATION_API_ENABLED``:
    that flag's own description enumerates the three specific
    ``/data/ai/{commentary,chart,research}/{symbol}`` endpoints on the Data
    API it gates -- reusing it here would silently widen its documented
    scope to a different service. Same risk class though (a real, paid LLM
    call via ``llm/router.py::get_rationale_provider``, otherwise reachable
    behind ``require_command_token`` alone), so it gets the identical
    fail-closed treatment. Mirrors ``require_strategy_writes_enabled``
    exactly — GUI-writable (as of 2026-08-08), surfaced in the Feature Flags screen.
    There is no read-only companion endpoint to exempt (this is the entry
    point being wired up for the first time)."""
    if not settings.RAG_QUERY_API_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="RAG query is disabled (RAG_QUERY_API_ENABLED=false).",
        )


def require_rlhf_calibration_enabled() -> None:
    """FAIL-CLOSED master-switch guard for the RLHF Calibration Review Queue's
    write endpoints (``POST /rlhf/proposals``, ``POST
    /rlhf/proposals/{id}/review``, ``POST /rlhf/export-sft``).

    ``settings.RLHF_CALIBRATION_ENABLED`` defaults ``True`` — every proposal
    here is hypothetical and paper-only (no capital, no broker, no
    ``TransactionsStore``/``OrderManager`` involvement, see
    ``rlhf_calibration_store.py``'s module docstring), so per this repo's
    2026-08-03 convention a new admin/write capability with no capital or
    execution risk ships active by default rather than behind a fresh opt-in
    flag. GUI-writable in ``gui/env_io.py``'s ``ALLOWED_KEYS`` (created there
    directly, not reclassified — mirrors ``AGENTIC_DISCOVERY_ENABLED``'s
    precedent: this endpoint remains independently gated by
    ``FOLLOW_API_TOKEN`` regardless of the flag's own GUI-writability, so a
    GUI toggle alone can never bypass the command-token check).

    ``POST /rlhf/proposals`` exists even though the webapp itself never calls
    it — a sibling MCP tool creates real proposals by calling
    ``RlhfCalibrationStore`` directly, not through this HTTP API — it is kept
    for API completeness and so this feature's own tests can create fixture
    data through the real API rather than reaching into the store directly.
    ``GET /rlhf/summary`` is read-only and NOT gated by this flag
    (``require_read_token`` alone, matching every other GET here)."""
    if not settings.RLHF_CALIBRATION_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="RLHF calibration writes are disabled (RLHF_CALIBRATION_ENABLED=false).",
        )


def require_forecast_backfill_enabled() -> None:
    """FAIL-CLOSED master-switch guard for ``POST /pilots/forecast_backfill/run``
    and ``POST /pilots/forecast_backfill/cancel/{job_id}``. A DEDICATED flag
    (``settings.FORECAST_BACKFILL_ENABLED``), default ``False``. GUI-writable
    (``gui/env_io.py``'s ``ALLOWED_KEYS``) like every other non-secret
    tunable, per explicit operator decision, but also a
    ``settings_keysets.DANGEROUS_KEYS`` member (``SAFETY_CRITICAL_KEY_REASONS``),
    requiring typed confirmation on write regardless of editor — see that
    flag's own ``settings.py`` docstring for why: unlike an ordinary
    config-toggle write, this spawns a CPU-bound subprocess that trains and
    overwrites the meta-labeler model artifacts (``ml/models/meta_*.pkl``)
    feeding the live ``meta_label_composite`` score, a materially heavier and
    more consequential action. ``GET /pilots/forecast_backfill`` and
    ``GET /pilots/forecast_backfill/status/{job_id}`` are read-only and NOT
    gated by this flag (``require_read_token`` alone, matching every other
    GET here)."""
    if not settings.FORECAST_BACKFILL_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Forecast backfill runs are disabled (FORECAST_BACKFILL_ENABLED=false).",
        )


if not settings.STATE_API_TOKEN:
    logger.warning(
        "STATE_API_TOKEN not set — Pilots read endpoints are UNAUTHENTICATED. "
        "Set STATE_API_TOKEN to require a bearer token before exposing this API."
    )
if not settings.FOLLOW_API_TOKEN:
    logger.warning(
        "FOLLOW_API_TOKEN not set — command-token endpoints (writes, job "
        "launches, brokerage connect) are DISABLED (fail-closed, 403 on every "
        "call). Set FOLLOW_API_TOKEN to enable them."
    )


# ---------------------------------------------------------------------------
# Path resolvers (read live from settings so tests can monkeypatch OUTPUT_DIR)
# ---------------------------------------------------------------------------


def _snapshot_path() -> str:
    """Resolve ``output/state_snapshot.json`` from live settings per call."""
    return str(settings.OUTPUT_DIR / "state_snapshot.json")


def _history_dir() -> str:
    """Resolve the rotated-snapshot history dir from live settings per call."""
    return str(settings.OUTPUT_DIR / "history")


def _reports_dir() -> Optional[str]:
    """Directory of ``*_validation_summary.json`` files.

    ``None`` -> ``pilots.performance`` uses its default ``reports/`` dir. Tests
    monkeypatch this to point at ``tests/fixtures``.
    """
    return None


def _validation_history_dir() -> str:
    """Directory of ``*_validation_history.jsonl`` run-over-run files.

    Independent of ``_history_dir()`` (the rotated STATE-SNAPSHOT history used
    by ``scoring.pilot_trades`` — a different concept entirely) and of
    ``_reports_dir()`` (the CURRENT validation summary, not its history).
    Defaults to the real ``reports/history`` dir; tests monkeypatch this to
    point at a fixture directory.
    """
    return "reports/history"


def _decision_log_path():
    """Resolve ``output/decision_log.jsonl`` from live settings per call.

    The WRITE side (``POST /decisions``) and the READ side
    (``pilots.calibration`` recommendation-tracking / recent-decisions) both
    resolve from ``settings.OUTPUT_DIR`` so they agree and stay isolatable under
    a tests-patched OUTPUT_DIR (matching ``_snapshot_path`` et al.)."""
    return settings.OUTPUT_DIR / "decision_log.jsonl"


def _load_snapshot() -> Optional[dict]:
    """Load the current state snapshot, or ``None`` (never raises)."""
    return scoring.load_snapshot(_snapshot_path())


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------



class PilotSimulationRequest(BaseModel):
    """Body for ``POST /pilots/{id}/simulate``. ``allocation_amount`` is the
    hypothetical USD amount to allocate to the Pilot on top of the operator's
    real current portfolio — must be positive (a zero/negative allocation
    isn't a "what-if", it's a no-op or a withdrawal, neither of which this
    endpoint models)."""
    # NaN/Infinity rejected with a 422 (docs/known_issues/pilots_api_nonfinite_request_bodies_2026_11.md).
    model_config = ConfigDict(allow_inf_nan=False)

    allocation_amount: float = Field(..., gt=0.0)


class PauseRequest(BaseModel):
    """Body for ``POST /automation/pause``. A non-empty reason is required —
    mirrors ``docs/RUNBOOK.md`` §6's own pause-procedure example, and guards
    against a fat-fingered click leaving no record of why."""

    reason: str = Field(..., min_length=1)


class ResumeRequest(BaseModel):
    """Body for ``POST /automation/resume``. ``confirm`` guards against a
    fat-fingered click (not an attacker — the real gates are the command
    token, AUTOMATION_WRITES_ENABLED, and the ADVISORY_ONLY check)."""

    confirm: bool = Field(..., description="Must be true.")
    reason: str = Field(..., min_length=1)


class IntervalUpdateRequest(BaseModel):
    """Body for ``PUT /automation/schedule/interval``. ``0`` disables the
    daemon's internal timer (on-demand only); otherwise MUST be in
    ``[settings.INTERVAL_MIN_SECONDS, settings.INTERVAL_MAX_SECONDS]``.
    Validation bounds match ``api/control_api.py``'s equivalent body — the
    shared policy function is what keeps all three from drifting apart (see
    ``settings.py``'s docstring on it)."""

    interval_seconds: int = Field(..., ge=0, le=_INTERVAL_MAX_SECONDS)

    @field_validator("interval_seconds")
    @classmethod
    def _validate(cls, v: int) -> int:
        return _validate_interval_seconds(v)


class ExecutionModeUpdateRequest(BaseModel):
    """Body for ``PUT /automation/execution-mode``.

    ``confirm`` is the dangerous-key acknowledgement, matching the contract
    ``PUT /settings/tunables`` uses for the same ``settings_keysets.
    DANGEROUS_KEYS`` fields: every dangerous key this call is about to write
    (``ADVISORY_ONLY`` always; ``DRY_RUN`` too when ``mode != "advisory"``)
    must appear here mapped to ITS OWN NAME, e.g. ``{"ADVISORY_ONLY":
    "ADVISORY_ONLY"}`` — see ``_require_dangerous_confirmation``. Absent or
    wrong -> 422, and nothing is written. ``PAPER_TRADING`` (also written when
    ``mode != "advisory"``) joined ``DANGEROUS_KEYS`` in the 2026-11 safety
    sweep (sw001), but this endpoint keeps its existing confirmation set: the
    mode change it belongs to is already typed-confirmed through
    ``ADVISORY_ONLY``/``DRY_RUN`` (see ``update_execution_mode``)."""
    mode: Literal["live", "paper", "simulation", "advisory"]
    advisory_only: bool
    confirm: Dict[str, str] = Field(default_factory=dict, max_length=8)


class DecisionCreateRequest(BaseModel):
    """Body for ``POST /decisions`` — append one operator decision to the
    journal (``gui/decision_log.py``). ``action_taken`` is validated against the
    ``{acted, passed, modified}`` set (422 with a stable ``invalid_action`` tag
    otherwise — the frontend branches on the tag, not the message)."""
    # NaN/Infinity rejected with a 422 (docs/known_issues/pilots_api_nonfinite_request_bodies_2026_11.md).
    model_config = ConfigDict(allow_inf_nan=False)

    symbol: str = Field(..., min_length=1)
    action_taken: str = Field(..., min_length=1)
    signal_action: str = Field(default="")
    conviction: Optional[float] = Field(default=None)
    notes: str = Field(default="")
    signal_ts: str = Field(default="")


class BrokerageConnectRequest(BaseModel):
    """Body for ``POST /brokerage/connect``. Never logged (CONSTRAINT #3) —
    Pydantic's default repr is not invoked anywhere in this module's logging.

    No ``mfa_code`` field: Robinhood login here uses device-approval push
    login (``data.robinhood_login_worker``) — the operator taps "approve" in
    the Robinhood app itself, so no authenticator code is ever collected or
    submitted over HTTP."""

    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


class ForecastBackfillRunRequest(BaseModel):
    """Body for ``POST /pilots/forecast_backfill/run``.

    ``horizons`` ends up in a model filename
    (``ml/forecast_backfill.py``'s ``f"meta_{model_type}_{h}d.pkl"``) that
    gets opened for writing — bounded here (CodeQL: uncontrolled data in a
    path expression) so it can only ever be a small positive integer, never
    something that could compose a path-traversal segment. The engine itself
    re-validates independently (CONSTRAINT: validate at boundaries, but never
    trust a single layer) — see ``AgenticForecastBackfiller.__init__``.
    """

    tickers: Optional[list[str]] = Field(default=None)
    # None -> AgenticForecastBackfiller computes settings.FORECAST_BACKFILL_LOOKBACK_YEARS
    # (default 4) back from end_date, rather than duplicating that default here.
    start_date: Optional[str] = Field(default=None)
    end_date: Optional[str] = Field(default=None)
    use_fmp: bool = Field(default=True)
    horizons: Optional[list[int]] = Field(default=None)
    strategy_ids: Optional[list[str]] = Field(default=None)
    theta_c: Optional[float] = Field(default=None, ge=0.0, le=1.0)

    @field_validator("horizons")
    @classmethod
    def _validate_horizons(cls, v: Optional[list[int]]) -> Optional[list[int]]:
        if v is None:
            return v
        for h in v:
            if isinstance(h, bool) or not isinstance(h, int) or not (0 < h <= 3650):
                raise ValueError(
                    f"horizons must be positive integers (days) <= 3650, got {h!r}"
                )
        return v


class BrinsonFachlerRow(BaseModel):
    """One sector row of the wire-format matrix for
    ``POST /portfolio/attribution/brinson-fachler``. All weight/return fields
    are PERCENT (e.g. ``28.0`` for 28%, not the fraction ``0.28`` the engine
    itself consumes) — ``pilots.brinson.build_brinson_fachler_frames`` does
    the ``/100`` conversion server-side."""

    sector: str = Field(..., min_length=1)
    portfolio_weight_pct: float = 0.0
    portfolio_return_pct: float = 0.0
    benchmark_weight_pct: float = 0.0
    benchmark_return_pct: float = 0.0


class BrinsonFachlerRequest(BaseModel):
    """Body for ``POST /portfolio/attribution/brinson-fachler``."""

    rows: List[BrinsonFachlerRow] = Field(..., min_length=1)


# Stable 422 tags for PUT /strategy/modules validation failures — the frontend
# branches on these, never on a message string.
_MODULE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class StrategyModulesUpdateRequest(BaseModel):
    """Body for ``PUT /strategy/modules``. Full idempotent replacement of the
    two ``.env`` keys ``SIGNAL_WEIGHTS`` + ``DISABLED_SIGNAL_MODULES``.

    ``weights`` MUST cover every currently-known module: ``write_setting`` replaces
    the WHOLE ``SIGNAL_WEIGHTS`` JSON, so an omitted module would be silently zeroed
    (``_effective_weights.get(name, 0.0)``). The PWA always echoes back the full set
    it read, so full coverage is free. Validation raises ``ValueError`` with a
    stable tag string (``incomplete_weights`` / ``weight_out_of_bounds`` /
    ``pinned_zero_module`` / ``invalid_module_name`` / ``unknown_module``); the
    ``/strategy/modules`` handler maps these to 422 with the tag preserved."""

    weights: Dict[str, float] = Field(..., max_length=128)
    disabled: List[str] = Field(default_factory=list, max_length=128)


class LlmSettingUpdateRequest(BaseModel):
    """Body for ``PUT /llm/setting``. A single-key ``.env`` write: ``key`` is
    either a capability's ``toggle_key`` (bool, e.g. ``LLM_COMMENTARY_ENABLED``)
    or a ``provider_selector_setting`` (str, e.g.
    ``LLM_COMMENTARY_RATIONALE_PROVIDER`` -> ``"claude"``/``"gemini"``/``"none"``).
    Unlike ``PUT /strategy/modules`` this is NOT a multi-key atomic write — each
    AI-capability toggle/selector is an independent scalar, so
    ``shared.env_io.write_setting`` (single-key) is the right primitive, not
    ``write_many_atomic``. ``key`` is validated against
    ``shared.ai_control_center.validate_toggle_write`` (CONSTRAINT #3: secret keys
    are rejected, as is any key outside ``shared.env_io.ALLOWED_KEYS``) before the
    write is attempted."""

    key: str = Field(..., min_length=1)
    value: Union[bool, str]


class MacroGateUpdateRequest(BaseModel):
    """Body for ``PUT /observability/macro-gate``. A single-key ``.env`` write
    (``MACRO_REGIME_GATE_ENABLED``) — mirrors ``LlmSettingUpdateRequest``'s
    single-scalar shape, not ``StrategyModulesUpdateRequest``'s multi-key atomic
    write (there is only ever one key here). ``reason`` is REQUIRED (non-empty)
    — a fat-finger guard mirroring ``PauseRequest``/``ResumeRequest``, NOT a
    security control (the real gates are the command token and
    ``MACRO_GATE_WRITES_ENABLED``); it is not persisted anywhere today (no
    audit-log surface exists yet for this endpoint) but is validated so the
    webapp's confirm-modal contract stays honest — a caller cannot skip typing
    one."""

    enabled: bool
    reason: str = Field(..., min_length=1)


class ScanConfigRequest(BaseModel):
    """Body for ``PUT /agentic/scan-config``. Create/replace ONE named Robinhood
    broker-scan config in ``output/scan_configs.json`` (``pilots.scan_config_store.
    ScanConfigStore``), consumed by the ``agentic-discovery`` Claude Code skill —
    NOT an ``.env`` write (scan configs are structured, multi-row, operator-editable
    data, not a global tunable). ``filters`` is stored
    verbatim; this API has no knowledge of the Robinhood scanner's filter schema
    (``get_scanner_filter_specs`` on the Robinhood MCP is the source of truth for
    that — only the discovery skill calls it), so nothing here validates filter
    keys/values beyond basic JSON-ability."""

    name: str = Field(..., min_length=1, max_length=64)
    filters: Dict[str, Any] = Field(default_factory=dict, max_length=64)
    enabled: bool = True


class WatchRequest(BaseModel):
    """Body for ``POST /agentic/watch``. Start tracking a discovered candidate by
    appending its symbol to ``watchlist.txt`` (via ``pilots.watchlist_writer``),
    the same file ``pipeline/advisory_inputs.py::load_watchlist()`` reads when
    building the evaluation universe. NOT an ``.env`` write and NOT an order — it
    is not retroactive and places nothing; the symbol enters the universe on the
    next pipeline run. The symbol shape is validated in the writer (rejected,
    never sanitized)."""

    symbol: str = Field(..., min_length=1, max_length=16)


class RlhfProposalCreateRequest(BaseModel):
    """Body for ``POST /rlhf/proposals`` — records one hypothetical, paper-only
    AI trade proposal (``rlhf_calibration_store.RlhfCalibrationStore
    .create_proposal``). ``action``/``confidence`` are intentionally NOT
    Pydantic-bounded here (no ``Literal``, no ``ge``/``le``) — the store is the
    single source of truth for those two validations and raises ``ValueError``
    with a message this endpoint maps to a stable ``invalid_action`` /
    ``invalid_confidence`` 422 tag; duplicating the bound at this layer would
    just produce a second, differently-shaped error response for the same
    failure. ``price`` is optional — omitted, the handler best-effort resolves
    a live quote (see ``create_rlhf_proposal``)."""

    symbol: str = Field(..., min_length=1, max_length=20)
    action: str = Field(..., min_length=1)
    rationale: str = Field(..., min_length=1)
    confidence: float
    quantity: Optional[float] = None
    price: Optional[float] = None
    rsi: Optional[float] = None
    sentiment_score: Optional[float] = None
    extra_context: Optional[Dict[str, Any]] = None


class RlhfProposalReviewRequest(BaseModel):
    """Body for ``POST /rlhf/proposals/{id}/review`` — a human's 1-5 star
    rating (+ optional corrective comment) for one proposal. ``human_rating``
    is deliberately NOT Pydantic-bounded (see ``RlhfProposalCreateRequest``'s
    docstring for why) — ``RlhfCalibrationStore.submit_review`` raises
    ``ValueError`` for an out-of-range rating, mapped to a stable
    ``invalid_rating`` 422 tag."""

    human_rating: int
    human_correction: Optional[str] = None


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


_TOP_HOLDINGS_PREVIEW_N = 3

def _pilot_summary(pilot: Any, snapshot: Optional[dict]) -> Dict[str, Any]:
    """The PilotSummary contract (webapp/src/api/types.ts): identity + headline
    metrics + holdings_count + ``long_only``.

    The follow proxies (``aum_proxy``/``followers_proxy``) and ``followable``
    were removed with Follow-a-Pilot (2026-09, step 4c): with no follows
    they were always 0, and no client needs them.

    Shared by BOTH the marketplace list (``/pilots``) and the detail endpoint
    (``/pilots/{id}``, whose ``PilotDetail extends PilotSummary``) so the two
    responses can never silently drift apart again.
    """
    holdings = scoring.pilot_holdings(pilot, snapshot) if snapshot is not None else []
    return {
        "id": pilot.id,
        "name": pilot.name,
        "category": pilot.category,
        "description": pilot.description,
        "headline": performance.pilot_headline(pilot, reports_dir=_reports_dir()),
        "holdings_count": len(holdings),
        "top_holdings": holdings[:_TOP_HOLDINGS_PREVIEW_N],
        "long_only": pilot.long_only,
    }


# `_serialize_portfolio` now lives in pilots/portfolio.py (dependency-light —
# see that module's docstring) and is imported above as `_serialize_portfolio`
# to keep this file's one internal call site unchanged.


# ---------------------------------------------------------------------------
# Read endpoints
# ---------------------------------------------------------------------------


@app.get("/health")
def health() -> Dict[str, str]:
    """Liveness of this API process. Always open, no auth."""
    return {"status": "ok"}


@app.get("/pilots", dependencies=[Depends(require_read_token)])
def list_pilots() -> List[Dict[str, Any]]:
    """Return every Pilot with its headline metrics and the count of names it
    currently holds (0 when no snapshot exists — the list is never 404'd on a
    cold start)."""
    snapshot = _load_snapshot()
    return [_pilot_summary(p, snapshot) for p in catalog.list_pilots()]


@app.get("/pilots/forecast_backfill", dependencies=[Depends(require_read_token)])
def get_forecast_backfill_status() -> Dict[str, Any]:
    """Return multi-horizon forecast backfill status, trained meta-labeler metrics,
    and summary metadata from output/agentic_forecast_summary.json."""
    summary_path = settings.OUTPUT_DIR / "agentic_forecast_summary.json"
    if summary_path.exists():
        try:
            with open(summary_path, "r") as f:
                return json.load(f)
        except Exception as exc:
            # Dead-letter (CONSTRAINT #6): a corrupt/malformed summary file must
            # never 500 this GET -- the webapp's ForecastBackfillScreen has no
            # route to trigger a fresh run once useApi()'s error branch takes
            # over (it hides the "Run Backfill" controls behind an ErrorState
            # with only a Retry button, which would just hit this same corrupt
            # file forever). Degrade to an honest, DISTINCT status instead of
            # silently reporting "not_run" (that would be a CONSTRAINT #4
            # fabrication -- the file DID run, it's just unreadable now) so the
            # operator can still see the screen and kick off a new run, which
            # overwrites and self-heals the corrupt file.
            logger.error(f"Failed to read agentic_forecast_summary.json: {exc}", exc_info=True)
            return {
                "status": "error",
                "timestamp": None,
                "horizons": getattr(settings, "FORECAST_BACKFILL_HORIZONS", [10, 30, 60, 90]),
                "metrics": {},
                "eligibility": {},
                "tickers": settings.DEFAULT_TICKERS,
                "message": (
                    "The forecast backfill summary file exists but could not be "
                    "read (corrupt or malformed JSON) -- see server logs. Run "
                    "the backfill again to regenerate it."
                ),
            }

    return {
        "status": "not_run",
        "timestamp": None,
        "horizons": getattr(settings, "FORECAST_BACKFILL_HORIZONS", [10, 30, 60, 90]),
        "metrics": {},
        "eligibility": {},
        "tickers": settings.DEFAULT_TICKERS,
        "message": "Forecast backfill has not been run yet.",
    }


@app.post(
    "/pilots/forecast_backfill/run",
    status_code=202,
    dependencies=[
        Depends(require_forecast_backfill_enabled),
        Depends(require_command_token),
    ],
)
def run_forecast_backfill_endpoint(req: ForecastBackfillRunRequest) -> Any:
    """Start an asynchronous, on-demand forecast backfill cycle across
    specified tickers & horizons, returning immediately (202) with the
    job's initial status rather than blocking on the multi-minute,
    CPU-bound training run itself.

    ``AgenticForecastBackfiller``'s 6-step pipeline (fetch data -> technical
    features -> primary signals -> meta targets -> backtrain meta-labelers
    -> execute backfill -> export) now runs in an isolated, killable
    subprocess (``ml.forecast_backfill_worker``, via
    ``ml.forecast_backfill_job.start_job``) instead of this request handler
    -- the previous implementation held the HTTP connection open for the
    entire run. Poll ``GET /pilots/forecast_backfill/status/{job_id}`` for
    ``phase``/``step``/``state`` until it reaches a terminal state
    (``succeeded``/``failed``/``timeout``/``cancelled``).

    Single-flight, same invariant the old in-process ``threading.Lock``
    enforced: a second call while a run is already in progress would
    otherwise race on the SAME shared output files (``ml/models/meta_*.pkl``,
    ``output/agentic_forecast_backfill.csv``,
    ``output/agentic_forecast_summary.json``) and could corrupt them via
    interleaved writes. ``start_job`` returns ``None`` in that case; the
    structured 409 body below carries the EXISTING job's id (mirrors
    ``POST /automation/run``'s ``already_running`` response shape) so the
    caller can poll it instead of hitting a dead end.

    Gated by two independent controls (see the dependencies above): the
    dedicated ``FORECAST_BACKFILL_ENABLED`` flag (default ``False``,
    GUI-writable but confirmation-required -- see
    ``require_forecast_backfill_enabled``) and the fail-closed command
    token.

    ``req.horizons`` is still validated by ``ForecastBackfillRunRequest``'s
    own ``@field_validator`` -- FastAPI resolves the route's ``dependencies``
    (including the two guards above) BEFORE parsing/validating the request
    body, so an invalid ``horizons`` value only reaches a 422 once both
    guards already passed; it never reaches ``start_job`` (and therefore
    never spawns a subprocess) either way.
    """
    job = forecast_backfill_job.start_job(req.model_dump())
    if job is None:
        existing_job_id = forecast_backfill_job.get_active_job_id()
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "detail": "A forecast backfill run is already in progress.",
                    "job_id": existing_job_id,
                }
            },
        )
    return forecast_backfill_job.serialize_job(job)


@app.get(
    "/pilots/forecast_backfill/status/{job_id}",
    dependencies=[Depends(require_read_token)],
)
def get_forecast_backfill_job_status(job_id: str) -> Dict[str, Any]:
    """Poll the state of a job started by
    ``POST /pilots/forecast_backfill/run``. 404 if the job_id is unknown."""
    job = forecast_backfill_job.get_job_state(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown forecast backfill job.")
    return forecast_backfill_job.serialize_job(job)


@app.post(
    "/pilots/forecast_backfill/cancel/{job_id}",
    dependencies=[
        Depends(require_forecast_backfill_enabled),
        Depends(require_command_token),
    ],
)
def cancel_forecast_backfill_job(job_id: str) -> Dict[str, Any]:
    """Cancel an in-flight forecast backfill job (SIGTERM -> SIGKILL the
    isolated worker process). 404 if the job_id is unknown."""
    try:
        cancelled = forecast_backfill_job.cancel_job(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown forecast backfill job.")
    job = forecast_backfill_job.get_job_state(job_id)
    payload = forecast_backfill_job.serialize_job(job) if job else {"job_id": job_id}
    payload["cancelled"] = cancelled
    return payload


@app.get("/pilots/weekly-digest", dependencies=[Depends(require_read_token)])
def get_weekly_digest() -> Dict[str, Any]:
    """Returns the weekly digest payload combining top radar signals with viewing history
    and sector gaps.

    Gated on ``settings.WEEKLY_DIGEST_ENABLED`` (default ``False``) -- this
    is an explicit opt-in feature per the introducing plan's own §7 ("a new
    recurring interruption, not a passive diagnostic, deserves explicit
    opt-in"). Before this fix, neither this endpoint nor the webapp panel
    that calls it actually enforced that: on a completely default install,
    every operator hit the full ``compose_digest()`` computation --
    including a sector-gap lookup that could reach a live
    network/broker-login path -- on every Marketplace page load, regardless
    of the flag. When disabled, this returns an honest empty payload (never
    a fabricated one) WITHOUT invoking ``compose_digest()`` at all.
    """
    if not settings.WEEKLY_DIGEST_ENABLED:
        payload = weekly_digest.DigestPayload(
            items=[],
            personalization_active=False,
            reason="Weekly Digest is not enabled.",
        )
        return dataclasses.asdict(payload)
    payload = weekly_digest.compose_digest(_snapshot_path())
    return dataclasses.asdict(payload)


@app.get("/pilots/{pilot_id}", dependencies=[Depends(require_read_token)])
def get_pilot_detail(pilot_id: str) -> Any:
    """Full Pilot detail: identity + top-N holdings + sector allocation +
    headline + recent signal-change trades + ``as_of``.

    404s on an unknown Pilot id. When no snapshot exists yet the Pilot is still
    returned with empty holdings/sector/trades, ``as_of=null`` and an honest
    ``reason`` — never fabricated (CONSTRAINT #4)."""
    pilot = catalog.get_pilot(pilot_id)
    if pilot is None:
        raise HTTPException(status_code=404, detail=_UNKNOWN_PILOT_DETAIL)

    snapshot = _load_snapshot()
    # Start from the full PilotSummary contract (headline + long_only) so
    # detail carries every summary field it extends, then layer on the
    # detail-only identity + holdings fields.
    payload = _pilot_summary(pilot, snapshot)
    payload["validation_strategy_id"] = pilot.validation_strategy_id
    payload["weights"] = dict(pilot.weights)
    has_news = pilot.weights.get("news_catalyst", 0.0) > 0.0
    payload["news_coverage"] = news_catalyst.get_news_catalyst_coverage() if has_news else None

    if snapshot is None:
        payload.update(
            {
                "holdings": [],
                "sector_allocation": [],
                "recent_trades": [],
                "recent_trades_reason": None,
                "as_of": None,
                "reason": _MISSING_SNAPSHOT_DETAIL,
            }
        )
        return payload

    holdings = scoring.pilot_holdings(pilot, snapshot)
    # The status, not the bare list: an empty trail can mean "no changes", "not
    # enough history yet" or "history unreadable" -- recent_trades_reason says
    # which (None = two or more snapshots were read, so [] really is no change).
    trade_status = scoring.pilot_trades_status(pilot, history_dir=_history_dir())
    trades = trade_status["trades"]
    payload.update(
        {
            "holdings": holdings,
            "sector_allocation": scoring.sector_allocation(holdings),
            "recent_trades": trades[-_DETAIL_TRADES_LIMIT:],
            "recent_trades_reason": trade_status["reason"],
            "as_of": snapshot.get("timestamp"),
            "reason": None,
        }
    )
    return payload


@app.get("/pilots/{pilot_id}/performance", dependencies=[Depends(require_read_token)])
def get_pilot_performance(
    pilot_id: str,
    range: str = Query("1M"),  # noqa: A002 - matches the ?range= query param name
) -> Dict[str, Any]:
    """Honest backtest performance for a Pilot. 404 on unknown Pilot, 422 on an
    out-of-set ``range``. ``curve`` is the real downsampled base-100 OOS equity
    series persisted by the harness, tail-sliced to ``range`` — ``null`` when the
    Pilot has no backtest or the summary predates the field; never synthesized
    (CONSTRAINT #4). ``benchmark`` is the buy-&-hold-of-the-underlying overlay;
    ``macro_benchmark`` is a SEPARATE, explicitly-labeled SPY (broad-market)
    overlay — ``null`` when SPY was unavailable or the underlying already IS SPY
    (redundant), never fabricated."""
    pilot = catalog.get_pilot(pilot_id)
    if pilot is None:
        raise HTTPException(status_code=404, detail=_UNKNOWN_PILOT_DETAIL)
    if range not in _ALLOWED_RANGES:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid range '{range}'. Allowed: {list(_ALLOWED_RANGES)}.",
        )
    return performance.pilot_performance(pilot, range=range, reports_dir=_reports_dir())


@app.get("/pilots/{pilot_id}/holdings", dependencies=[Depends(require_read_token)])
def get_pilot_holdings(pilot_id: str) -> List[Dict[str, Any]]:
    """Top-N Pilot holdings. 404 on unknown Pilot; empty list when no snapshot."""
    pilot = catalog.get_pilot(pilot_id)
    if pilot is None:
        raise HTTPException(status_code=404, detail=_UNKNOWN_PILOT_DETAIL)
    snapshot = _load_snapshot()
    if snapshot is None:
        return []
    return scoring.pilot_holdings(pilot, snapshot)


@app.get("/pilots/{pilot_id}/trades", dependencies=[Depends(require_read_token)])
def get_pilot_trades(
    pilot_id: str,
    limit: int = Query(_DEFAULT_TRADES_LIMIT, ge=1, le=500),
) -> List[Dict[str, Any]]:
    """Recent signal-change trades (ENTER/EXIT/REWEIGHT) for a Pilot, most
    recent last, capped at ``limit``. 404 on unknown Pilot; empty when history
    holds fewer than two snapshots; 503 when the history could not be read
    (never an ``[]`` that reads as "no changes" -- CONSTRAINT #4)."""
    pilot = catalog.get_pilot(pilot_id)
    if pilot is None:
        raise HTTPException(status_code=404, detail=_UNKNOWN_PILOT_DETAIL)
    status = scoring.pilot_trades_status(pilot, history_dir=_history_dir())
    if status["read_error"]:
        raise HTTPException(status_code=503, detail=status["reason"])
    return status["trades"][-limit:]


@app.post("/pilots/{pilot_id}/simulate", dependencies=[Depends(require_read_token)])
def simulate_pilot(pilot_id: str, body: PilotSimulationRequest) -> Dict[str, Any]:
    """Real, honest "What-If" simulation: what would the operator's portfolio
    risk metrics look like if ``body.allocation_amount`` (USD) were allocated
    to this Pilot on top of their real current holdings?

    ``require_read_token`` ALONE — this performs no writes (no order is
    placed, nothing is persisted), matching this file's
    "interactive, on-demand" read
    tier per the pilots-endpoint skill.

    Every number returned is either reused verbatim from the same real
    computation the Observability screen shows, or derived from a synthetic
    equity curve built out of real historical daily closes — see
    ``pilots.simulation.simulate_pilot_allocation``'s docstring for the exact
    formula and the honesty note on why ``heat_pct_projected`` is always
    ``None`` (there is no honest way to project unrealized P&L for a
    hypothetical, never-entered position — CONSTRAINT #4).

    404 on an unknown Pilot id. Never 500s — a missing snapshot or missing
    price history degrades to the honest null shape with a ``reason``
    (CONSTRAINT #6)."""
    pilot = catalog.get_pilot(pilot_id)
    if pilot is None:
        raise HTTPException(status_code=404, detail=_UNKNOWN_PILOT_DETAIL)
    return simulation.simulate_pilot_allocation(pilot_id, body.allocation_amount)


@app.get("/universe", dependencies=[Depends(require_read_token)])
def get_universe() -> Dict[str, Any]:
    """The tracked-symbol universe (held positions ∪ watchlist) for the PWA's
    symbol autocomplete — every entry resolves to a real ``GET /symbols/{ticker}``
    detail page.

    Reads only persisted state (the snapshot's ``signals[]``) — never calls an
    engine. Returns ``{"symbols": []}`` on a cold start (no snapshot yet); never
    404s and never 500s (CONSTRAINT #6). Each row's ``action`` is the holding-aware
    advisory action when present, else the raw signal action, else ``null`` — it
    only decorates the suggestion and is never fabricated (CONSTRAINT #4)."""
    return {"symbols": symbols.list_universe(_load_snapshot())}


@app.post("/universe/{symbol}/reinclude", dependencies=[Depends(require_command_token)])
def reinclude_universe_symbol(symbol: str) -> Dict[str, Any]:
    """Manual escape hatch: undo an automated symbol-rating exclusion.

    Fail-closed ``require_command_token`` ALONE — deliberately NO dedicated
    master-switch flag, matching ``POST /decisions``'/``POST /automation/pause``'s
    risk tier (see the pilots-endpoint auth taxonomy): this only breaks a
    consecutive-BAD rating streak so the symbol is eligible for tracking again
    (via ``rating.symbol_rating_store.SymbolRatingStore.reinclude`` — Part 1 of
    the Symbol Rating subsystem). It never places an order and never bypasses
    any other risk gate; downstream buy eligibility for the symbol still runs
    through the platform's normal scoring/sizing/risk-gate pipeline on the next
    cycle. The auto-drop feature itself defaults OFF
    (``settings.SYMBOL_RATING_AUTO_DROP_ENABLED``), so this endpoint is a no-op
    in effect (though still a valid write) when auto-drop is disabled.

    404 on an empty/whitespace-only ``symbol``. 503 if the underlying store
    write fails (CONSTRAINT #6 — dead-letter at the endpoint boundary, not a
    silent 200)."""
    sym = (symbol or "").strip().upper()
    if not sym:
        raise HTTPException(status_code=404, detail="symbol is required")

    from rating.symbol_rating_store import SymbolRatingStore

    try:
        SymbolRatingStore().reinclude(sym)
    except Exception as exc:  # noqa: BLE001 - dead-letter: store write failure -> clean 503
        logger.error("pilots_api: reinclude failed for %s: %s", sym, exc)
        raise HTTPException(
            status_code=503,
            detail="Could not re-include the symbol (rating store unavailable).",
        ) from exc

    return {"symbol": sym, "reincluded": True}


@app.get("/recommendations", dependencies=[Depends(require_read_token)])
def get_recommendations(
    limit: int = Query(25, ge=1, le=200),
) -> Dict[str, Any]:
    """The platform's current BUY picks, ranked by conviction (then score).

    Reads only persisted state (the snapshot's ``signals[]``) — never calls an
    engine. Reflects the LATEST pipeline run: a symbol added to the universe
    only appears here after the next run rewrites the snapshot. Returns
    ``{"recommendations": [], "count": 0, "as_of": None, "reason": ...}`` on a
    cold start (no snapshot yet) — never 404s, never 500s (CONSTRAINT #6). Each
    numeric leaf is ``null`` when absent, never a fabricated ``0.0``
    (CONSTRAINT #4)."""
    snapshot = _load_snapshot()
    recs = symbols.list_recommendations(snapshot, limit=limit)
    as_of = snapshot.get("timestamp") if isinstance(snapshot, dict) else None
    return {
        "recommendations": recs,
        "count": len(recs),
        "as_of": as_of,
        "reason": None if recs else "No BUY-rated recommendations in the latest snapshot yet.",
    }


@app.get("/signals/radar", dependencies=[Depends(require_read_token)])
def get_signals_radar(
    limit: int = Query(10, ge=1, le=50),
) -> Dict[str, Any]:
    """"Today's Radar" — a small, ranked, explainable feed of the Top-``limit``
    symbols in the tracked universe by ``Multifactor_Composite`` today, each
    with a templated, honest one-sentence reason.

    Additive to the attribute-based Symbol Screener (``GET
    /data/symbol-search``, ``GET /data/screener``) — this is signal-based
    discovery ("what is the model currently paying attention to"), not
    attribute-based ("find me low-vol dividend names"). Zero new scoring
    logic: reads and ranks the SAME already-computed, already-persisted
    ``Multifactor_Composite`` cross-sectional z-score
    (``signals/multifactor.py::pre_compute()``) that ``GET /symbols/{ticker}``
    already exposes per-ticker — see ``pilots/radar_ranking.py`` for the pure
    ranking logic.

    Reads only persisted state (``output/state_snapshot.json``'s
    ``signals[]``, restricted to the snapshot's own ``tickers[]`` — the
    snapshot's ``signals[]`` list can carry a benchmark/proxy row, e.g. SPY,
    that is not part of the tracked universe and must never appear in this
    feed). A symbol with no computed composite this cycle is excluded
    entirely, never backfilled (CONSTRAINT #4). Never 500s (CONSTRAINT #6) —
    a cold start / malformed snapshot / a real snapshot with no symbol
    carrying a composite yet all degrade to ``{"items": [], "reason": ...}``,
    never a fabricated example row."""
    return radar_ranking.radar_feed(_load_snapshot(), limit=limit)


@app.get("/symbols/compare", dependencies=[Depends(require_read_token)])
def get_symbols_compare(
    symbols_param: str = Query(..., alias="symbols", min_length=1),
) -> Dict[str, Any]:
    """Side-by-side comparison of 2-5 operator-selected symbols from the latest
    persisted snapshot — the API counterpart of
    ``gui/panels/strategy_matrix.py::_render_symbol_comparison``.

    NOTE ordering: this route is declared BEFORE ``GET /symbols/{ticker}`` so
    ``/symbols/compare`` matches here rather than being captured as
    ``ticker="compare"`` — FastAPI matches routes in declaration order, static
    paths do not automatically win over an earlier parameterized one.

    ``symbols`` is a comma-separated ticker list (e.g. ``AAPL,MSFT,NVDA``),
    upper-cased and de-duplicated server-side (first occurrence wins). 422
    with a stable tag when the de-duplicated count falls outside
    ``[symbols.COMPARE_MIN_SYMBOLS, symbols.COMPARE_MAX_SYMBOLS]`` (2-5) — the
    frontend branches on ``error``, never the message.

    Reads only persisted state (the snapshot's ``signals[]``) — never calls an
    engine. A requested symbol absent from the snapshot (typo, or it rolled
    out of this cycle's universe) still gets a row (``found: false`` + an
    honest ``reason``) rather than failing the whole comparison — this is a
    multi-resource view, not a single-resource lookup, so it never 404s
    (CONSTRAINT #6). Every numeric leaf is ``null`` when the active snapshot
    writer didn't compute it, never a fabricated default (CONSTRAINT #4) —
    ``meta_label_composite``/``regime_multiplier`` are now persisted by BOTH
    snapshot writers (advisory and orchestrator — see
    ``pipeline/production_steps.py``'s sizing-decomposition threading), but
    this endpoint reads exactly what was persisted rather than baking in
    either writer's own fallback default, so a symbol the strategy engine
    skipped that cycle still nulls honestly. ``modules`` is the sorted
    union of every found symbol's score-component module names, for the
    frontend's grouped bar chart x-axis."""
    parsed = [s.strip().upper() for s in symbols_param.split(",")]
    deduped: List[str] = []
    seen: set = set()
    for s in parsed:
        if s and s not in seen:
            seen.add(s)
            deduped.append(s)

    if len(deduped) < symbols.COMPARE_MIN_SYMBOLS:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "too_few_symbols",
                "message": f"Select at least {symbols.COMPARE_MIN_SYMBOLS} symbols to compare.",
                "min": symbols.COMPARE_MIN_SYMBOLS,
            },
        )
    if len(deduped) > symbols.COMPARE_MAX_SYMBOLS:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "too_many_symbols",
                "message": f"Select at most {symbols.COMPARE_MAX_SYMBOLS} symbols to compare.",
                "max": symbols.COMPARE_MAX_SYMBOLS,
            },
        )

    return symbols.compare_symbols(_load_snapshot(), deduped)


@app.get("/symbols/{ticker}", dependencies=[Depends(require_read_token)])
def get_symbol_detail(ticker: str) -> Any:
    """Per-symbol detail for one ticker from the latest persisted snapshot, plus
    the reverse cross-link of which Pilots hold it and at what weight.

    Reads only persisted state — never calls an engine. Two honest 404s, checked
    in this order: cold start (no snapshot yet → ``_MISSING_SNAPSHOT_DETAIL``)
    and unknown ticker (not in the snapshot's ``signals[]`` →
    ``_UNKNOWN_SYMBOL_DETAIL``). An absent per-symbol field is ``null``, never
    ``0.0`` (CONSTRAINT #4); a non-positive price is nulled. "Held by" means the
    symbol survives a Pilot's blend into its advertised top-N. Case-insensitive
    ticker. Never 500s (CONSTRAINT #6)."""
    try:
        SymbolViewStore().record_view(ticker.upper())
    except Exception as exc:  # noqa: BLE001 — view-tracking is best-effort, never blocks the endpoint (CONSTRAINT #6)
        logger.warning("get_symbol_detail: failed to record view for %s: %s", ticker, exc)
    snapshot = _load_snapshot()
    if snapshot is None:
        raise HTTPException(status_code=404, detail=_MISSING_SNAPSHOT_DETAIL)
    detail = symbols.symbol_detail(snapshot, ticker)
    if detail is None:
        raise HTTPException(status_code=404, detail=_UNKNOWN_SYMBOL_DETAIL)
    return detail


@app.get("/symbols/{ticker}/forecast", dependencies=[Depends(require_read_token)])
def get_symbol_forecast(
    ticker: str,
    horizon: int = Query(30, ge=1, le=365),
) -> Dict[str, Any]:
    """Per-symbol forecast reliability curve + live inverse-RMSE skill weights +
    pending/completed counts, from the ``forecast_errors`` history.

    Reads persisted DB state only (no engine, no network). Returns empty
    collections + an honest ``reason`` when no forecast history exists yet — NOT
    a 404 (the symbol is valid; there's simply nothing tracked). A bin with too
    few samples has ``mean_pct_error=null``; never fabricated (CONSTRAINT #4)."""
    return forecast_skill.forecast_skill_view(ticker, horizon_days=horizon)


@app.get("/symbols/{ticker}/forecast-summary", dependencies=[Depends(require_read_token)])
def get_symbol_forecast_summary(ticker: str) -> Dict[str, Any]:
    """Forecasting rebuild F6a: one symbol's forecast ledger view for the
    Forecasts screen, per horizon (10/30/60/90): skill vs naive per model, the
    last recorded naive-gate decision plus the gate's evaluation on today's
    matured outcomes (admitted / rejected with reasons), and Monte-Carlo band
    coverage (``pilots/forecasts.py::forecast_summary``).

    Reads ``forecast_errors`` through a read-only tracker; no engine, no
    refit, no network. A symbol with no history is not a 404: empty lists and
    an honest ``reason`` (CONSTRAINT #4). Never 500s (CONSTRAINT #6). The
    single-horizon ``GET /symbols/{ticker}/forecast`` above is unchanged."""
    return forecasts_reader.forecast_summary(ticker)


@app.get("/forecasts", dependencies=[Depends(require_read_token)])
def get_forecasts() -> Dict[str, Any]:
    """Forecasting rebuild F6a: the Forecasts screen's universe table from the
    pipeline's PERSISTED forecast (``state_snapshot.json``), never a refit:
    per symbol and horizon the published forecast, its Monte-Carlo band and
    the fallback / gate-published-naive disclosures, plus what the forecast
    changed this cycle (``forecast_alignment`` points, an approximate action
    tier without them, the advisory rules it fired, whether the sell-zone top
    came from the forecast) — ``pilots/forecasts.py::forecasts_view``.

    Cold start (no snapshot) is an empty ``rows`` list with a ``reason``, not
    a 404. Forecast z (F5) is not built: ``z`` is null everywhere with a
    ``z_reason``. Never 500s (CONSTRAINT #6)."""
    return forecasts_reader.forecasts_view(_load_snapshot())


@app.get("/sector/selection", dependencies=[Depends(require_read_token)])
def get_sector_selection(
    target: str,
    n: int = Query(3, ge=1, le=5),
) -> Dict[str, Any]:
    """Semantic Related Sector Selection ranking for one target symbol:
    cosine similarity, ingestion volume, Sector Heat Factor, and the final
    ``correlation_coefficient`` per candidate sector.

    Reads persisted DB state only (``sector_correlations``, written by
    ``sector_selection_engine.py`` — no live engine call, no network).
    ``n`` (1-5) re-derives ``selected`` from the already-persisted rank
    ordering — it does NOT re-run similarity or heat computation, so
    dragging the UI's N slider is a cheap read, not a recompute. Returns
    empty ``rows`` + an honest ``reason`` when nothing has been computed
    for this symbol yet — NOT a 404 (the symbol may simply not have run
    through the engine yet). Every numeric field is ``null`` wherever the
    engine recorded it as degraded/unavailable (CONSTRAINT #4)."""
    return sector_selection.sector_selection_view(target, n=n)


@app.get("/symbols/{ticker}/rolling-beta", dependencies=[Depends(require_read_token)])
def get_symbol_rolling_beta(
    ticker: str,
    window: int = Query(60, ge=5, le=252),
) -> Dict[str, Any]:
    """Time-varying beta vs SPY for one ticker (rolling covariance/variance),
    distinct from the single point-in-time static ``Beta`` column elsewhere in
    the platform.

    Computed on demand from ``HistoricalStore``-cached daily bars (see
    ``pilots/rolling_beta.py`` for the full contract) — never imports
    ``processing_engine``. Returns an empty ``series`` + an honest ``reason``
    (not a 404 — the symbol is valid, there's simply not enough cached history
    yet) when bars for the symbol or SPY aren't cached, or the date-aligned
    overlap is shorter than ``window`` trading days. Never 500s (CONSTRAINT #6)."""
    return rolling_beta.rolling_beta_view(ticker, window=window)


@app.get("/portfolio", dependencies=[Depends(require_read_token)])
def get_portfolio() -> Any:
    """Serialize the latest account snapshot (DB-first, read-only, no
    Robinhood login) plus ``is_stale`` / ``age_hours``.

    404s honestly when no account snapshot has ever been stored. Dead-letter
    resilient: a cold/unavailable DB degrades to the same 404, never a 500."""
    try:
        store = HistoricalStore(readonly=True)
        snap = store.latest_account_snapshot()
    except Exception as exc:  # noqa: BLE001 - dead-letter: cold DB -> honest 404
        logger.warning("pilots_api: latest_account_snapshot failed: %s", exc)
        snap = None
    if snap is None:
        return JSONResponse(status_code=404, content={"detail": _MISSING_PORTFOLIO_DETAIL})
    try:
        return _serialize_portfolio(snap)
    except Exception as exc:  # noqa: BLE001 - defensive: malformed snapshot -> 404
        logger.warning("pilots_api: portfolio serialization failed: %s", exc)
        return JSONResponse(status_code=404, content={"detail": _MISSING_PORTFOLIO_DETAIL})


@app.get("/portfolio/equity-curve", dependencies=[Depends(require_read_token)])
def get_equity_curve(
    range: str = Query("1Y"),  # noqa: A002 - matches the ?range= query param name
) -> Dict[str, Any]:
    """Account equity curve from stored snapshots, oldest→newest.

    Returns the ``{range, curve, buying_power_curve}`` envelope the PWA
    expects (client.ts ``getEquityCurve`` / ``CurvePoint``), mapping each
    stored snapshot to ``{date: <fetched_at ISO date>, value: <total_equity>}``
    (and, in parallel, ``<buying_power>`` for ``buying_power_curve`` — the
    webapp Analytics tab's buying-power overlay toggle, G14). Both are an
    empty list — never fabricated — when nothing has been stored yet or the DB
    is cold (CONSTRAINT #4); either series independently drops a point whose
    own value is missing/non-finite rather than dropping the whole date, so a
    gap in ONE series never truncates the other. An unknown ``range`` is
    treated leniently as "all history"."""
    since: Optional[datetime] = None
    days = _RANGE_DAYS.get(range)
    if days:
        since = datetime.now(timezone.utc) - timedelta(days=days)
    try:
        store = HistoricalStore(readonly=True)
        df = store.account_snapshot_history(since=since)
    except Exception as exc:  # noqa: BLE001 - dead-letter: cold DB -> empty curve
        logger.warning("pilots_api: account_snapshot_history failed: %s", exc)
        return {"range": range, "curve": [], "buying_power_curve": []}
    if df is None or df.empty:
        return {"range": range, "curve": [], "buying_power_curve": []}
    # account_snapshot_history is ordered ascending by fetched_at, so records are
    # already oldest→newest. Normalize fetched_at to an ISO date (YYYY-MM-DD) to
    # match CurvePoint's "ISO date" semantics.
    df = df.copy()
    df["fetched_at"] = df["fetched_at"].astype(str).str[:10]

    def _point_series(column: str) -> List[Dict[str, Any]]:
        points: List[Dict[str, Any]] = []
        for row in df.to_dict(orient="records"):
            raw = row.get(column)
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if value != value:  # NaN guard — skip rather than fabricate a point
                continue
            points.append({"date": row.get("fetched_at"), "value": value})
        return points

    return {
        "range": range,
        "curve": _point_series("total_equity"),
        "buying_power_curve": _point_series("buying_power"),
    }


@app.get("/portfolio/realized", dependencies=[Depends(require_read_token)])
def get_realized_performance() -> Dict[str, Any]:
    """Realized broker P&L (win rate / profit factor / realized P&L / holding
    stats) reconstructed by PURE FIFO lot-matching of the Robinhood filled-order
    history — the account's TRUE realized performance, distinct from any internal
    paper P&L.

    Cache-only: reads the warm ``cache/robinhood_orders.json`` and NEVER triggers
    a live Robinhood login on this request path. NaN summary fields (win rate /
    profit factor when there are no trades) serialize as ``null``, never a
    fabricated ``0.0`` (CONSTRAINT #4); ``available=false`` when nothing is cached
    yet. Never 500s (CONSTRAINT #6)."""
    return realized.realized_performance_view()


@app.get("/portfolio/trade-history", dependencies=[Depends(require_read_token)])
def get_trade_history(
    limit: int = 50, offset: int = 0, symbol: Optional[str] = None
) -> Dict[str, Any]:
    """Full, paginated broker closed-trade history for the dedicated Trade
    History screen — distinct from ``GET /portfolio/realized`` above, which
    is cache-only and capped at 100 trades for the Portfolio summary panel.

    Reads the DURABLE store (``data.broker_fills_store``, fed by the
    Robinhood login worker's orders ingest during a ``refresh``
    login) rather than the JSON cache, so it survives cache eviction and
    covers the operator's full ingested history. ``summary`` is computed
    over the full filtered set, not just the returned page, so paging never
    changes the reported win rate / profit factor. NaN fields serialize as
    ``null``, never a fabricated ``0.0`` (CONSTRAINT #4); ``available=false``
    when nothing has been ingested yet. Never 500s (CONSTRAINT #6)."""
    return trade_history.trade_history_view(limit=limit, offset=offset, symbol=symbol)


# Bounds a pathologically large book's bars-fetch fanout for the correlation-
# cluster section below. 40 comfortably covers any realistic retail portfolio;
# symbols beyond this are simply not included in clustering (never fabricated).
_ATTRIBUTION_MAX_SYMBOLS = 40


def _held_market_values(account_snap: Any) -> Dict[str, float]:
    """``{symbol: market_value}`` for every position with quantity > 0.

    A non-positive or unparseable ``market_value`` is preserved as ``NaN``
    (never coerced to a fabricated ``0.0``) so ``pilots.attribution`` can
    honestly exclude it from weighting rather than silently zero-weighting a
    real position (CONSTRAINT #4)."""
    if account_snap is None:
        return {}
    positions = getattr(account_snap, "positions", None) or {}
    out: Dict[str, float] = {}
    for sym, p in positions.items():
        try:
            qty = float(getattr(p, "quantity", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        try:
            mv_f = float(getattr(p, "market_value", None))
        except (TypeError, ValueError):
            mv_f = float("nan")
        out[str(sym).upper()] = mv_f
    return out


def _attribution_returns_df(symbols_list: List[str], lookback_days: int) -> Any:
    """Build a daily-returns DataFrame from ``HistoricalStore``-cached bars.

    Reuses the SAME incrementally-cached bars source the rest of the platform
    reads (``HistoricalStore.get_bars()``) rather than a fresh live yfinance
    download via ``research_engine.fetch_returns_for_clustering`` — a symbol
    whose bars are already persisted from a prior advisory/orchestrator cycle
    needs no network call at all. Per-symbol try/except (one bad symbol can't
    abort the batch); returns an empty DataFrame on total failure
    (CONSTRAINT #4 — no fabricated rows, CONSTRAINT #6 — never raises)."""
    import pandas as pd

    if not symbols_list:
        return pd.DataFrame()
    store = HistoricalStore(readonly=True)
    fetch_days = lookback_days + 15  # small buffer so pct_change() keeps `lookback_days` rows
    closes: Dict[str, Any] = {}
    for sym in symbols_list[:_ATTRIBUTION_MAX_SYMBOLS]:
        try:
            bars = store.get_bars(sym, lookback_days=fetch_days)
        except Exception as exc:  # noqa: BLE001 - dead-letter per symbol
            logger.debug("attribution: get_bars(%s) failed: %s", sym, exc)
            continue
        if bars is None or bars.empty or "Close" not in bars.columns:
            continue
        closes[sym] = bars["Close"]
    if not closes:
        return pd.DataFrame()
    prices = pd.DataFrame(closes).sort_index()
    return prices.pct_change().dropna(how="all")


@app.get("/portfolio/attribution", dependencies=[Depends(require_read_token)])
def get_portfolio_attribution(
    lookback_days: int = Query(60, ge=20, le=252),
) -> Dict[str, Any]:
    """Portfolio-level factor exposure + correlation-cluster attribution.

    Two independent, honestly-degrading sections (see ``pilots/attribution.py``
    for the full contract):

    * ``factor_exposure`` — position-size-weighted average Value/Quality/LowVol/
      Size/Composite z-score across HELD symbols matched in the latest pipeline
      snapshot (``output/state_snapshot.json`` via ``pilots.scoring.load_snapshot``).
      A held symbol absent from the snapshot contributes nothing (never
      zero-filled — CONSTRAINT #4); ``coverage`` reports how much of portfolio
      value the exposure numbers actually describe.
    * ``correlation_clusters`` — hierarchical clustering
      (``research_engine.compute_correlation_clusters``) of held symbols' daily
      returns, built from ``HistoricalStore.get_bars()`` (the same
      incrementally-cached bars source the rest of the platform uses — no
      separate live yfinance download). Empty with an honest ``reason`` when
      there are no held positions, no DB-backed price history, or clustering is
      unavailable (e.g. scipy not installed).

    Cold-start (no account snapshot, empty book, no pipeline snapshot yet)
    degrades to the honest empty shape for both sections rather than a 404 —
    this is a portfolio-level view, not a single-resource lookup
    (CONSTRAINT #6)."""
    try:
        account_snap = HistoricalStore(readonly=True).latest_account_snapshot()
    except Exception as exc:  # noqa: BLE001 - dead-letter: cold DB -> empty book
        logger.warning("pilots_api: attribution account snapshot read failed: %s", exc)
        account_snap = None

    held_market_values = _held_market_values(account_snap)

    pipeline_snap = _load_snapshot()
    factor_exposure = attribution.portfolio_factor_exposure(pipeline_snap, held_market_values)

    try:
        returns_df = _attribution_returns_df(sorted(held_market_values), lookback_days)
    except Exception as exc:  # noqa: BLE001 - dead-letter: never crash the endpoint
        logger.warning("pilots_api: attribution returns fetch failed: %s", exc)
        returns_df = None

    correlation_clusters = attribution.portfolio_correlation_clusters(
        returns_df,
        held_market_values,
        distance_threshold=settings.CORRELATION_CLUSTER_THRESHOLD,
    )
    correlation_clusters["lookback_days"] = lookback_days

    return {
        "as_of": factor_exposure.get("as_of"),
        "factor_exposure": factor_exposure,
        "correlation_clusters": correlation_clusters,
    }


@app.post(
    "/portfolio/attribution/brinson-fachler",
    dependencies=[Depends(require_read_token)],
)
def post_brinson_fachler_attribution(body: BrinsonFachlerRequest) -> Dict[str, Any]:
    """Manual-input Brinson-Fachler sector attribution calculator.

    STATELESS — nothing is persisted; this is the POST-with-a-body analogue
    of the read-only ``GET /portfolio/attribution`` above, not a write, hence
    the fail-open ``require_read_token`` guard rather than the command token.

    Distinct from ``GET /portfolio/attribution``'s ``factor_exposure`` /
    ``correlation_clusters`` sections (which are auto-derived from real
    holdings + the pipeline snapshot): this endpoint's sector-level
    portfolio/benchmark weight+return matrix is entirely OPERATOR-SUPPLIED —
    point-in-time sector-level benchmark returns aren't available anywhere in
    this platform, so there is no honest way to auto-derive this. Mirrors the
    legacy Streamlit Command Center's interactive
    ``gui/panels/report_viewer.py::_render_brinson_fachler_section`` calculator.

    Delegates to ``pilots.brinson.compute_brinson_fachler`` (see that module's
    docstring for the wire-format-percent -> engine-format-fraction conversion
    and the one documented residual-risk case: a request whose rows pass this
    endpoint's own pre-validation but still trip an internal exception in
    ``EvaluationEngine._calculate_brinson_fachler_compat`` gets that engine's
    pre-existing all-zero fallback shape back, not a 500 — this endpoint does
    not attempt to distinguish that case from a genuine all-zero result).

    422 (not 500) on a structurally unusable matrix (e.g. every row has a
    blank sector name) — the request body schema itself already rejects an
    empty ``rows`` list."""
    rows = [r.model_dump() for r in body.rows]
    try:
        result = brinson.compute_brinson_fachler(rows)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=redact_line(str(exc))) from exc
    result["validation_warnings"] = brinson.validate_brinson_fachler_rows(rows)
    return result


@app.get("/observability/summary", dependencies=[Depends(require_read_token)])
def get_observability_summary(
    range: str = Query("1Y"),  # noqa: A002 - matches the ?range= query param name
    horizon: int = Query(30, ge=1, le=365),
) -> Dict[str, Any]:
    """Composite Mission-Control summary — the PWA's port of the retired
    Streamlit Command Center's Observability tab (now FOURTEEN sections):
    portfolio risk metrics (Sharpe/Calmar/MaxDD/MaxDD-duration/CAGR), the
    live portfolio heat (aggregate adverse open P&L vs. total equity, against
    ``MAX_PORTFOLIO_HEAT``), the account equity curve + drawdown, the current
    macro-regime overlay, the portfolio-wide forecast-skill reliability curve
    + weights, the **per-symbol forecast-skill breakdown**
    (``forecast_skill_by_symbol`` — pending/completed counts and inverse-RMSE
    weights per symbol at the requested horizon, via a bulk SQL aggregate
    over ``forecast_errors`` rather than the legacy panel's N-symbols
    per-cell-round-trip loop; see ``pilots/observability.py
    ::forecast_skill_by_symbol_summary``), the last ~100 risk-gate block-log
    entries, the merged kill-switch + risk-gate-block circuit-breaker
    dashboard — severity-classified, 24h-deduped trips with
    threshold/observed values and a counts-by-severity KPI strip, ported from
    ``gui/panels/gravity_audit.py::_render_circuit_breaker_dashboard`` via
    ``shared.circuit_breakers`` (see ``pilots/observability.py
    ::circuit_breaker_summary`` — no new endpoint, this rides the existing
    composite), host/process **system telemetry** (CPU/memory/disk
    %, load average, process RSS/CPU%/threads) via ``shared.observability_telemetry
    .collect_system_telemetry`` (see ``pilots/observability.py
    ::system_telemetry_summary`` — also rides the existing composite, since
    it's a cheap, scalar-only, point-in-time sample), the per-symbol **data
    latency heatmap** (``latency_heatmap`` — quote fetch-to-ingestion latency,
    recorded automatically by ``market_data_latency.py``'s in-process ring
    buffer on every real ``CompositeProvider.get_latest_quote`` fetch, gated
    behind ``MARKET_DATA_LATENCY_TRACKING_ENABLED`` (default ``False``); see
    ``pilots/observability.py::latency_heatmap_summary``'s docstring for why
    this is an honest REPLACEMENT for, not a literal port of, the legacy
    panel's manual-trigger design), the durable **sizing
    cap-event audit trail** (``sizing_cap_audit``, reusing ``sizing
    .cap_audit_store.CapAuditStore`` directly), the
    CURRENT **heartbeat age** + freshness classification (``heartbeat`` —
    deliberately no trend/history; see ``pilots/observability.py
    ::heartbeat_summary``'s docstring for why the legacy Streamlit sparkline
    has no durable equivalent), and realized **strategy P&L** grouped by
    strategy (``strategy_pnl`` — the functional replacement for a legacy
    Streamlit section that is dead code against real data; see
    ``pilots/observability.py::strategy_pnl_summary``'s docstring). The
    sibling **log aggregation** section of that same legacy tab is served by
    a separate ``GET /observability/logs`` endpoint below (see that
    endpoint's docstring for why it's not folded in here).

    Composes FOURTEEN independently-degrading sections (``pilots.observability
    .observability_summary`` — see that module's docstring for the full
    per-section contract); one section's cold-start/failure never blocks the
    others, and every section carries its own honest ``reason`` when
    empty. ``range`` zooms the equity curve only (risk metrics always use the
    full history — Sharpe/CAGR need enough samples to be meaningful);
    ``horizon`` selects the forecast-skill horizon (10/30/60/90 are the
    horizons the pipeline actually forecasts, but any 1-365 is accepted
    leniently, matching ``GET /symbols/{ticker}/forecast`` — also selects the
    per-symbol forecast-skill horizon above). Never raises
    (CONSTRAINT #6); never fabricates a metric (CONSTRAINT #4).

    Adds two API-layer fields to the ``regime`` section only (mirrors ``GET
    /strategy/matrix``'s ``writable``/``note`` addition over its pure reader's
    payload): ``macro_gate_writable`` (tracks ``MACRO_GATE_WRITES_ENABLED``,
    the master switch for ``PUT /observability/macro-gate``) and
    ``macro_gate_writable_note``. The pure reader's ``regime`` dict is left
    otherwise untouched."""
    payload = observability.observability_summary(
        equity_range=range, horizon_days=horizon, snapshot=_load_snapshot(),
    )
    macro_gate_writable = bool(settings.MACRO_GATE_WRITES_ENABLED)
    payload["regime"]["macro_gate_writable"] = macro_gate_writable
    payload["regime"]["macro_gate_writable_note"] = (
        "Writes persist to .env and apply on the next daemon/pipeline launch."
        if macro_gate_writable
        else "Writes are disabled (MACRO_GATE_WRITES_ENABLED=false)."
    )
    return payload


@app.put(
    "/observability/macro-gate",
    dependencies=[
        Depends(require_command_token),
        Depends(require_macro_gate_writes_enabled),
    ],
)
def put_macro_gate(body: MacroGateUpdateRequest) -> Dict[str, Any]:
    """Write ``MACRO_REGIME_GATE_ENABLED`` to ``.env`` — the operator-controlled
    bypass for ``PreTradeRiskGate.macro_kill_switch_check`` (the recession/
    credit-event BUY veto; see ``risk_gate.py`` and CLAUDE.md). This is the
    webapp port of the Streamlit Command Center's Observability tab toggle
    (``gui/panels/observability.py`` lines 131-195), which has written this
    same key via ``shared.env_io.write_setting`` for a long time — this endpoint
    is a NEW write path onto an EXISTING GUI-writable key, gated by its own
    dedicated ``MACRO_GATE_WRITES_ENABLED`` flag (see that flag's docstring in
    ``settings.py`` for why it is not allowed to ride in on any sibling
    writes-enabled flag).

    Single-key ``.env``-ONLY write via ``shared.env_io.write_setting`` (does NOT
    patch the running ``settings`` singleton), so ``applies`` is always
    ``"next_daemon_restart"`` and the echoed ``enabled`` reflects the REQUEST
    BODY, not ``settings`` (which would return the stale pre-write value and
    read as a failed write). ``reason`` is required non-empty (fat-finger
    guard, not a security control) but is not persisted anywhere today.

    The runtime-flags store beats ``.env``, so a stored override of this key
    (e.g. from the Feature Flags editor) is rewritten too; otherwise turning
    the veto back ON here returned success while the stored ``false`` kept it
    bypassed (docs/known_issues/macro_gate_toggle_ignores_runtime_flags_override_2026_11.md).
    ``store_override_synced`` says whether a stored override was rewritten;
    when one exists but could not be, ``ok`` is ``False`` and
    ``store_conflict`` says why -- never a success that is not in force.

    Deliberately NO DANGEROUS_KEYS key-name echo (``confirm``) on this
    toggle (operator decision, 2026-11-25: keep it easy to turn off and on):
    the command token, ``MACRO_GATE_WRITES_ENABLED`` and the reason box are
    its gates."""
    env_io.write_setting("MACRO_REGIME_GATE_ENABLED", body.enabled)
    sync = _sync_macro_gate_store_override(body.enabled)
    if sync["store_conflict"]:
        note = (
            "Written to .env, but a stored runtime-flags override of this key "
            f"could not be updated ({sync['store_conflict']}). The stored value "
            "still wins until it is cleared (Settings → Feature Flags)."
        )
    elif sync["store_override_synced"]:
        note = (
            "Written to .env and to the runtime-flags store override (which beats "
            ".env); the daemon applies it at its next flags refresh."
        )
    else:
        note = (
            "Written to .env. settings is not patched in-process — this API "
            "and any already-launched pipeline still use the previous value "
            "until restarted."
        )
    return {
        "written": ["MACRO_REGIME_GATE_ENABLED"],
        "enabled": body.enabled,
        "applies": "next_daemon_restart",
        "ok": sync["store_conflict"] is None,
        "store_override_synced": sync["store_override_synced"],
        "store_conflict": sync["store_conflict"],
        "note": note,
    }


def _sync_macro_gate_store_override(enabled: bool) -> Dict[str, Any]:
    """Rewrite a stored runtime-flags override of ``MACRO_REGIME_GATE_ENABLED``
    after the ``.env`` write. Never raises (CONSTRAINT #6).

    ``{"store_override_synced": bool, "store_conflict": Optional[str]}``: no
    stored override -> ``(False, None)`` (the ``.env`` write is in force); a
    rewritten one -> ``(True, None)``; one that could not be rewritten, or a
    sync that failed outright (so whether one exists is unknown) -> a
    conflict reason, reported rather than assumed away."""
    try:
        import runtime_flags_writer  # noqa: PLC0415 - lazy, like _apply_live_overrides

        result = runtime_flags_writer.sync_override_after_env_write(
            "MACRO_REGIME_GATE_ENABLED", enabled, actor="pilots_api:macro_gate",
        )
    except Exception as exc:  # noqa: BLE001 - reported as a conflict, never raised
        logger.warning("macro gate: runtime-flags store sync failed (%s).", type(exc).__name__)
        return {
            "store_override_synced": False,
            "store_conflict": f"runtime-flags store sync failed ({type(exc).__name__}); only .env was written",
        }
    if result is None:
        return {"store_override_synced": False, "store_conflict": None}
    if not getattr(result, "ok", False):
        reason = str(getattr(result, "reason", None) or "runtime-flags store write refused")
        logger.warning("macro gate: stored override could not be updated (%s).", reason)
        return {"store_override_synced": False, "store_conflict": reason}
    if getattr(result, "applied_value", enabled) != enabled:
        return {
            "store_override_synced": True,
            "store_conflict": "a shell environment variable pins this key to a different value",
        }
    return {"store_override_synced": True, "store_conflict": None}


@app.get("/observability/logs", dependencies=[Depends(require_read_token)])
def get_observability_logs(limit: int = Query(300, ge=1, le=1000)) -> Dict[str, Any]:
    """Bounded, parsed tail of ``logs/investyo.log`` — the PWA's port of the
    retired Streamlit Command Center's Observability tab log-aggregation
    section (``gui/panels/observability.py::_render_observability_error_log``).

    Kept as its OWN endpoint rather than a new key on ``GET
    /observability/summary``: unlike that composite's other (cheap,
    scalar-only) sections, a log tail is a meaningfully heavier payload and is
    naturally an on-demand view (e.g. an expandable "Logs" section), not
    something needed on every Mission Control page load.

    ``limit`` bounds how many of the most recent PARSED entries are returned
    (1-1000, default 300) — the backend always reads the same last-1000-line
    tail of the log file first (matching the legacy panel's own
    ``read_log_tail(..., max_lines=1000)``), so ``tally``/``total_lines``/
    ``systemic_count``/``symbol_specific_count`` reflect that full read
    regardless of ``limit``, which only trims the ``entries`` list actually
    shipped. There is deliberately no server-side level/substring filter
    query param — the frontend filters the returned ``entries`` client-side,
    mirroring the legacy Streamlit panel's own UX (a ``st.selectbox``/
    ``st.text_input`` re-filters an already-fetched list on every rerun
    rather than re-querying per keystroke).

    See ``pilots/observability.py::log_aggregation`` for the full contract,
    including the deliberate scope-narrowing vs. the legacy panel (counts,
    not a per-symbol message drilldown). Returns the honest empty shape
    (zeroed tally, empty ``entries``, a ``reason``) when the log file doesn't
    exist yet. Never raises (CONSTRAINT #6)."""
    return observability.log_aggregation(limit=limit)


@app.get("/alerts", dependencies=[Depends(require_read_token)])
def get_alerts(limit: int = Query(50, ge=1, le=500)) -> Dict[str, Any]:
    """Newest-first tail of the structured alert feed (``observability/alerts.py``
    file channel, JSONL at ``settings.ALERT_FILE_PATH``).

    Returns ``{entries, reason}``. Honest empty ``entries`` + a ``reason`` when
    ``ALERT_FILE_PATH`` is unset or the file does not exist yet — never a
    fabricated alert (CONSTRAINT #4). Never 500s (CONSTRAINT #6)."""
    return alerts_feed.alerts_feed(limit=limit)


@app.get("/models", dependencies=[Depends(require_read_token)])
def get_models() -> List[Dict[str, Any]]:
    """The ML model registry (``ml/registry.yaml``): per-model role, trained
    date, CPCV-DSR, PBO, and deployable flag — a transparency surface for the
    models behind the platform.

    ``cpcv_dsr``/``pbo`` are ``null`` for an un-validated model (CONSTRAINT #4).
    ``[]`` when the registry is missing/unreadable; never 500s (CONSTRAINT #6)."""
    return models.model_registry_rows()


@app.get("/commands", dependencies=[Depends(require_read_token)])
def get_commands() -> Dict[str, Any]:
    """The CLI command manifest powering the PWA command bar's autocomplete.

    Reads only the committed ``cli_introspect/command_manifest.json`` artifact
    (produced offline by ``scripts/build_command_manifest.py`` — this endpoint
    NEVER introspects the live argparse parsers, which would import the heavy
    engines the AST guard forbids). Returns ``{generated_at, command_count,
    dead_letters, commands, reason}`` — empty ``commands`` + an honest ``reason``
    when the manifest hasn't been generated yet (CONSTRAINT #4). Never 500s."""
    return commands_reader.command_manifest()


def _optional_float_setting(name: str) -> Optional[float]:
    """``settings.<name>`` as a finite float, or None when the field is absent/unusable."""
    v = getattr(settings, name, None)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


@app.get("/thresholds", dependencies=[Depends(require_read_token)])
def get_thresholds() -> Dict[str, Optional[float]]:
    """Live deployability-gate, position-sizing, and Agentic Trading
    thresholds, imported directly from ``validation.thresholds`` and
    ``settings`` — never re-typed as literals — so the PWA's "How this works"
    education panels can quote the SAME numbers the strategy validation
    harness and the Agentic Trading tab actually enforce, mirroring the
    live-import discipline ``gui/help_content.py`` already applies for the
    Streamlit Command Center (see that module's docstring: "Never hard-code
    numeric thresholds here").

    ``robinhood_max_notional_per_order`` and ``agentic_max_candidates`` back the Agentic Trading tab's glossary
    entries the same way the other five keys back Strategy Health / Pilots —
    see ``settings.AGENTIC_MAX_CANDIDATES``'s docstring ("never re-typed as a
    literal in the reader or the webapp").

    ``retrain_window_days`` backs the Models screen's "Needs Retrain" badge
    (webapp porting backlog rider 13b) — imported live from
    ``shared.help_content.MODEL_RETRAIN_WINDOW_DAYS`` (the same constant
    ``ml.meta_labeling.MetaLabeler.needs_retrain()`` uses), never re-typed as
    a literal, so ``Models.tsx``'s static explainer text can quote the window
    the same way it already quotes ``dsr_min``/``pbo_max``. ``GET /models``
    itself computes ``needs_retrain``/``age_days`` per-model server-side
    (``pilots/models.py``) using this same constant — this key is for display
    text only, not for the frontend to re-derive the flag itself.

    These are config constants, not persisted pipeline state — always
    available, no cold-start empty case, never 404s/500s."""
    from shared.help_content import MODEL_RETRAIN_WINDOW_DAYS

    return {
        "pbo_max": PBO_MAX,
        "dsr_min": DSR_MIN,
        "net_sharpe_min": NET_SHARPE_MIN,
        "max_drawdown_max": MAX_DRAWDOWN_MAX,
        "stress_max_drawdown": STRESS_MAX_DRAWDOWN,
        "kelly_fraction": settings.KELLY_FRACTION,
        "kelly_cap": settings.KELLY_CAP,
        "robinhood_max_notional_per_order": settings.ROBINHOOD_MAX_NOTIONAL_PER_ORDER,
        "agentic_max_candidates": float(settings.AGENTIC_MAX_CANDIDATES),
        # Discovery auto-watch limits, so the Agentic Trading help quotes them.
        "discovery_auto_watch_max_active": _optional_float_setting("DISCOVERY_AUTO_WATCH_MAX_ACTIVE"),
        "discovery_auto_watch_sell_days": _optional_float_setting("DISCOVERY_AUTO_WATCH_SELL_DAYS"),
        "retrain_window_days": float(MODEL_RETRAIN_WINDOW_DAYS),
        # Forecasting rebuild F6a: the F3 naive gate's live settings, so the
        # Forecasts screen's help text quotes them instead of literals.
        "forecast_gate_min_improvement": float(settings.FORECAST_NAIVE_GATE_MIN_IMPROVEMENT),
        "forecast_gate_min_obs": float(settings.FORECAST_NAIVE_GATE_MIN_OBS),
        "forecast_gate_max_p": float(settings.FORECAST_NAIVE_GATE_MAX_P_VALUE),
        # Dynamic signal weights: the engine's live settings (so the panel's help
        # text quotes them, never a literal). None until the engine's settings
        # exist on this checkout - honest "unavailable", never a guessed default.
        "dynamic_weights_min_multiplier": _optional_float_setting("DYNAMIC_SIGNAL_WEIGHTS_MIN_MULTIPLIER"),
        "dynamic_weights_ic_horizon_days": _optional_float_setting("DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS"),
        "dynamic_weights_ic_window_days": _optional_float_setting("DYNAMIC_SIGNAL_WEIGHTS_IC_WINDOW_DAYS"),
        # Extended-hours paper fills and the paper account / sleeve budgets, live
        # from settings (finite or null), so help text never re-types them.
        "paper_ext_max_spread_bps": _optional_float_setting("PAPER_EXT_MAX_SPREAD_BPS"),
        "paper_ext_limit_buffer_bps": _optional_float_setting("PAPER_EXT_LIMIT_BUFFER_BPS"),
        "paper_ext_max_quote_age_seconds": _optional_float_setting("PAPER_EXT_MAX_QUOTE_AGE_SECONDS"),
        "paper_ext_exit_limit_buffer_bps": _optional_float_setting("PAPER_EXT_EXIT_LIMIT_BUFFER_BPS"),
        "fmp_paper_starting_cash": _optional_float_setting("FMP_PAPER_STARTING_CASH"),
        "forward_test_sleeve_cash": _optional_float_setting("FORWARD_TEST_SLEEVE_CASH"),
        "module_sleeve_cash": _optional_float_setting("MODULE_SLEEVE_CASH"),
        "rule_arm_sleeve_cash": _optional_float_setting("RULE_ARM_SLEEVE_CASH"),
    }


@app.get("/execution-queue", dependencies=[Depends(require_read_token)])
def get_execution_queue(
    action: Optional[str] = None,
    follow_type: Optional[str] = None,
    status_filter: Optional[str] = None,
    min_conviction: Optional[float] = 0.0,
) -> Dict[str, Any]:
    """The gated, dry-run Robinhood order queue (``output/execution_queue.json``)
    — READ ONLY. This endpoint never contacts the Robinhood MCP and never
    places an order: per ``execution/queue_builder.py``'s module contract, a
    live Claude Code agent session is the ONLY actor that ever calls the MCP
    ``place_equity_order`` tool, so there is nothing for this API to trigger.

    Supports optional query filters: ``action`` (BUY/SELL), ``follow_type``,
    ``status_filter`` (Blocked/Ready), and ``min_conviction``.

    ``follow_type`` is the REAL per-intent attribution derived from
    ``QueuedIntent.strategy`` (``execution/queue_builder.py``'s ``"strategy"``
    key) — never guessed from ``rationale`` free text (CONSTRAINT #4). It is
    one of: ``"advisory"`` (the base advisory engine), ``"composed"`` (netted
    across more than one follow), or a real followed Pilot's ``pilot_id``
    (parsed off the ``"Follow:<pilot_id>"`` label). ``available_follow_types``
    lists every distinct value present in the UNFILTERED queue so the caller
    can build a filter control without hardcoding pilot names.

    Returns ``{generated_at, mode, kill_switch_active, max_notional_per_order,
    n_intents, n_placeable, stale, age_seconds, intents, available_follow_types,
    reason}`` — empty ``intents`` + an honest ``reason`` when no queue has been
    written yet (CONSTRAINT #4). ``n_intents``/``n_placeable`` reflect the
    FILTERED result set (matching what ``intents`` actually contains), not the
    raw snapshot totals. Never 500s."""
    snapshot = execution_panel.read_execution_queue()
    if snapshot is None:
        # No queue file: report the live kill switch and the configured mode /
        # cap rather than a hard-coded "inactive / off / $0" (CONSTRAINT #4) --
        # the switch can be on with no queue written (e.g. after
        # /automation/pause). An unreadable switch reads as active (fail closed,
        # as queue_builder does). docs/known_issues/
        # execution_queue_empty_branch_fabricated_state_2026_11.md
        try:
            ks_active = bool(GlobalKillSwitch().is_active())
        except Exception as exc:  # noqa: BLE001 - display only; fail closed
            logger.warning("execution-queue: kill-switch read failed (%s); reporting active.", type(exc).__name__)
            ks_active = True
        return {
            "generated_at": None,
            "mode": str(settings.ROBINHOOD_EXECUTION_MODE),
            "kill_switch_active": ks_active,
            "max_notional_per_order": float(settings.ROBINHOOD_MAX_NOTIONAL_PER_ORDER),
            "n_intents": 0,
            "n_placeable": 0,
            "stale": False,
            "age_seconds": None,
            "intents": [],
            "available_follow_types": [],
            "reason": (
                "No execution queue yet — ROBINHOOD_EXECUTION_MODE may be 'off', "
                "or the pipeline hasn't run since it was enabled."
            ),
        }

    raw_intents = snapshot.intents or []
    def _attribution(i: Any) -> str:
        raw_strategy = str(getattr(i, "strategy", "") or "")
        if raw_strategy.startswith("Follow:"):
            return raw_strategy[len("Follow:") :] or "advisory"
        if raw_strategy.startswith("Composed:"):
            return "composed"
        return "advisory"

    available_follow_types = sorted({_attribution(i) for i in raw_intents})

    filtered_intents = []
    for i in raw_intents:
        i_action = (getattr(i, "action", "") or "").upper()
        i_side = (getattr(i, "side", "") or "").upper()
        i_conviction = getattr(i, "conviction", None)
        i_allow_place = bool(getattr(i, "allow_place", False))
        f_type = _attribution(i)

        if action and action.upper() != "ALL":
            if i_action != action.upper() and i_side != action.upper():
                continue

        if follow_type and follow_type != "ALL":
            if f_type.lower() != follow_type.lower():
                continue

        if status_filter and status_filter != "ALL":
            if status_filter == "Ready" and not i_allow_place:
                continue
            if status_filter == "Blocked" and i_allow_place:
                continue

        if min_conviction is not None and min_conviction > 0:
            if i_conviction is None or i_conviction < min_conviction:
                continue

        filtered_intents.append(
            {
                "symbol": i.symbol,
                "action": i.action,
                "side": i.side,
                "qty": i.qty,
                "target_notional": i.target_notional,
                "conviction": i.conviction,
                "gate_allowed": i.gate_allowed,
                "gate_reasons": i.gate_reasons,
                "allow_place": i.allow_place,
                "rationale": i.rationale,
                "client_order_id": i.client_order_id,
                "follow_type": f_type,
            }
        )

    return {
        "generated_at": snapshot.generated_at or None,
        "mode": snapshot.mode,
        "kill_switch_active": snapshot.kill_switch_active,
        "max_notional_per_order": snapshot.max_notional_per_order,
        "n_intents": len(filtered_intents),
        "n_placeable": sum(1 for fi in filtered_intents if fi["allow_place"]),
        "stale": execution_panel.is_queue_stale(snapshot),
        "age_seconds": _safe_float(execution_panel.queue_age_seconds(snapshot)),
        "intents": filtered_intents,
        "available_follow_types": available_follow_types,
        "reason": None,
    }


@app.get("/api/queue", dependencies=[Depends(require_read_token)])
def get_api_execution_queue(
    action: Optional[str] = None,
    follow_type: Optional[str] = None,
    status_filter: Optional[str] = None,
    min_conviction: Optional[float] = 0.0,
) -> Dict[str, Any]:
    """Alias route for GET /execution-queue."""
    return get_execution_queue(
        action=action,
        follow_type=follow_type,
        status_filter=status_filter,
        min_conviction=min_conviction,
    )


def _env_drift() -> Dict[str, Any]:
    """Compare the on-disk ``.env`` SIGNAL_WEIGHTS/DISABLED_SIGNAL_MODULES against
    the values the running process is actually using (``settings``). A ``.env``
    write does NOT reach the live singleton, so after a successful PUT the API +
    daemon keep serving the OLD values until restart — this surfaces that pending
    change (mirrors ``GET /automation/schedule``'s ``drift`` field). Dead-letter:
    any parse failure -> ``detected: False`` (a hand-mangled ``.env`` must never
    500). Uses ``env_io.read_raw()`` for a single ``.env`` parse shared across
    both keys, instead of one ``env_io.get_value()`` call (and thus one
    full-file re-parse) per key."""
    keys: List[str] = []
    try:
        raw_env = env_io.read_raw()
        for key, live in (
            ("SIGNAL_WEIGHTS", dict(settings.SIGNAL_WEIGHTS or {})),
            ("DISABLED_SIGNAL_MODULES", list(settings.DISABLED_SIGNAL_MODULES or [])),
        ):
            value = raw_env.get(key)
            raw = "" if value is None else str(value)
            if not raw:
                continue
            on_disk = json.loads(raw)
            if key == "DISABLED_SIGNAL_MODULES":
                if sorted(on_disk) != sorted(live):
                    keys.append(key)
            elif on_disk != live:
                keys.append(key)
    except Exception as exc:  # noqa: BLE001 — dead-letter
        logger.debug("strategy env_drift check failed: %s", exc)
        return {"detected": False, "keys": [], "note": ""}
    return {
        "detected": bool(keys),
        "keys": keys,
        "note": (
            "An .env write is pending — the API and daemon are still running the "
            "previous values. Restart to apply."
            if keys
            else ""
        ),
    }


@app.get("/strategy/dynamic-weights", dependencies=[Depends(require_read_token)])
def get_dynamic_weights() -> Dict[str, Any]:
    """The dynamic signal-weights decision block for the Strategy Matrix
    screen's "Dynamic weights" panel: mode, status and, per module, the base /
    proposed / applied weight, gate verdict, live IC and reasons.

    Read-only, fail-open tier (``require_read_token`` alone, like ``GET
    /strategy/matrix``): it only serves what the pipeline already persisted in
    ``output/state_snapshot.json`` (``pilots/dynamic_weights.py``; never imports
    ``signals`` or any heavy engine). A missing/corrupt snapshot or block returns
    ``status: "unavailable"`` with a ``reason`` — never a 500, never a
    fabricated number (unmeasured values stay ``null``)."""
    return dynamic_weights_reader.dynamic_weights(snapshot_path=_snapshot_path())


@app.get("/strategy/matrix", dependencies=[Depends(require_read_token)])
def get_strategy_matrix() -> Dict[str, Any]:
    """The signal-module weight/enablement matrix the Strategy Matrix screen
    renders — assembled from ``settings`` + the persisted
    ``output/state_snapshot.json`` (never imports ``signals`` / any heavy engine;
    see ``pilots/strategy_matrix.py``'s docstring for why).

    Each module row also carries ``version_hash``/``last_modified`` (backlog
    item #13a's Strategy Version Registry — a sha256-prefix fingerprint + mtime
    of ``signals/<name>.py``, read directly off disk; ``None`` for a module
    with no corresponding file).

    Adds three API-layer fields to the pure reader's payload: ``writable`` (tracks
    ``STRATEGY_WRITES_ENABLED``), ``note``, and ``env_drift`` (whether an ``.env``
    write is pending against the running values). Never 500s (CONSTRAINT #6)."""
    payload = strategy_matrix_reader.strategy_matrix(snapshot_path=_snapshot_path())
    writable = bool(settings.STRATEGY_WRITES_ENABLED)
    payload["writable"] = writable
    payload["note"] = (
        "Writes persist to .env and apply on the next daemon/pipeline launch."
        if writable
        else "Writes are disabled (STRATEGY_WRITES_ENABLED=false)."
    )
    payload["env_drift"] = _env_drift()
    return payload


@app.get("/strategy/report-card", dependencies=[Depends(require_read_token)])
def get_strategy_report_card() -> List[Dict[str, Any]]:
    """Performance grades and metrics for EVERY catalog Pilot's underlying
    validated strategy. Surfaces the full suite of out-of-sample metrics from
    the latest validation report."""
    return strategy_report_card.strategy_report_card_rows()


@app.get("/strategy/forward-tests", dependencies=[Depends(require_read_token)])
def get_strategy_forward_tests() -> Dict[str, Any]:
    """The paper forward-test sleeves (``execution/forward_test_sleeves.py``):
    every variant of the SPY timing strategies, paper-traded as its own sleeve
    in the main FMP paper account. One row per sleeve: ledger facts (held
    qty, closed trades, wins, realized P&L) plus the latest cycle's target
    exposure, sleeve equity, skip reason and orders. Unknown values are null
    with a reason (CONSTRAINT #4); never 500s (``pilots/forward_tests.py``)."""
    return forward_tests_reader.forward_test_rows()


@app.get("/strategy/paper-outcomes", dependencies=[Depends(require_read_token)])
def get_strategy_paper_outcomes(since: Optional[str] = None) -> Dict[str, Any]:
    """Paper-trading outcomes per strategy and per signal module
    (``pilots/paper_outcomes.py::compute_paper_outcomes``): closed/open trade
    counts, win rate, expectancy, Sharpe proxy, module sleeves vs. the random
    control, main_pipeline module attribution and forward-test rows beside their
    backtest. Until M1's read is frozen the module sleeves' figures cover only
    trips entered on or before 2026-11-27 (``m1_blinding``; already-seen data).
    ``*_pct`` and ``win_rate`` are fractions. Unmeasurable values are
    null with a reason (CONSTRAINT #4). Fail-open read tier; the helper is
    imported lazily and any failure degrades to an honest empty payload with
    ``error`` set -- never a 500 (CONSTRAINT #6)."""
    try:
        from pilots import paper_outcomes as _paper_outcomes

        # blind_m1: module-sleeve figures over trips entered by M1's cutoff only,
        # until M1's read is frozen (operator answer 5, 2026-11-27).
        return _paper_outcomes.compute_paper_outcomes(since=since, blind_m1=True)
    except Exception as exc:  # noqa: BLE001 -- ImportError included; fail open
        logger.warning("paper outcomes unavailable: %s", exc)
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "since": since,
            "min_n": None,
            "strategies": [],
            "modules": [],
            "forward_tests": [],
            "kelly_pace": None,
            "error": f"paper outcomes unavailable: {type(exc).__name__}: {exc}",
        }


# ── BE-3: experiments hub ──
@app.get("/strategy/experiments", dependencies=[Depends(require_read_token)])
def get_strategy_experiments() -> Dict[str, Any]:
    """The Experiments hub leaderboard (``pilots/experiments.py::compute_experiments``,
    contract C-5): every paper sleeve, rule-study arm (paper and shadow) and lab arm
    beside its control, plus the track-record count. The track record and the
    main_pipeline row's counts come from the readiness freeze count only; sleeve,
    shadow, rule-arm and lab numbers never feed it. ``*_pct``, ``win_rate`` and
    ``progress`` are fractions. Each source degrades on its own (``sources``).
    Fail-open read tier; lazy import; any failure is an honest empty payload with
    ``error`` set, never a 500 (CONSTRAINT #6)."""
    try:
        from pilots import experiments as _experiments

        return _experiments.compute_experiments()
    except Exception as exc:  # noqa: BLE001 -- ImportError included; fail open
        logger.warning("experiments unavailable: %s", exc)
        reason = f"experiments unavailable: {type(exc).__name__}: {exc}"
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "basis_note": None,
            "track_record": {"closed": None, "target": None, "kelly_pace": None, "reason": reason},
            "ledgers": {
                "main": {"available": False, "reason": reason},
                "lab": {"available": False, "reason": reason, "started": None, "start_date": None,
                        "arm_cash": None},
                "shadow": {"available": False, "reason": reason},
            },
            "rows": [],
            "sources": {},
            "m1": None,
            "error": reason,
        }


@app.get("/strategy/experiments/detail", dependencies=[Depends(require_read_token)])
def get_strategy_experiment_detail(sleeve_id: str = "") -> Dict[str, Any]:
    """One experiment sleeve's detail (``pilots/experiments.py::compute_experiment_detail``):
    its closed trades (strategy_id-filtered, newest 200), cumulative realized-P&L
    curves for it and its control, order / partial-fill counts, and independence
    (main_pipeline) or backtest (forward tests) figures. An unknown ``sleeve_id`` is
    ``available: false``, not a 404. Fail-open read tier; never a 500."""
    try:
        from pilots import experiments as _experiments

        return _experiments.compute_experiment_detail(sleeve_id)
    except Exception as exc:  # noqa: BLE001 -- ImportError included; fail open
        logger.warning("experiment detail unavailable: %s", exc)
        reason = f"experiment detail unavailable: {type(exc).__name__}: {exc}"
        return {
            "sleeve_id": sleeve_id, "ledger": None, "available": False, "reason": reason,
            "family": None, "control_sleeve_id": None,
            "trades": [], "equity_curve": [], "control_curve": [], "control_curve_reason": None,
            "curve_basis": None,
            "partial_fills": {"orders": None, "partial": None, "reason": reason},
            # Same six keys as pilots.experiments._impact_shell, so the
            # webapp's ExperimentDetail.impact shape holds on this path too.
            "impact": {"bps": None, "bps_median": None, "adv_participation": None,
                       "measured": None, "orders": None, "reason": reason},
            "independence": {"effective_n": None, "n": None, "reason": reason},
            "backtest": {"sharpe": None, "win_rate": None, "reason": reason},
        }


@app.get("/strategy/lab-scoreboard", dependencies=[Depends(require_read_token)])
def get_strategy_lab_scoreboard() -> Dict[str, Any]:
    """The paper lab scoreboard (``pilots/lab_scoreboard.py::compute_lab_scoreboard``): everything
    the platform is testing, in six sections (main pipeline, forward tests, module sleeves,
    rule studies, paper lab, options / agent / forecast studies), each row with what it tests, its control,
    status, closed / open counts and when it becomes readable. It re-composes the Experiments hub, the rule-study cards and the
    lab registry (no second computation) and keeps their no-peek rules: rule-study, shadow, rule-arm
    and lab rows carry counts and status only (``realized_pnl`` null with a reason; a verdict only
    from a frozen read; a lab row's ``backtest`` is one), and a module sleeve's P&L stays hidden until M1's read is frozen. Each
    section degrades on its own with a ``reason``. Fail-open read tier; lazy import; any failure is
    an honest empty payload with ``error`` set, never a 500 (CONSTRAINT #6)."""
    try:
        from pilots import lab_scoreboard as _scoreboard

        return _scoreboard.compute_lab_scoreboard()
    except Exception as exc:  # noqa: BLE001 -- ImportError included; fail open
        logger.warning("lab scoreboard unavailable: %s", exc)
        reason = f"lab scoreboard unavailable: {type(exc).__name__}: {exc}"
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "no_peek_note": None,
            "track_record": {"closed": None, "target": None, "kelly_pace": None, "reason": reason},
            "summary": {"tests": 0, "by_status": {}},
            "sections": [],
            "sources": {},
            "error": reason,
        }


# ── end BE-3: experiments hub ──


@app.get("/strategy/rule-studies", dependencies=[Depends(require_read_token)])
def get_strategy_rule_studies() -> Dict[str, Any]:
    """The pre-registered rule studies (``pilots/rule_studies.py::compute_rule_studies``):
    per study the read-only pre-registered parameters, the live control setting
    and pause state, progress toward the read point and a ``read_state``
    (``collecting`` | ``read_point_reached_unfrozen`` | ``read_pending`` |
    ``frozen`` | ``frozen_unreadable`` | ``data_unavailable``). **A GET never
    computes a result and never writes the frozen read**: results come only from
    ``OUTPUT_DIR/rule_studies/<id>_read.json``, written by
    ``scripts/rule_study_report.py``. ``queue`` / ``slots``: the rule-study
    queue in registered order and who holds the slots (read-only
    ``execution.rule_study_queue.plan``; null with ``queue_error`` on failure).
    Fail-open read tier; never a 500."""
    try:
        from pilots import rule_studies as _rule_studies

        return _rule_studies.compute_rule_studies()
    except Exception as exc:  # noqa: BLE001 -- ImportError included; fail open
        logger.warning("rule studies unavailable: %s", exc)
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "today_et": None,
            "error": f"rule studies unavailable: {type(exc).__name__}: {exc}",
            "studies": [],
            "queue": None, "slots": None, "queue_error": "rule studies unavailable",
        }


@app.get("/strategy/rule-studies/promotions", dependencies=[Depends(require_read_token)])
def get_strategy_rule_study_promotions() -> Dict[str, Any]:
    """The rule-study adoption audit (``pilots/rule_study_lab.py::compute_promotions``):
    the ``rule_study_promotions`` rows newest first, ``auto_adopt_enabled``,
    ``rollback_writes_enabled`` and the README's cumulative false-adoption bound.
    Fail-open read tier; never a 500."""
    try:
        from pilots import rule_study_lab as _lab

        return _lab.compute_promotions()
    except Exception as exc:  # noqa: BLE001 -- ImportError included; fail open
        logger.warning("rule study promotions unavailable: %s", exc)
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "error": f"rule study promotions unavailable: {type(exc).__name__}: {exc}",
            "auto_adopt_enabled": None,
            "rollback_writes_enabled": None,
            "rows": [],
            "adoptions": None,
            "cumulative_false_adoption_bound": None,
            "bound_note": None,
        }


class RuleStudyRollbackRequest(BaseModel):
    """``dry_run`` true previews the rollback (nothing written); false performs it."""

    dry_run: bool = True


@app.post(
    "/strategy/rule-studies/promotions/{promotion_id}/rollback",
    dependencies=[Depends(require_command_token), Depends(require_general_settings_writes_enabled)],
)
def post_strategy_rule_study_rollback(promotion_id: int, body: RuleStudyRollbackRequest) -> Dict[str, Any]:
    """Undo one applied rule-study adoption
    (``execution/rule_study_promotion.py::rollback``, the same path as
    ``scripts/rule_study_promotion.py --rollback``): restores the paper setting's
    previous runtime-flags override, audited, with a push alert. Refuses (``status``
    ``refused`` + ``reason``) unless the live value still equals the promoted value.
    Fail-closed command tier plus ``GENERAL_SETTINGS_WRITES_ENABLED``: it writes one
    allowlisted paper-only runtime flag, the same risk class as the ``/settings/*``
    editors, never a real-money key. ``dry_run`` defaults to true, so a bare POST
    previews. Never a 500: an unexpected failure is ``status`` ``failed``."""
    try:
        from execution import rule_study_promotion as _promo

        result = _promo.rollback(promotion_id, dry_run=bool(body.dry_run))
        out = result.as_dict()
    except Exception as exc:  # noqa: BLE001
        logger.warning("rule study rollback failed: %s", type(exc).__name__)
        out = {"study_id": f"promotion:{promotion_id}", "status": "failed",
               "reason": f"unexpected:{type(exc).__name__}", "dry_run": bool(body.dry_run)}
    out["promotion_id"] = promotion_id
    # A runtime-flags write reaches the daemon on its next wake (RUNTIME_FLAGS_REFRESH_ENABLED).
    out["applies"] = "next_daemon_cycle" if out.get("wrote") else None
    if out.get("wrote"):
        try:
            from pilots import rule_studies as _rs

            _rs.clear_cache()
        except Exception:  # noqa: BLE001
            logger.warning("rule studies cache clear failed after rollback", exc_info=True)
    return out


@app.get("/strategy/rule-studies/{study_id}/detail", dependencies=[Depends(require_read_token)])
def get_strategy_rule_study_detail(study_id: str) -> Dict[str, Any]:
    """One study's arms, entries and amendments
    (``pilots/rule_study_lab.py::compute_study_detail``). The study resolves the
    way the cards do: ``RULE_STUDIES`` plus every queued study the queue has
    activated. A registered queue entry that is not collecting (queued, due, or
    an unusable activation record) is a 200 with ``status`` ``queued``, its
    ``queue_entry`` row, its registered arms and null ``entries``. No peeking:
    before the frozen read an entry study (S3) or a sizing study (S6) shows
    only open/closed/lost counts across its arms, never which arm closed; an
    exit study (S2) or an exit-rules study (S5) withholds those counts too
    (nested stops off one entry: the counts would say which arm closed) and a
    deferral study (S4) shows only each entry's symbol and time
    (``withheld_fields``). 404 ``unknown_study`` only
    for an id that is neither registered nor queued. Fail-open read tier;
    never a 500."""
    try:
        from pilots import rule_study_lab as _lab

        payload = _lab.compute_study_detail(study_id)
    except Exception as exc:  # noqa: BLE001 -- ImportError included; fail open
        logger.warning("rule study detail unavailable: %s", exc)
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "study_id": study_id,
            "error": f"rule study detail unavailable: {type(exc).__name__}: {exc}",
            "title": None, "kind": None, "status": None, "queue_entry": None,
            "not_collecting_reason": None, "arms_unavailable_reason": None,
            "read_state": None, "per_arm_outcomes_visible": False, "withheld_reason": None,
            "withheld_fields": [], "arms": [], "entries": None, "entries_error": None,
            "amendments": None, "amendments_error": None, "doc_path": None,
            "rebased_at": None, "starts_at": None, "excluded_before_start": None,
        }
    if payload.get("error") == "unknown_study":
        raise HTTPException(
            status_code=404,
            detail={"error": "unknown_study", "message": f"No registered rule study {study_id!r}."},
        )
    return payload


_SINCE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@app.get("/strategy/entry-decisions", dependencies=[Depends(require_read_token)])
def get_strategy_entry_decisions(since: Optional[str] = None) -> Dict[str, Any]:
    """The entry-decision log report (``pilots/entry_decisions.py::compute_entry_decisions``):
    skip counts by reason, skipped vs taken forward excess returns with two-way
    clustered SEs (exploratory), the S1 gate, ``fill_freshness`` and the
    read-only ``registered_studies``. No peeking: S1's own comparison carries
    only ``withheld`` until its gate is met. Stored bars only. ``since`` is a
    ``YYYY-MM-DD`` trading-date floor (422 ``invalid_since`` otherwise).
    Fail-open read tier; never a 500."""
    if since is not None:
        ok = bool(_SINCE_DATE_RE.match(since))
        if ok:
            try:
                datetime.strptime(since, "%Y-%m-%d")
            except ValueError:
                ok = False
        if not ok:
            raise HTTPException(
                status_code=422,
                detail={"error": "invalid_since", "message": "since must be a YYYY-MM-DD date."},
            )
    try:
        from pilots import entry_decisions as _entry_decisions

        return _entry_decisions.compute_entry_decisions(since=since)
    except Exception as exc:  # noqa: BLE001 -- ImportError included; fail open
        logger.warning("entry decisions unavailable: %s", exc)
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "since": since,
            "today_et": None,
            "error": f"entry decisions unavailable: {type(exc).__name__}: {exc}",
            "label": None,
            "raw_rows": None,
            "collapsed_rows": None,
            "groups": [],
            "study": None,
            "fill_freshness": {"last_filled_at": None, "pending_rows": None,
                               "no_bars_rows": None, "filled_rows": None},
            "registered_studies": None,
        }


@app.get("/strategy/health", dependencies=[Depends(require_read_token)])
def get_strategy_health() -> List[Dict[str, Any]]:
    """Deployability-gate breakdown for EVERY catalog Pilot — a bird's-eye view
    across the whole marketplace of WHY each Pilot's underlying validated
    strategy is or isn't deployable, not just the pass/fail badge
    ``GET /pilots/{id}/performance`` already surfaces for one Pilot at a time.

    Each entry carries the actual per-gate value vs. required threshold (PBO,
    DSR, net Sharpe, Max Drawdown — thresholds read live from
    ``validation.thresholds``, never re-typed here), the aggregate
    ``stress_gate_passed`` for options-selling Pilots, and a best-effort
    run-over-run ``trend`` from the persisted validation history. A Pilot with
    no validated backtest, or whose summary file is missing/unreadable, reports
    ``deployable=None`` + empty ``gates`` + an honest ``reason`` — never a
    fabricated gate result (CONSTRAINT #4). Never 500s (CONSTRAINT #6)."""
    return strategy_health.strategy_health_rows(
        reports_dir=_reports_dir(),
        history_dir=_validation_history_dir(),
    )


@app.get("/strategy/validation-trend", dependencies=[Depends(require_read_token)])
def get_strategy_validation_trend() -> Dict[str, Any]:
    """Cross-strategy validation snapshot + run-over-run trend + macro-regime
    timeline — the CROSS-STRATEGY counterpart to ``GET /strategy/health``.

    ``GET /strategy/health`` is scoped to catalog Pilots only (one row per
    ``pilots.catalog.list_pilots()`` entry, joined on
    ``Pilot.validation_strategy_id``); a strategy validated by
    ``validation.harness`` but not yet wired to any Pilot never appears
    there. This endpoint instead reads EVERY
    ``reports/*_validation_summary.json`` on disk regardless of Pilot
    mapping — an operator's "how does candidate strategy A compare to
    candidate B right now, before I decide whether to promote either one to
    a Pilot" view. It also surfaces a macro-regime TRANSITION timeline from
    the rotated ``output/history/`` snapshots, a data domain
    ``GET /strategy/health`` never touches.

    Ports ``gui/panels/gravity_audit.py::_render_validation_stress_regime_section``
    (the legacy Safety tab's "Validation & Stress Trend" section). Each of
    the three sections (``strategies``, ``trend``, ``regime_timeline``)
    degrades independently with its own honest ``*_reason`` string when its
    underlying data doesn't exist yet — never fabricated (CONSTRAINT #4).
    Never 500s (CONSTRAINT #6)."""
    return validation_trend_reader.validation_trend_snapshot(
        reports_dir=_reports_dir(),
        history_dir=_validation_history_dir(),
    )


@app.get("/gravity/audit-status", dependencies=[Depends(require_read_token)])
def get_gravity_audit_status() -> Dict[str, Any]:
    """Read-only port of ``gui/panels/gravity_audit.py``'s two audit sections
    (retired Streamlit Command Center Safety tab): the AI Gravity audit runner
    (Claude auditor + Gemini cross-checker) and the legacy, purely structural
    Gravity Review Suite (Pandera schema conformance, lookahead-bias
    perturbation, signal-registry health, sizing/risk gates — no LLM calls
    despite the filename ``Gravity AI Review Suite.py``).

    Deliberately NO trigger endpoint for either side — a considered scope cut,
    not an oversight:

    * The AI runner (``engine.gravity_ai_runner.run_all()``) is a synchronous,
      SEQUENTIAL sweep of up to 8 steps x up to 2 providers (Claude then
      Gemini, never concurrent) — a real multi-minute, real-dollar-cost
      operation with no incremental-progress channel over a stateless
      request/response API (the source feature's live "Step n/7…" ticker is a
      Streamlit ``st.status()`` widget bound to the SAME process issuing the
      callback; it doesn't degrade to "fire and forget" without inventing new
      async-job infrastructure this API doesn't have).
    * The legacy suite is heavier still (its own code comment: up to ~10
      minutes, which is why it was already moved off a blocking
      ``subprocess.run(timeout=600)`` onto a detached-process + 3s live-tail
      pattern in the desktop GUI) — with no mobile-appropriate equivalent to
      that live tail either.

    Both surfaces read only already-persisted artifacts:
    ``output/gravity_ai_audit.json`` (via ``shared.gravity_ai_panel`` — Streamlit-
    free by design, same posture as ``shared.ai_control_center`` above) and the
    trailing JSON verdict in ``output/gravity_run.log`` (via
    ``pilots.gravity_audit.legacy_audit_status`` — see that module's docstring
    for why the log is durable across restarts, not merely Streamlit session
    state). Neither read ever constructs an LLM provider or launches a
    subprocess. Never 500s (CONSTRAINT #6); every leaf is null/honest-reason
    when unavailable, never fabricated (CONSTRAINT #4)."""
    status = gravity_ai_panel.runner_status(settings)
    report = gravity_ai_panel.load_audit_report()
    summary = gravity_ai_panel.summarise_run(report)
    ai_audit = {
        "status": status,
        "enabled": summary.enabled,
        "generated_at": summary.generated_at if summary.generated_at != "—" else None,
        "health": summary.health,
        "health_caption": gravity_ai_panel.health_caption(summary),
        "total_steps": summary.total_steps,
        "claude_passed": summary.claude_passed,
        "claude_failed": summary.claude_failed,
        "claude_skipped": summary.claude_skipped,
        "gemini_passed": summary.gemini_passed,
        "gemini_failed": summary.gemini_failed,
        "gemini_skipped": summary.gemini_skipped,
        "disagreements": summary.disagreements,
        "steps": gravity_ai_panel.step_rows(report),
    }
    return {
        "ai_audit": ai_audit,
        "legacy_audit": gravity_audit_reader.legacy_audit_status(),
    }


# ---------------------------------------------------------------------------
# Calibration & Recommendation Tracking (read: fail-open; write: fail-closed cmd)
# ---------------------------------------------------------------------------

_VALID_DECISION_ACTIONS = frozenset({"acted", "passed", "modified"})


@app.get("/calibration/summary", dependencies=[Depends(require_read_token)])
def get_calibration_summary(
    horizon: int = Query(30, ge=1, le=365),
) -> Dict[str, Any]:
    """Composite "did our actual calls work?" summary — the PWA's port of the
    retired Streamlit Report Viewer's evaluation-analytics sections (bounded to
    four): the conviction-calibration reliability diagram, the model-vs-operator
    recommendation-tracking report, the per-signal MFE/MAE points, and the
    recent operator-decision journal tail.

    Composes FOUR independently-degrading sections (``pilots.calibration
    .calibration_summary`` — see that module's docstring for the full per-section
    contract); one section's cold-start/failure never blocks the others, and
    each carries its own honest ``reason`` when empty. Deliberately EXCLUDES the
    heavier edge-by-strategy recompute (``GET /calibration/edge-by-strategy``) so
    this summary never blocks on per-trade bar fetches. ``horizon`` selects the
    recommendation-tracking look-forward window. Never raises (CONSTRAINT #6);
    never fabricates a metric (CONSTRAINT #4)."""
    return calibration.calibration_summary(horizon_days=horizon, snapshot=_load_snapshot())


@app.get("/calibration/advice-scorecard", dependencies=[Depends(require_read_token)])
def get_advice_scorecard() -> Dict[str, Any]:
    """How often past BUY / SELL / HOLD calls were right against SPY, 5, 20 and
    60 sessions on, with sample sizes and ranges (``pilots.advice_scorecard``).
    ``actions`` is null with a ``reason`` when the log can't be read. Never 500s
    (CONSTRAINT #6); an outcome that isn't due or can't be measured is counted,
    never scored (CONSTRAINT #4)."""
    return advice_scorecard.advice_scorecard_view()


@app.get("/calibration/edge-by-strategy", dependencies=[Depends(require_read_token)])
def get_edge_by_strategy() -> Dict[str, Any]:
    """MFE/MAE/Edge-Ratio recomputed per CLOSED trade and grouped by the
    ``strategy`` tag recorded at entry (``pilots.calibration.edge_by_strategy_view``).

    The heavier recompute — it fetches OHLC bars per traded symbol via
    ``HistoricalStore.get_bars`` — so it lives behind its OWN endpoint (the PWA
    lazy-loads it) rather than blocking ``GET /calibration/summary``. Honest
    empty ``rows`` + ``reason`` on cold start (no closed trades / none with
    recoverable history). Never 500s (CONSTRAINT #6); NaN aggregates → ``null``
    (CONSTRAINT #4)."""
    return calibration.edge_by_strategy_view()


@app.get("/decisions", dependencies=[Depends(require_read_token)])
def get_decisions(
    limit: int = Query(50, ge=1, le=500),
    symbol: Optional[str] = Query(None),
) -> List[Dict[str, Any]]:
    """Decision Journal history, most-recent-first, optionally filtered to one
    symbol. A COLLECTION view — an empty or not-yet-created log degrades to
    ``[]``, never a 404 (CONSTRAINT #6). Distinct from ``GET /calibration/summary``'s
    bundled ``recent_decisions`` (a fixed-size portfolio-wide preview): this is
    the standalone, paginated, symbol-filterable read a symbol detail page
    needs. ``shared.decision_log.read_decisions`` already tolerates a missing
    file / corrupt lines internally; the ``try/except`` here is a second
    dead-letter layer for an unexpected read failure (e.g. a permissions
    error)."""
    from shared.decision_log import read_decisions

    try:
        entries = read_decisions(_decision_log_path())
    except Exception as exc:  # noqa: BLE001 - dead-letter: unreadable log -> empty
        logger.warning("pilots_api: read_decisions failed: %s", exc)
        return []

    if symbol:
        sym_upper = symbol.strip().upper()
        entries = [e for e in entries if e.symbol.upper() == sym_upper]

    entries.sort(key=lambda e: e.timestamp, reverse=True)
    return [
        {
            "symbol": e.symbol,
            "action_taken": e.action_taken,
            "signal_action": e.signal_action,
            "conviction": e.conviction,
            "notes": e.notes,
            "timestamp": e.timestamp,
            "signal_ts": e.signal_ts,
            "trade_id": e.trade_id,
        }
        for e in entries[:limit]
    ]


@app.post("/decisions", dependencies=[Depends(require_command_token)])
def create_decision(body: DecisionCreateRequest) -> Dict[str, Any]:
    """Append one operator decision to the journal (``output/decision_log.jsonl``).

    Fail-closed ``require_command_token`` ALONE — deliberately NO dedicated
    master-switch flag: appending a local operator note carries no order/money/
    config risk, so it matches ``POST /automation/pause``'s risk tier, not the
    ``require_*_writes_enabled`` tier reserved for materially riskier writes
    (see the pilots-endpoint auth taxonomy).

    ``action_taken`` MUST be one of ``{acted, passed, modified}`` (422 with a
    stable ``invalid_action`` tag otherwise). For an ``"acted"`` decision, the
    entry is best-effort linked to the nearest ``TransactionsStore`` trade within
    24h (READ-ONLY store) — ``trade_id`` is ``null`` when no match exists (never
    fabricated — CONSTRAINT #4). Returns the created entry incl. the resolved
    ``trade_id`` + a ``trade_linked`` convenience flag."""
    action = body.action_taken.strip().lower()
    if action not in _VALID_DECISION_ACTIONS:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_action",
                "allowed": sorted(_VALID_DECISION_ACTIONS),
            },
        )

    from shared.decision_log import log_decision
    from transactions_store import TransactionsStore

    # READ-ONLY store — used only to link an "acted" decision to an existing
    # trade via join_to_store; never written to here (CONSTRAINT #4).
    store: Any = None
    try:
        store = TransactionsStore(readonly=True)
    except Exception as exc:  # noqa: BLE001 — dead-letter: no store -> no trade link
        logger.warning("create_decision: TransactionsStore unavailable: %s", exc)
        store = None

    entry = log_decision(
        symbol=body.symbol,
        action_taken=action,  # type: ignore[arg-type]  — validated above
        signal_action=body.signal_action,
        conviction=body.conviction,
        notes=body.notes.strip(),
        signal_ts=body.signal_ts,
        transactions_store=store,
        log_path=_decision_log_path(),
    )

    return {
        "symbol": entry.symbol,
        "action_taken": entry.action_taken,
        "signal_action": entry.signal_action,
        "conviction": entry.conviction,
        "notes": entry.notes,
        "timestamp": entry.timestamp,
        "signal_ts": entry.signal_ts,
        "trade_id": entry.trade_id,
        "trade_linked": entry.trade_id is not None,
    }


# ---------------------------------------------------------------------------
# Agentic Trading tab — composite status + scan-based discovery (read + gated write)
# ---------------------------------------------------------------------------


@app.get("/agentic/status", dependencies=[Depends(require_read_token)])
def get_agentic_status() -> Dict[str, Any]:
    """Composite "what is the agent doing" answer for the Agentic Trading tab.

    Composes THREE already-imported, dependency-light sources exactly like
    ``GET /automation/status`` does (no monolithic ``pilots/*.py`` helper
    needed — each piece already has one): ``shared.robinhood_execution_panel``
    for the gated execution queue, ``execution.kill_switch.GlobalKillSwitch``
    for the kill switch, and ``pilots.agentic.agent_loop_status`` (the one
    piece with no existing reader) for the advisory-loop agent's persisted
    cadence state. (The ``follows`` block went with Follow-a-Pilot, 2026-09,
    step 4c.)

    ``daemon_queue_mode`` is THIS API process's
    ``settings.DAEMON_AGENTIC_QUEUE_MODE`` (``off``/``shadow``/``primary``); a
    running daemon may hold a different value, so it is a hint, not the
    daemon's live state. It is not ``mode``/``queue.mode`` (those come from
    the queue file).

    Never raises, never 500s (CONSTRAINT #6) — every sub-read already degrades
    to an honest empty/``None`` shape on its own failure."""
    queue = execution_panel.read_execution_queue()
    if queue is None:
        queue_summary: Dict[str, Any] = {
            "mode": "off",
            "generated_at": None,
            "n_intents": 0,
            "n_placeable": 0,
            "stale": False,
            "age_seconds": None,
        }
    else:
        queue_summary = {
            "mode": queue.mode,
            "generated_at": queue.generated_at or None,
            "n_intents": queue.n_intents,
            "n_placeable": queue.n_placeable,
            "stale": execution_panel.is_queue_stale(queue),
            "age_seconds": _safe_float(execution_panel.queue_age_seconds(queue)),
        }

    ks = GlobalKillSwitch()
    ks_active = ks.is_active()

    return {
        "mode": queue_summary["mode"],
        "advisory_only": settings.ADVISORY_ONLY,
        "kill_switch": {
            "active": ks_active,
            "reason": ks.reason() if ks_active else None,
        },
        "queue": queue_summary,
        "agent_loop": agentic.agent_loop_status(),
        # This API process's settings.DAEMON_AGENTIC_QUEUE_MODE (off|shadow|
        # primary) -- a running daemon may have a different value (it re-reads
        # the runtime flags store on its own schedule). Distinct from ``mode``
        # / ``queue.mode``, which come from the queue file itself.
        "daemon_queue_mode": settings.DAEMON_AGENTIC_QUEUE_MODE,
    }


@app.get("/readiness", dependencies=[Depends(require_read_token)])
def get_readiness() -> Dict[str, Any]:
    """Feature-freeze progress and the paper-trading go-live gate — READ ONLY.

    Returns ``{generated_at, freeze, track_record}`` from
    ``pilots.readiness.readiness``. ``freeze`` is
    ``scripts/feature_freeze_status.py::collect_status`` (the CLI's own entry
    point: same count, same ``EXCLUDED_TRADES``, a read-only store, stored
    closes, no network); ``track_record`` is the 90-day gate only
    (``compute_gate_status``). Each block is ``{"available": false, "reason"}``
    when it cannot be measured — a missing ``paper_closed_trades`` table is
    unavailable, never ``0`` trades (CONSTRAINT #4) — and degrades
    independently of the other. Lazily imported so a broken helper degrades
    this route instead of the API's import.

    Never raises, never 500s (CONSTRAINT #6)."""
    try:
        from pilots import readiness as readiness_reader

        return readiness_reader.cached_readiness()
    except Exception as exc:  # noqa: BLE001
        logger.warning("GET /readiness failed: %s", exc)
        reason = f"readiness unavailable ({type(exc).__name__}: {exc})"
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "freeze": {"available": False, "reason": reason},
            "track_record": {"available": False, "reason": reason},
        }


@app.get("/risk/var-es", dependencies=[Depends(require_read_token)])
def get_risk_var_es(
    confidence: float = Query(0.95, gt=0.5, le=0.999),
    lookback: int = Query(252, ge=60, le=1260),
) -> Dict[str, Any]:
    """One-day historical VaR / Expected Shortfall per held position and for
    the weighted portfolio — READ ONLY.

    ``pilots.var_es.var_es_view``: the math is ``validation.var_es`` (shared
    with the MCP tool ``get_var_es_metrics``); positions come from the latest
    stored account snapshot (``positions_source``/``as_of``); bars come from
    ``HistoricalStore(readonly=True)`` with no network top-up. ``lookback`` is
    trailing daily returns. A position without enough stored history is in
    ``unavailable`` with a reason and left out of the portfolio, never
    zero-filled. Cached in-process for 300 s (``cached``). 422 outside the
    bounds; never 500s (CONSTRAINT #6)."""
    try:
        from pilots import var_es as var_es_reader

        return var_es_reader.var_es_view(confidence=confidence, lookback=lookback)
    except Exception as exc:  # noqa: BLE001
        logger.warning("GET /risk/var-es failed: %s", exc)
        return {
            "available": False,
            "reason": f"VaR/ES unavailable ({type(exc).__name__}: {exc})",
            "method": "historical",
            "confidence": confidence,
            "lookback": lookback,
            "positions_source": "robinhood_account_snapshot",
            "as_of": None,
            "snapshot_age_hours": None,
            "computed_at": datetime.now(timezone.utc).isoformat(),
            "cached": False,
            "portfolio": None,
            "positions": [],
            "unavailable": [],
        }


# ── BE-4: diagnostics bench ──
@app.get("/diagnostics", dependencies=[Depends(require_read_token)])
def get_diagnostics_index() -> Dict[str, Any]:
    """The Diagnostics bench's static registry: ``{"items": [{id, group, title,
    question, source}]}`` (``shared/research_diagnostics.py``). Read-only,
    fail-open tier. Never 500s: an import failure returns ``items: []`` with a
    ``reason``."""
    try:
        from shared import research_diagnostics

        return research_diagnostics.list_diagnostics()
    except Exception as exc:  # noqa: BLE001
        logger.warning("GET /diagnostics failed: %s", exc)
        return {"items": [], "reason": f"Diagnostics unavailable ({type(exc).__name__}: {exc})"}


@app.get("/diagnostics/{diag_id}", dependencies=[Depends(require_read_token)])
def get_diagnostic_card(diag_id: str) -> Dict[str, Any]:
    """One diagnostic card in the uniform envelope (``id, group, title,
    question, source, available, reason, cached, computed_at, sample,
    headline, how_to_produce, detail``) -- ``shared.research_diagnostics``.
    Computed cards run on read-only stores and are cached 300 s when
    available; artifact cards read ``OUTPUT_DIR/diagnostics/*.json`` and say
    how to produce a missing one. Unknown id -> 404 ``{"detail": "unknown
    diagnostic"}``. Never 500s (CONSTRAINT #6)."""
    try:
        from shared import research_diagnostics as rd
    except Exception as exc:  # noqa: BLE001
        logger.warning("GET /diagnostics/%s: import failed: %s", diag_id, exc)
        return {
            "id": diag_id, "group": None, "title": None, "question": None, "source": None,
            "available": False, "reason": f"Diagnostics unavailable ({type(exc).__name__}: {exc})",
            "cached": False, "computed_at": None,
            "sample": {"n": None, "n_effective": None, "note": None},
            "headline": [], "how_to_produce": None, "detail": None,
        }
    if not rd.is_known(diag_id):
        raise HTTPException(status_code=404, detail="unknown diagnostic")
    try:
        card = rd.get_diagnostic(diag_id)
    except Exception as exc:  # noqa: BLE001 -- get_diagnostic never raises; belt and braces
        logger.warning("GET /diagnostics/%s failed: %s", diag_id, exc)
        card = None
        reason = f"Diagnostic failed ({type(exc).__name__}: {exc})"
    else:
        reason = "Diagnostic returned no payload."
    return card if card is not None else rd.unavailable_envelope(diag_id, reason)


_PIT_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_PIT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@app.get("/validation/pit-coverage", dependencies=[Depends(require_read_token)])
def get_validation_pit_coverage() -> Dict[str, Any]:
    """Point-in-time fundamentals coverage per symbol — READ ONLY (the MCP
    tool ``get_pit_coverage_report``, on a read-only store).

    ``pilots.pit_validation.pit_coverage``: ``available`` is false only when
    ``fundamentals_history`` cannot be read; an empty table is ``rows: []``
    with a ``reason``. Never 500s (CONSTRAINT #6)."""
    try:
        from pilots import pit_validation

        return pit_validation.pit_coverage()
    except Exception as exc:  # noqa: BLE001
        logger.warning("GET /validation/pit-coverage failed: %s", exc)
        return {
            "available": False,
            "reason": f"PIT coverage unavailable ({type(exc).__name__}: {exc})",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": "fundamentals_history (rows with a report_date)",
            "n_symbols": None,
            "rows_with_report_date": None,
            "rows_without_report_date": None,
            "rows": [],
        }


@app.get("/validation/pit-audit", dependencies=[Depends(require_read_token)])
def get_validation_pit_audit(
    symbol: str = Query(..., min_length=1, max_length=10),
    date: str = Query(..., min_length=10, max_length=10),
    mode: str = Query("latest", max_length=10),
) -> Dict[str, Any]:
    """PASS / FAIL / UNVERIFIABLE point-in-time audit of one cached
    fundamentals row for ``symbol`` at decision ``date`` (YYYY-MM-DD) — READ
    ONLY, offline (the MCP tool ``run_pit_audit``, on a read-only store).
    ``mode=latest`` (default) checks the newest row; ``mode=as_of`` checks the
    row that was current on ``date`` (newest row cached on or before it).

    422 on a malformed symbol, date or mode. A failure is ``UNVERIFIABLE`` with
    ``error`` set, never a PASS; never 500s (CONSTRAINT #6)."""
    sym = symbol.strip().upper()
    if not _PIT_SYMBOL_RE.match(sym):
        raise HTTPException(
            status_code=422,
            detail={"error": "invalid_symbol", "message": "symbol must be a ticker like AAPL or BRK.B"},
        )
    raw_date = date.strip()
    try:
        if not _PIT_DATE_RE.match(raw_date):
            raise ValueError(raw_date)
        decision = datetime.strptime(raw_date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail={"error": "invalid_date", "message": "date must be YYYY-MM-DD"},
        ) from None
    audit_mode = mode.strip().lower()
    if audit_mode not in ("latest", "as_of"):
        raise HTTPException(
            status_code=422,
            detail={"error": "invalid_mode", "message": "mode must be latest or as_of"},
        )
    try:
        from pilots import pit_validation

        return pit_validation.pit_audit(sym, decision.isoformat(), mode=audit_mode)
    except Exception as exc:  # noqa: BLE001
        logger.warning("GET /validation/pit-audit failed: %s", exc)
        return {
            "symbol": sym,
            "decision_date": decision.isoformat(),
            "mode": audit_mode,
            "verdict": "UNVERIFIABLE",
            "passed": False,
            "report_date": None,
            "report_date_source_key": None,
            "row_as_of": None,
            "fields_checked": [],
            "reason": f"audit could not run ({type(exc).__name__})",
            "error": str(exc),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": ("fundamentals_history row current on the decision date (offline)"
                       if audit_mode == "as_of"
                       else "newest cached fundamentals_history row (offline)"),
        }


@app.get("/agentic/holdings", dependencies=[Depends(require_read_token)])
def get_agentic_holdings() -> Dict[str, Any]:
    """The Agentic account's saved holdings
    (``OUTPUT_DIR/agentic/agentic_holdings.json``) — READ ONLY.

    ``pilots.agentic_holdings.agentic_holdings_view``: a stale file (>= 96 h)
    is still shown with ``stale: true`` and ``used_by_daemon`` saying whether
    the daemon still reads it; positions the daemon would skip are listed with
    ``evaluable: false`` and a ``skip_reason``. A missing/corrupt file is
    ``available: false`` with a reason. Never 500s (CONSTRAINT #6)."""
    try:
        from pilots import agentic_holdings as agentic_holdings_reader

        return agentic_holdings_reader.agentic_holdings_view()
    except Exception as exc:  # noqa: BLE001
        logger.warning("GET /agentic/holdings failed: %s", exc)
        return {
            "available": False,
            "reason": f"agentic holdings unavailable ({type(exc).__name__}: {exc})",
            "source": None,
            "fetched_at": None,
            "age_hours": None,
            "stale": None,
            "max_age_hours": None,
            "used_by_daemon": False,
            "n_positions": None,
            "n_evaluable": None,
            "positions": [],
        }


@app.get("/agentic/approvals", dependencies=[Depends(require_read_token)])
def get_agentic_approvals() -> Dict[str, Any]:
    """Robinhood trade approvals the agents sent to the operator's phone — READ ONLY.

    Returns ``{pending, recent, n_pending, n_unconfirmed, last_cycle, burnin,
    note}`` from ``shared.agentic_approvals.build_approvals_view``: the last
    approval state the Trader agent recorded per approval (not a live Robinhood
    read; ``note`` says so), the validated thesis when the run's validator
    accepted it (else ``null``), and the latest unattended cycle's status. A
    pending row last recorded before today (UTC) is flagged ``unconfirmed`` and
    counted in ``n_unconfirmed``, not ``n_pending``; ``last_cycle.stalled`` marks
    a cycle still ``running`` past the launcher's timeout. Nothing here can
    approve, decline or place: the operator does that in the Robinhood app.
    Never raises, never 500s (CONSTRAINT #6)."""
    return agentic_approvals.build_approvals_view()


@app.get("/agentic/discovery", dependencies=[Depends(require_read_token)])
def get_agentic_discovery() -> Dict[str, Any]:
    """Scan-discovered candidates for the Agentic Trading tab's Discovery
    section — READ ONLY. Populated by the ``agentic-discovery`` Claude Code
    skill; this API never contacts the Robinhood MCP itself (mirrors ``GET
    /execution-queue``'s module contract — see ``pilots.discovery``'s module
    docstring). Empty ``candidates`` + an honest ``reason`` when no scan has
    run yet (CONSTRAINT #4). Never 500s.

    Adds ``writable`` (tracks ``AGENTIC_DISCOVERY_ENABLED``) on top of the pure
    reader's payload — same pattern as ``GET /strategy/matrix`` — so the PWA
    knows whether to render the scan-config write form before the operator
    hits a 403 on ``PUT /agentic/scan-config``.

    ``auto_watch`` is the live state of the discovery auto-watch
    (``pilots.discovery_watchlist_sync``, ``docs/RUNBOOK.md`` §3.36), so the
    screen's wording follows the settings. ``watchlist_env_set`` means the
    ``WATCHLIST`` env var is set: ``POST /agentic/watch`` answers 409 (it still
    claims the name) while the auto-watch keeps managing the file."""
    payload = discovery_reader.discovery()
    writable = bool(settings.AGENTIC_DISCOVERY_ENABLED)
    payload["writable"] = writable
    payload["auto_watch"] = {
        "enabled": bool(settings.DISCOVERY_AUTO_WATCH_ENABLED),
        "watchlist_env_set": bool((settings.WATCHLIST or "").strip()),
        "max_active": int(settings.DISCOVERY_AUTO_WATCH_MAX_ACTIVE),
        "sell_days": int(settings.DISCOVERY_AUTO_WATCH_SELL_DAYS),
    }
    payload["note"] = (
        "Scan configs are saved immediately and take effect on the agentic-discovery "
        "skill's next run."
        if writable
        else "Scan-config writes are disabled (AGENTIC_DISCOVERY_ENABLED=false)."
    )
    return payload


@app.put(
    "/agentic/scan-config",
    dependencies=[
        Depends(require_command_token),
        Depends(require_agentic_discovery_enabled),
    ],
)
def put_agentic_scan_config(body: ScanConfigRequest) -> Dict[str, Any]:
    """Create/replace one named Robinhood broker-scan config
    (``output/scan_configs.json`` via ``pilots.scan_config_store.ScanConfigStore``
    — NOT an ``.env`` write, see ``ScanConfigRequest``'s docstring for why).

    Unlike the ``.env``-backed write endpoints, this takes effect the NEXT TIME
    the ``agentic-discovery`` skill runs a scan (there is no daemon restart
    involved), so ``applies`` is ``"next_discovery_run"``, not
    ``"next_daemon_restart"``. Echoes the STORE'S RETURNED ROW (which already
    reflects exactly what was written, including timestamps) rather than the
    raw request body."""
    row = ScanConfigStore().upsert(body.name, body.filters, enabled=body.enabled)
    return {
        "scan_config": row,
        "applies": "next_discovery_run",
        "note": (
            "Saved to output/scan_configs.json. Takes effect the next time the "
            "agentic-discovery skill runs a scan — it is not applied automatically."
        ),
    }


@app.post(
    "/agentic/watch",
    dependencies=[
        Depends(require_command_token),
        Depends(require_agentic_discovery_enabled),
    ],
)
def post_agentic_watch(body: WatchRequest) -> Dict[str, Any]:
    """Start tracking a discovered candidate: append its symbol to
    ``watchlist.txt`` so the advisory pipeline evaluates it on the next run.

    Same auth tier as ``PUT /agentic/scan-config`` — ``require_command_token`` +
    the DEDICATED ``AGENTIC_DISCOVERY_ENABLED`` master switch: this is the same
    discovery-feature risk class (deciding which symbols the agent tracks and
    feeds toward the gated order queue), the programmatic twin of the
    ``agentic-discovery`` skill's operator-confirmed step-7 "track a candidate"
    flow, so it rides the same flag rather than a new one. Places NO order and is
    NOT retroactive — ``applies`` is ``"next_pipeline_run"``.

    Tapping Watch also claims the symbol from the discovery auto-watch
    (``pilots.discovery_watchlist_sync.release``), so it is never removed
    automatically. The claim is made before the append and stands even when the
    append is refused.

    Honest-failure contract (CONSTRAINT #4): the universe builder unions the
    ``WATCHLIST`` setting with ``watchlist.txt``, so the append takes effect
    whether or not ``WATCHLIST`` is set (sw206, 2026-11: this used to answer
    409 ``watchlist_env_precedence`` whenever ``WATCHLIST`` was set, citing
    the archived ``main.py``'s precedence rule; the 409 branch below is kept
    for that exception class but the writer no longer raises it). A malformed
    symbol returns 422
    ``invalid_symbol`` (the writer rejects it, never sanitizes it). Echoes the
    writer's own result (``added`` vs ``already_present``), never a fabricated
    ``added`` list."""
    from pilots.discovery_watchlist_sync import release
    from pilots.watchlist_writer import (
        InvalidSymbolError,
        WatchlistEnvPrecedenceError,
        append_symbols,
    )

    # A name the discovery auto-watch added is the operator's from now on. Claim
    # it BEFORE the append, so a concurrent sync cannot remove it in between.
    release([body.symbol])
    try:
        result = append_symbols([body.symbol])
    except WatchlistEnvPrecedenceError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": exc.tag, "message": redact_line(str(exc))},
        )
    except InvalidSymbolError as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": exc.tag, "message": redact_line(str(exc))},
        )

    # Again: a sync may have imported the name between the claim and the append.
    release([body.symbol])

    already = bool(result.already_present) and not result.added
    return {
        "symbol": body.symbol.strip().upper(),
        "added": result.added,
        "already_present": result.already_present,
        "watchlist_file": result.watchlist_file,
        "applies": "next_pipeline_run",
        "note": (
            f"{body.symbol.strip().upper()} is already on the watchlist."
            if already
            else "Added to watchlist.txt — the pipeline will evaluate it on the "
            "next run. No order was placed."
        ),
    }


# ---------------------------------------------------------------------------
# RLHF Calibration Review Queue (rlhf_calibration_store.py) — an AI trading
# agent proposes a hypothetical PAPER trade and a human rates it 1-5 stars.
# No capital, no broker, no TransactionsStore involvement (see that module's
# docstring). Gated by require_rlhf_calibration_enabled — see that function's
# docstring for why POST /rlhf/proposals exists despite the webapp never
# calling it directly.
# ---------------------------------------------------------------------------


def _rlhf_sft_dataset_path() -> Path:
    return settings.OUTPUT_DIR / "rlhf_sft_dataset.jsonl"


def _append_sft_rows(proposals: List[Dict[str, Any]]) -> int:
    """Appends one JSONL line per proposal to the SFT training-data export
    (``settings.OUTPUT_DIR / "rlhf_sft_dataset.jsonl"``). Shared by ``POST
    /rlhf/proposals/{id}/review``'s auto-export path and ``POST
    /rlhf/export-sft``'s explicit batch path so the record shape can never
    drift between the two.

    A human's ``human_correction`` is the gold assistant label when present
    (a human explicitly rewrote what the agent should have said); the
    proposal's own ``rationale`` is the fallback otherwise. Raises on any I/O
    failure — deliberately NOT try/except'd here, unlike ``_append_block_log``
    — the two call sites need different degraded responses on failure (the
    review endpoint must still return 200; the export endpoint must report
    zero exported), so each wraps this call with its own recovery rather than
    this helper picking one for both (CONSTRAINT #6 is satisfied at the
    endpoint layer here, not this shared helper)."""
    path = _rlhf_sft_dataset_path()
    with open(path, "a", encoding="utf-8") as fh:
        for row in proposals:
            correction = (row.get("human_correction") or "").strip()
            assistant_content = correction if correction else row.get("rationale", "")
            record = {
                "messages": [
                    {"role": "system", "content": "You are a quantitative trading agent."},
                    {
                        "role": "user",
                        "content": f"Evaluate {row['symbol']} — proposed action: {row['action']}.",
                    },
                    {"role": "assistant", "content": assistant_content},
                ]
            }
            fh.write(json.dumps(record) + "\n")
    return len(proposals)


@app.get("/rlhf/summary", dependencies=[Depends(require_read_token)])
def get_rlhf_summary(limit: int = Query(50, ge=1, le=200)) -> Dict[str, Any]:
    """Pending review queue + aggregate KPIs for the RLHF Calibration Review
    Queue screen. Composes the two read-only ``pilots.rlhf_review_queue``
    views (each already dead-letter-safe — see that module's docstring) so
    this never 500s, including on a cold start (no proposals table yet) or a
    genuinely unreachable DB (CONSTRAINT #6). ``writable`` tracks
    ``RLHF_CALIBRATION_ENABLED`` so the PWA knows whether to render the
    review-submission form before the operator hits a 403."""
    queue = rlhf_review_queue.pending_queue_view(limit=limit)
    return {
        "proposals": queue["proposals"],
        "kpis": rlhf_review_queue.summary_stats_view(),
        "writable": bool(settings.RLHF_CALIBRATION_ENABLED),
        "reason": queue["reason"],
    }


@app.post(
    "/rlhf/proposals",
    dependencies=[
        Depends(require_command_token),
        Depends(require_rlhf_calibration_enabled),
    ],
)
def create_rlhf_proposal(body: RlhfProposalCreateRequest) -> Dict[str, Any]:
    """Record one hypothetical, paper-only AI trade proposal.

    When the caller omits ``price`` for a non-``HOLD`` action, best-effort
    enriches with a live quote (``data.market_data.get_provider``) — a
    ``MarketDataError`` here is advisory-only and never blocks proposal
    creation, it just leaves ``price`` unset. ``quote_source`` in the response
    tells the caller which of the three paths was taken: ``caller_supplied``
    (a price was given), ``live`` (fetched here), or ``unavailable`` (a HOLD
    needs no price, or the live fetch failed).

    ``action``/``confidence`` validation lives entirely in
    ``RlhfCalibrationStore.create_proposal`` (see ``RlhfProposalCreateRequest``'s
    docstring) — its ``ValueError`` message is inspected once here to produce
    a stable ``invalid_action`` / ``invalid_confidence`` 422 tag, since the
    store itself raises a plain ``ValueError`` rather than two distinct
    exception types."""
    price = body.price
    if price is not None:
        quote_source = "caller_supplied"
    elif body.action.strip().upper() == "HOLD":
        quote_source = "unavailable"
    else:
        try:
            quote = get_provider().get_latest_quote(body.symbol)
            price = quote.price
            quote_source = "live"
        except MarketDataError as exc:
            logger.debug(
                "create_rlhf_proposal: live quote unavailable for %s: %s", body.symbol, exc
            )
            quote_source = "unavailable"

    store = RlhfCalibrationStore()
    try:
        proposal_id = store.create_proposal(
            symbol=body.symbol,
            action=body.action,
            rationale=body.rationale,
            confidence=body.confidence,
            quantity=body.quantity,
            price=price,
            rsi=body.rsi,
            sentiment_score=body.sentiment_score,
            extra_context=body.extra_context,
        )
    except ValueError as exc:
        tag = "invalid_confidence" if "confidence" in str(exc) else "invalid_action"
        raise HTTPException(status_code=422, detail=tag)

    row = store.get_by_id(proposal_id)
    if row is None:  # pragma: no cover - a successful write immediately unreadable
        logger.error("create_rlhf_proposal: id=%s created but not readable back", proposal_id)
        raise HTTPException(status_code=500, detail="proposal_created_but_unreadable")

    row["quote_source"] = quote_source
    return row


@app.post(
    "/rlhf/proposals/{proposal_id}/review",
    dependencies=[
        Depends(require_command_token),
        Depends(require_rlhf_calibration_enabled),
    ],
)
def review_rlhf_proposal(proposal_id: int, body: RlhfProposalReviewRequest) -> Dict[str, Any]:
    """Record a human's 1-5 star rating (+ optional corrective comment) for
    one proposal. 404 ``not_found`` for an unknown id, 409
    ``already_reviewed`` for a proposal that already has a review (including
    an auto-approved one — a human can't "re-review" one), 422
    ``invalid_rating`` for a rating outside 1-5.

    On a 5-star rating with ``RLHF_CALIBRATION_AUTO_EXPORT_SFT_ENABLED``, the
    row is best-effort appended to the SFT export via the SAME
    ``_append_sft_rows`` helper ``POST /rlhf/export-sft`` uses, so the two
    paths can never disagree on record shape — wrapped in try/except so an
    export failure never fails the review response itself (the review was
    already durably persisted by ``submit_review`` above this point)."""
    store = RlhfCalibrationStore()
    try:
        row = store.submit_review(proposal_id, body.human_rating, body.human_correction)
    except ProposalNotFoundError:
        raise HTTPException(status_code=404, detail="not_found")
    except ProposalAlreadyReviewedError:
        raise HTTPException(status_code=409, detail="already_reviewed")
    except ValueError:
        raise HTTPException(status_code=422, detail="invalid_rating")

    sft_exported = bool(row.get("sft_exported"))
    if (
        row.get("human_rating") == 5
        and settings.RLHF_CALIBRATION_AUTO_EXPORT_SFT_ENABLED
        and not sft_exported
    ):
        try:
            _append_sft_rows([row])
            store.mark_sft_exported([row["id"]])
            sft_exported = True
        except Exception as exc:  # noqa: BLE001 - best-effort: never fail the review response
            logger.warning(
                "review_rlhf_proposal: auto SFT export failed for id=%s: %s", proposal_id, exc
            )

    row["sft_exported"] = sft_exported
    return row


@app.post(
    "/rlhf/export-sft",
    dependencies=[
        Depends(require_command_token),
        Depends(require_rlhf_calibration_enabled),
    ],
)
def export_rlhf_sft() -> Dict[str, Any]:
    """Batch-export every 5-star, not-yet-exported proposal to the SFT JSONL
    dataset (``settings.OUTPUT_DIR / "rlhf_sft_dataset.jsonl"``).

    Best-effort (CONSTRAINT #6): a file-append failure logs a warning and
    returns a zeroed result rather than raising — ``mark_sft_exported`` is
    only called on a successful append, so a failure never marks a row
    exported when it wasn't actually written to the file."""
    path = _rlhf_sft_dataset_path()
    store = RlhfCalibrationStore()
    rows = store.get_unexported_five_star()
    if not rows:
        return {"exported_count": 0, "file": str(path), "proposal_ids": []}

    try:
        _append_sft_rows(rows)
    except Exception as exc:  # noqa: BLE001 - best-effort export, never fatal
        logger.warning("export_rlhf_sft: file append failed: %s", exc)
        return {"exported_count": 0, "file": str(path), "proposal_ids": []}

    ids = [row["id"] for row in rows]
    store.mark_sft_exported(ids)
    return {"exported_count": len(rows), "file": str(path), "proposal_ids": ids}


# ---------------------------------------------------------------------------
# LLM configuration status + writes (AI Control Center — see module docstring)
# ---------------------------------------------------------------------------


@app.get("/llm/status", dependencies=[Depends(require_read_token)])
def get_llm_status() -> Dict[str, Any]:
    """LLM provider configuration + last-real-call telemetry.

    Read-only — deliberately NOT gated by ``LLM_COMMENTARY_ENABLED`` /
    ``OPAL_RESEARCH_ENABLED`` / ``GRAVITY_AI_RUNNER_ENABLED`` (mirrors
    ``GET /brokerage/status``'s posture exactly: a status endpoint REPORTS
    configuration, it does not enforce it — and the whole point is to be
    readable precisely WHEN a feature is off and the operator is working out
    why the narratives are null).

    NEVER probes a provider. Every verdict here was recorded from a REAL call
    the platform already made (``llm/status_store.py``, written from
    ``llm/providers.py``'s own except blocks) — this endpoint makes ZERO
    network calls and constructs ZERO providers (constructing one is what fires
    an SDK import; settings are read directly, never via
    ``llm.router.get_*_provider()``).

    Never returns a key, a key prefix, or a key fingerprint. The fingerprint is
    module-private to ``llm/status_store.py`` and is stripped before any value
    crosses that boundary (CONSTRAINT #3).

    Sources are NAMED per-field (mirrors ``GET /automation/status``):
    ``capabilities_source``, ``providers_source``, and each provider record's
    own ``source``. A null telemetry record is the EXPECTED state, not a
    failure — see ``telemetry_note``. No ``try/except``: both sub-reads are
    non-raising by their own contracts (CONSTRAINT #6), a property pinned by
    test rather than papered over here.

    ``writable``/``writable_note`` track whether ``PUT /llm/setting`` would
    actually succeed right now (``settings.LLM_WRITES_ENABLED`` — the same
    fail-closed master switch that endpoint requires), mirroring
    ``GET /automation/schedule``'s ``interval.writable`` and
    ``GET /strategy/matrix``'s ``writable`` — so the PWA can show a read-only
    notice up front instead of letting the operator hit a 403.
    """
    last_calls = llm_status_store.read_all()
    rows = ai_control_center.control_center_overview(settings, last_calls=last_calls)
    # attention = at least one ENABLED capability is misconfigured. invalid_key
    # (a rejected key) outranks missing_key (an unset key) as the reason.
    attention_reason: Optional[str] = None
    for row in rows:
        if not row.get("enabled"):
            continue
        if row.get("status") == "invalid_key":
            attention_reason = "invalid_key"
            break
        if row.get("status") == "missing_key" and attention_reason is None:
            attention_reason = "missing_key"
    writable = bool(settings.LLM_WRITES_ENABLED)
    return {
        "capabilities": rows,
        "capabilities_source": "shared.ai_control_center.control_center_overview",
        "providers": last_calls,
        "providers_source": "llm.status_store.read_all",
        "telemetry_note": llm_status_store.LLM_STATUS_ADVISORY_NOTE,
        "attention": attention_reason is not None,
        "attention_reason": attention_reason,
        "writable": writable,
        "writable_note": (
            "Toggle and provider writes persist to .env and apply immediately "
            "to this running process — no restart needed."
            if writable
            else "AI-capability writes are disabled (LLM_WRITES_ENABLED=false)."
        ),
    }


@app.put(
    "/llm/setting",
    dependencies=[
        Depends(require_command_token),
        Depends(require_llm_writes_enabled),
    ],
)
def set_llm_setting(body: LlmSettingUpdateRequest) -> Dict[str, Any]:
    """Write ONE AI-capability toggle or provider-selector key to ``.env``,
    and apply it immediately to the in-process ``settings`` singleton when
    it's safe to (see ``ai_control_center.LIVE_PATCHABLE_KEYS``).

    ``key`` must be a capability's ``toggle_key`` (bool value) or
    ``provider_selector_setting`` (str value) from ``GET /llm/status``'s
    ``capabilities`` rows — validated via
    ``ai_control_center.validate_toggle_write`` (CONSTRAINT #3: a secret key
    is refused with 403, as is any key outside ``shared.env_io.ALLOWED_KEYS``,
    any key outside ``ai_control_center.LIVE_PATCHABLE_KEYS`` and any
    ``settings_keysets.DANGEROUS_KEYS`` member -- this endpoint has no typed
    confirmation, so ``ADVISORY_ONLY``/``DRY_RUN``/``ROBINHOOD_EXECUTION_MODE``
    and the like are written only through their own editors; sw149 in
    docs/known_issues/sweep_safety_gate_fixes_2026_11.md) before
    ``env_io.write_setting`` performs the actual (re-validated) write. Every
    accepted key is therefore live-patched; the ``next_daemon_restart``
    branch below is kept only as a defensive fallback.

    Unlike ``PUT /strategy/modules`` (a multi-key sizing/signal-weight write
    where the "next restart" caveat is real — those values ARE captured into
    engine objects at construction time), every key ``PUT /llm/setting``
    validates against is read fresh via ``getattr(settings, ...)`` on each
    use, never cached — see ``LIVE_PATCHABLE_KEYS``'s docstring. So once the
    ``.env`` write succeeds, this ALSO patches the value directly onto the
    process's live ``settings`` object, and ``applies`` is honestly
    ``"immediately"``: this API's very next ``GET /llm/status`` (and the
    advisory/orchestrator pipeline's own next cycle, in THIS process) sees
    it. A separately-running process (e.g. a Streamlit session) still needs
    its own restart — ``settings`` is per-process, not shared memory.

    The in-process patch goes through ``Settings.__pydantic_validator__.
    validate_assignment`` — pydantic's own validated-assignment machinery —
    rather than a bare ``setattr``. A bare ``setattr`` was the original bug
    here: ``value: Union[bool, str]`` on the request body means a JSON
    request like ``{"value": "false"}`` binds ``body.value`` to the Python
    **string** ``"false"`` (the ``str`` arm of the union matches first), and
    ``setattr(settings, key, "false")`` onto a ``bool`` field left the raw
    string sitting where a bool belongs — read back later as truthy
    (``bool("false")`` is ``True`` in plain Python), silently ENABLING the
    capability in-process while ``.env`` correctly recorded ``false``.
    ``validate_assignment`` coerces (and runs any ``@field_validator`` on the
    field) exactly as a real assignment to ``settings`` would, and raises
    ``ValidationError`` — mapped to a 422 here — instead of writing a bad
    value anywhere, in-process or to ``.env``. This only applies to
    ``LIVE_PATCHABLE_KEYS`` (guaranteed ``bool``/``str`` fields); a
    non-live-patched key is written to ``.env`` exactly as before, with no
    in-process coercion attempted (nothing is mutated in-process for it
    either way). The echoed ``value`` reflects what was ACTUALLY applied —
    the coerced value for a live-patched key (so the response can never
    disagree with what ``GET /llm/status`` reads next), or the request body
    for a non-live-patched key (nothing to coerce; it isn't applied
    in-process at all).
    """
    try:
        ai_control_center.validate_toggle_write(body.key)
    except (env_io.SecretWriteError, env_io.DisallowedKeyError) as exc:
        raise HTTPException(status_code=403, detail=redact_line(str(exc))) from exc

    applied_live = body.key in ai_control_center.LIVE_PATCHABLE_KEYS
    applied_value: Any = body.value
    if applied_live:
        # Validate + coerce BEFORE writing anything (to .env or in-process)
        # so a bad value is rejected cleanly with no partial write left
        # behind on either side.
        try:
            Settings.__pydantic_validator__.validate_assignment(settings, body.key, body.value)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"invalid value for {body.key!r}: {redact_line(str(exc.errors()[0]['msg']))}",
            ) from exc
        # validate_assignment already wrote the coerced value into
        # settings.__dict__[body.key] in place; read it back so both the
        # .env write below and the response echo use the SAME value that's
        # now actually live, never the raw (possibly wrongly-typed) request.
        applied_value = getattr(settings, body.key)

    env_io.write_setting(body.key, body.value)
    # A stored runtime-flags override of this key beats .env (and is re-applied
    # on every daemon refresh/restart), so it is rewritten too or the old value
    # silently comes back. Several of these keys are also live-applied into the
    # store by PUT /settings/sentiment and /settings/reference. Best-effort:
    # the .env write above stands (docs/known_issues/
    # llm_setting_write_ignores_runtime_flags_override_2026_11.md).
    try:
        import runtime_flags_writer  # noqa: PLC0415 - lazy, like _apply_live_overrides

        synced = runtime_flags_writer.sync_override_after_env_write(
            body.key, applied_value, actor="pilots_api:llm_setting",
        )
        if synced is not None and not synced.ok:
            logger.warning(
                "llm setting: %s written to .env, but the stored runtime-flags "
                "override could not be updated (%s).", body.key, synced.reason,
            )
    except Exception as exc:  # noqa: BLE001 - store sync failure is non-fatal
        logger.warning(
            "llm setting: store-override sync for %s failed (%s).",
            body.key, type(exc).__name__,
        )
    return {
        "written": [body.key],
        "value": applied_value,
        "applies": "immediately" if applied_live else "next_daemon_restart",
        "note": (
            "Written to .env and applied immediately to this process — no "
            "restart needed. A separately-running process (e.g. a Streamlit "
            "session) still needs its own restart to see it."
            if applied_live
            else (
                "Written to .env. settings is not patched in-process — this "
                "API and any already-launched pipeline still use the previous "
                "value until restarted."
            )
        ),
    }


# ---------------------------------------------------------------------------
# Brokerage-connect endpoints (credential intake — see module docstring)
# ---------------------------------------------------------------------------


@app.get("/brokerage/status", dependencies=[Depends(require_read_token)])
def get_brokerage_status() -> Dict[str, Any]:
    """Whether Robinhood portfolio-snapshot credentials are configured and
    whether an account snapshot has ever been stored. Read-only — NOT gated by
    ``BROKERAGE_CONNECT_ENABLED`` (status is safe to read even when connect
    intake is disabled; the operator may have set credentials by hand in
    ``.env``, the normal path). Never returns credential values."""
    connected = brokerage_credentials.rh_credentials_present()
    has_account_snapshot = False
    try:
        has_account_snapshot = HistoricalStore(readonly=True).latest_account_snapshot() is not None
    except Exception as exc:  # noqa: BLE001 - dead-letter: cold DB -> honest False
        logger.warning("pilots_api: brokerage status account-snapshot check failed: %s", exc)
    return {
        "connected": connected,
        "has_account_snapshot": has_account_snapshot,
        # Same live settings value data/robinhood_portfolio.py actually
        # branches on for its Tier-3 login gate — read-only here, no write
        # path (see CLAUDE.md's Robinhood auto-refresh gate bullet).
        "auto_refresh_enabled": bool(settings.ROBINHOOD_AUTO_REFRESH_ENABLED),
    }


@app.post(
    "/brokerage/connect",
    status_code=202,
    dependencies=[
        Depends(require_brokerage_connect_enabled),
        Depends(require_command_token),
        Depends(require_loopback),
    ],
)
def connect_brokerage(body: BrokerageConnectRequest) -> Dict[str, Any]:
    """Start an asynchronous device-approval login job that verifies
    candidate Robinhood credentials, returning immediately (202) with the
    job's initial status rather than blocking on the login itself.

    Gated by three independent controls (see the dependencies above):
    ``BROKERAGE_CONNECT_ENABLED``, the fail-closed command token, and a
    loopback-only request check.

    Robinhood's device-approval flow requires a human to tap "approve" in the
    Robinhood app — that can take anywhere from a few seconds up to the full
    ``RH_LOGIN_DEADLINE_SECONDS`` window, far too long to hold an HTTP request
    open. Instead this launches an isolated, killable login-worker subprocess
    (``data.robinhood_login_worker``, via ``api._rh_login.start_connect_job``)
    and hands back its ``job_id`` immediately; the caller polls
    ``GET /brokerage/login/status/{job_id}`` for ``phase``/``state`` until it
    reaches a terminal state (``succeeded``/``failed``/``timeout``/
    ``cancelled``). ``RH_USERNAME``/``RH_PASSWORD`` are persisted to ``.env``
    by a background watcher thread (``api._rh_login``) the moment — and only
    if — the job's state becomes ``"succeeded"``; never before, never on
    failure/timeout/cancellation, and never inside this handler itself.
    Credential values are never logged, cached, or echoed back in any
    response (CONSTRAINT #3).

    409 if another login job is already running (single-flight -- one
    device-approval prompt at a time; see ``data.robinhood_login``)."""
    try:
        job = rh_login.start_connect_job(body.username, body.password)
    except RobinhoodLoginInProgress as exc:
        raise HTTPException(status_code=409, detail=rh_login.login_in_progress_detail(exc)) from exc
    return rh_login.serialize_job(job)


@app.post(
    "/brokerage/disconnect",
    dependencies=[
        Depends(require_brokerage_connect_enabled),
        Depends(require_command_token),
        Depends(require_loopback),
    ],
)
def disconnect_brokerage() -> Dict[str, Any]:
    """Log out of the active Robinhood session (best-effort) and clear
    RH_USERNAME/RH_PASSWORD from ``.env`` and the process environment
    (RH_MFA_SECRET, if the operator has set one for the main pipeline, is
    never touched by this webapp-facing flow). Idempotent — safe to call when
    nothing is connected."""
    try:
        robinhood_portfolio.logout()
    except Exception as exc:  # noqa: BLE001 - logout failure must not block disconnect
        logger.warning("pilots_api: brokerage logout failed (ignored): %s", exc)
    brokerage_credentials.clear_rh_credentials()
    return {"connected": False}


@app.post(
    "/brokerage/refresh",
    status_code=202,
    dependencies=[
        Depends(require_brokerage_refresh_enabled),
        Depends(require_command_token),
        Depends(require_loopback),
    ],
)
def refresh_brokerage() -> Dict[str, Any]:
    """Start an asynchronous on-demand Robinhood re-login + account-snapshot
    refresh job, bypassing the daily cache — the API behind Settings -> Brokers'
    Refresh button, which replaced the retired ``main.py --refresh-account`` and
    the deleted Streamlit GUI's "Force fresh login (bypass cache)" checkbox.

    Gated by three independent controls (see the dependencies above): a
    DEDICATED ``BROKERAGE_REFRESH_ENABLED`` flag (not
    ``BROKERAGE_CONNECT_ENABLED`` — see ``require_brokerage_refresh_enabled``),
    the fail-closed command token, and the same loopback-only check as
    ``/brokerage/connect`` and ``/brokerage/disconnect``.

    Returns immediately (202) with the started job's initial status — the
    same isolated device-approval worker flow as ``/brokerage/connect``, via
    ``api._rh_login.start_refresh_job``. Poll
    ``GET /brokerage/login/status/{job_id}`` for progress; the job's eventual
    ``"succeeded"``/``"failed"``/``"timeout"``/``"cancelled"`` state is now the
    only place a login-level failure can surface. The old
    try/except-around-a-blocking-call translated to a 502 is gone for exactly
    that reason — starting a job launches a subprocess and returns
    immediately, it does not itself perform any Robinhood network call, so
    there is no longer a blocking login result here to translate.
    ``start_refresh_job`` (via ``data.robinhood_login.start_login``) does call
    ``subprocess.Popen``, which can in principle raise ``OSError`` if process
    creation itself fails (e.g. resource exhaustion) — the try/except below
    exists solely to translate that unlikely case to a clean 502 rather than a
    raw 500, matching this endpoint's pre-existing error-translation posture.

    Single-flight: if a refresh job is already running (e.g. the daemon's
    scheduled login), that job is returned instead of starting a second one
    -- poll its ``job_id``. 409 if a connect job is running."""
    try:
        job = rh_login.start_refresh_job()
    except RobinhoodLoginInProgress as exc:
        raise HTTPException(status_code=409, detail=rh_login.login_in_progress_detail(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - OSError etc. from subprocess.Popen -> clean 502
        logger.error("pilots_api: brokerage refresh job could not be started: %s", exc)
        raise HTTPException(
            status_code=502,
            detail="Could not start the Robinhood account refresh.",
        ) from exc
    return rh_login.serialize_job(job)


@app.get(
    "/brokerage/login/status/{job_id}",
    dependencies=[Depends(require_read_token), Depends(require_loopback)],
)
def get_brokerage_login_status(job_id: str) -> Dict[str, Any]:
    """Poll the state of a login job started by ``POST /brokerage/connect`` or
    ``POST /brokerage/refresh``. 404 if the job_id is unknown."""
    job = rh_login.get_login_state(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown login job.")
    return rh_login.serialize_job(job)


@app.post(
    "/brokerage/login/cancel/{job_id}",
    dependencies=[Depends(require_command_token), Depends(require_loopback)],
)
def cancel_brokerage_login(job_id: str) -> Dict[str, Any]:
    """Cancel an in-flight login job (SIGTERM -> SIGKILL the isolated worker
    process). 404 if the job_id is unknown. Reports honestly if the kill
    could not be confirmed rather than claiming success it didn't achieve."""
    try:
        stopped = rh_login.cancel_login(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown login job.")
    job = rh_login.get_login_state(job_id)
    payload = rh_login.serialize_job(job) if job else {"job_id": job_id}
    payload["cancelled"] = stopped
    return payload


# ---------------------------------------------------------------------------
# Data & Automation — read-only pipeline run status + schedule (Phase 2 of the
# Data & Automation settings dashboard; the webapp/ /settings screen's backend).
# Both endpoints are read-only GETs guarded by the fail-open require_read_token,
# same posture as every other read endpoint in this module. Manual "Run Now"
# and schedule/pause writes are a later phase — this phase exists to get
# "did the pipeline run?" off the operator's SSH/journalctl critical path.
# ---------------------------------------------------------------------------


def _serialize_progress(state: Any) -> Optional[Dict[str, Any]]:
    """JSON-safe dict from a ``reporting.progress.ProgressState``, or ``None``.

    Adds ``age_seconds``/``stale`` on top of the raw fields: a ``"running"``
    progress.json that hasn't been touched in 15+ minutes is a DEAD run, not a
    live one (the daemon/process that owned it crashed without cleaning up) —
    the PWA needs that distinction to avoid rendering a permanently-spinning
    progress bar."""
    if state is None:
        return None
    age = state.age_seconds()
    return {
        "run_id": state.run_id,
        "state": state.state,
        "stage": state.stage,
        "stage_index": state.stage_index,
        "stage_total": state.stage_total,
        "symbols_done": state.symbols_done,
        "symbols_total": state.symbols_total,
        "percent": state.percent,
        "message": state.message,
        "started_at": state.started_at.isoformat(),
        "updated_at": state.updated_at.isoformat(),
        "age_seconds": age,
        "is_terminal": state.is_terminal,
        "stale": (not state.is_terminal) and age > 900,
    }


@app.get("/automation/status", dependencies=[Depends(require_read_token)])
def get_automation_status() -> Dict[str, Any]:
    """Composite "did the pipeline run?" answer for the Settings screen.

    Composes FIVE independent sources and NAMES which one supplied each field
    — the honesty contract this endpoint exists for:

    * ``daemon`` — ``shared.daemon_client.get_status()`` (live, over loopback
      HTTP to the Control API) when reachable (``source: "control_api"``);
      falls back to ``output/daemon.json`` (written at daemon startup, and
      again with ``state: "stopped"`` at a graceful teardown) when it isn't
      (``source: "daemon_json"``, ``alive: false`` — this is the
      RESTART-HONESTY core: the daemon's in-memory run history is gone after
      a restart, but daemon.json still has the last known pid/interval/
      started_at); ``source: "none"`` when neither is available. ``pid_alive``
      (``True``/``False``/``None``) is a MACHINE-CHECKED liveness probe
      (``pilots.run_status._pid_alive`` via ``read_daemon_json``) that covers
      the case the file's own ``state`` field structurally cannot: a daemon
      killed with SIGKILL can never update its own file, so a stale
      ``state: "running"`` on disk is not proof of anything. ``None`` on the
      ``control_api`` branch (never a fabricated ``True`` — CONSTRAINT #4;
      we never probed a pid there, since ``GET /status`` doesn't echo one).
      Deliberately does NOT echo the file's own ``state`` string here — that
      would promote an unverifiable self-report (which a SIGKILLed process
      can never correct) into the API response, reintroducing the exact
      staleness problem ``pid_alive`` exists to remove.
    * ``last_run`` — ``shared.daemon_client.get_latest_run()``. ``None`` (with
      ``last_run_source: "state_snapshot"``) when the daemon has never
      triggered a run this process lifetime (a fresh restart with an empty
      in-memory ring) — NOTHING is synthesized in that case; the caller must
      fall back to ``pipeline.snapshot_age_seconds`` for "the pipeline last
      produced output at T" instead of a fabricated run record.
    * ``pipeline`` — ``pilots.run_status``'s file-backed snapshot/heartbeat
      age readers. ``heartbeat_age_seconds`` is ``null`` in advisory mode by
      design (see ``heartbeat_note``) — never render that as "engine down".
    * ``progress`` — live ``reporting.progress.read_progress()``, with
      ``stale`` computed here (a "running" progress file untouched for 15+
      minutes is a dead run, not a live one).
    * ``kill_switch`` / ``errors`` — ``execution.kill_switch.GlobalKillSwitch``
      (already imported at module top) and the bounded, structured
      ``output/dead_letter.json`` tail (capped at 50 entries, true count
      echoed) — deliberately NOT a raw log tail (CLAUDE.md: never fabricate,
      dead-letter don't crash; the actual log files run 100+ MB and may carry
      secrets, both disqualifying for an API response).

    Never raises, never 500s (CONSTRAINT #6) — every sub-read already degrades
    to an honest ``None``/empty shape on its own failure."""
    daemon_status = daemon_client.get_status()
    # A reachable Control API still answers `GET /status` with HTTP 200 and
    # `{"daemon_alive": False}` whenever no OrchestratorDaemon is attached
    # (startup window, mid-restart, or the API served standalone) — that is
    # NOT proof of life, so it must fall through to the same daemon_json
    # branch a connection failure takes, not be treated as "alive: True".
    if daemon_status is not None and daemon_status.get("daemon_alive"):
        daemon_info: Dict[str, Any] = {
            "alive": True,
            "source": "control_api",
            "pid": None,  # not echoed by /status; only daemon.json carries it
            "pid_alive": None,  # no pid to probe on this branch -- never fabricate True
            "port": settings.ORCHESTRATOR_API_PORT,
            "started_at": daemon_status.get("started_at"),
            "interval_seconds": daemon_status.get("interval_seconds"),
            "is_running": daemon_status.get("is_running"),
            "current_run_id": daemon_status.get("current_run_id"),
            "engines_warm": daemon_status.get("engines_warm"),
        }
    else:
        dj = run_status.read_daemon_json()
        if dj is not None:
            daemon_info = {
                "alive": False,
                "source": "daemon_json",
                "pid": dj.get("pid"),
                "pid_alive": dj.get("pid_alive"),
                "port": dj.get("port"),
                "started_at": dj.get("started_at"),
                "interval_seconds": dj.get("interval_seconds"),
                "is_running": None,
                "current_run_id": None,
                "engines_warm": None,
            }
        else:
            daemon_info = {
                "alive": False,
                "source": "none",
                "pid": None,
                "pid_alive": None,
                "port": None,
                "started_at": None,
                "interval_seconds": None,
                "is_running": None,
                "current_run_id": None,
                "engines_warm": None,
            }

    last_run = daemon_client.get_latest_run()
    last_run_source = "daemon_memory" if last_run is not None else "state_snapshot"

    snapshot_age, snapshot_source = run_status.snapshot_age_seconds()
    heartbeat_age = run_status.heartbeat_age_seconds()

    ks = GlobalKillSwitch()
    ks_active = ks.is_active()

    return {
        "daemon": daemon_info,
        "last_run": last_run,
        "last_run_source": last_run_source,
        "pipeline": {
            "snapshot_age_seconds": snapshot_age,
            "snapshot_age_source": snapshot_source,
            "heartbeat_age_seconds": heartbeat_age,
            "heartbeat_note": run_status.HEARTBEAT_ADVISORY_NOTE,
        },
        "progress": _serialize_progress(read_progress()),
        "kill_switch": {
            "active": ks_active,
            "reason": ks.reason() if ks_active else None,
        },
        "errors": run_status.read_dead_letter(),
        "advisory_only": settings.ADVISORY_ONLY,
        "dry_run": settings.DRY_RUN,
        "paper_trading": settings.PAPER_TRADING,
    }


@app.get("/automation/schedule", dependencies=[Depends(require_read_token)])
def get_automation_schedule() -> Dict[str, Any]:
    """Interval drift display + the read-only cron schedule.

    ``interval.running_value`` is what the LIVE daemon (or its last-known
    ``daemon.json`` startup record) is actually running on; ``configured_value``
    is what ``.env``/``settings.ORCHESTRATOR_INTERVAL_SECONDS`` currently says.
    They can legitimately disagree (a `.env` edit doesn't reach a live daemon
    until it restarts) — ``drift`` flags that explicitly rather than letting
    the operator assume a `.env` edit already took effect.

    Deliberately NOT suppressed when the ``daemon_json`` fallback's pid turns
    out to be dead (see ``run_status.read_daemon_json``'s ``pid_alive``):
    nulling ``running_value``/``drift`` in that case would tell an operator
    who just edited ``.env`` "no drift", which is the exact failure this
    field exists to prevent — ``GET /automation/status``'s ``daemon.alive``
    and ``daemon.pid_alive`` already convey deadness; this endpoint's job is
    only interval drift, and a dead daemon's LAST KNOWN interval is still the
    honest answer to "what was it running when it died".

    ``cron`` is parsed from the checked-in ``deploy/crontab.txt`` — NEVER via
    ``crontab -l`` (a subprocess call from this API is exactly the RCE-adjacent
    surface cron/systemd *writing* was excluded for elsewhere in this feature;
    the read side gets the same posture). ``installed`` is honestly ``null``:
    this endpoint cannot confirm what's actually installed on the host, only
    what the repo says is intended.

    ``interval.writable`` reflects whether ``PUT /automation/schedule/interval``
    would actually succeed right now (``settings.AUTOMATION_WRITES_ENABLED`` —
    the same fail-closed master switch that endpoint requires), so the PWA can
    disable its own Save button instead of letting the operator hit a 403."""
    daemon_status = daemon_client.get_status()
    if daemon_status is not None:
        running_value = daemon_status.get("interval_seconds")
    else:
        dj = run_status.read_daemon_json()
        running_value = dj.get("interval_seconds") if dj else None

    configured_value = settings.ORCHESTRATOR_INTERVAL_SECONDS
    drift = running_value is not None and running_value != configured_value
    writable = bool(settings.AUTOMATION_WRITES_ENABLED)

    return {
        "interval": {
            "running_value": running_value,
            "configured_value": configured_value,
            "drift": drift,
            "writable": writable,
            "note": (
                "Writes persist to .env and apply on the daemon's next restart."
                if writable
                else "Writes are disabled (AUTOMATION_WRITES_ENABLED=false)."
            ),
        },
        "cron": {
            "source": "deploy/crontab.txt",
            "installed": None,
            "note": (
                "Parsed from the repo file — the intended schedule. This API "
                "never runs `crontab -l`, so it cannot confirm what is "
                "actually installed on the host; it may differ."
            ),
            "entries": run_status.parse_crontab(),
        },
    }


# ── BE-1: last-cycle step record ──
@app.get("/pipeline/last-cycle", dependencies=[Depends(require_read_token)])
def get_pipeline_last_cycle() -> Dict[str, Any]:
    """The last full cycle, step by step (``pilots/cycle_steps.py``): each
    step's status (``ran`` | ``skipped`` | ``failed`` | ``timed_out`` |
    ``not_reached``), duration and error, keyed by ``index``, from
    ``OUTPUT_DIR/cycle_steps.json`` -- written by the cycle owner even when a
    step raised or timed out. ``extras`` come from the last state snapshot
    (which can be older than a failed cycle) and ``dead_letter.json``; each is
    null with a reason when its file is absent (CONSTRAINT #4). Fail-open read
    tier; the helper is imported lazily and any failure degrades to
    ``available: false`` -- never a 500 (CONSTRAINT #6)."""
    try:
        from pilots import cycle_steps as _cycle_steps

        return _cycle_steps.last_cycle()
    except Exception as exc:  # noqa: BLE001 -- ImportError included; fail open
        logger.warning("last-cycle step record unavailable: %s", exc)
        reason = f"last-cycle step record unavailable: {type(exc).__name__}"
        return {
            "available": False,
            "reason": reason,
            "cycle_started_at": None,
            "cycle_finished_at": None,
            "outcome": None,
            "data_is_synthetic": None,
            "total_seconds": None,
            "file_age_seconds": None,
            "steps": [],
            "extras": {
                "paper_corporate_actions": None,
                "paper_stuck_exits": None,
                "paper_partial_exits": None,
                "snapshot_timestamp": None,
                "snapshot_reason": reason,
                "dead_letter_count": None,
                "dead_letter_reason": reason,
            },
        }
# ── end BE-1 ──


@app.get("/system/cron-status", dependencies=[Depends(require_read_token)])
def get_system_cron_status() -> Dict[str, Any]:
    """Parse deploy/crontab.txt and return the schedule.

    Delegates to ``pilots.run_status.parse_crontab_status`` -- shared with
    ``api/control_api.py``'s identical endpoint so the two can't drift again
    (this handler used to carry its own, independently-maintained copy)."""
    return run_status.parse_crontab_status()


@app.get("/system/testing-health", dependencies=[Depends(require_read_token)])
def get_system_testing_health() -> Dict[str, Any]:
    """Is the testing machinery running? (``pilots/testing_health.py``): the last nightly
    local-CI run (``LOCAL_DATA_ROOT/logs/nightly_ci/last_status`` and its log's summary), the
    paper track-record count, the paper lab scheduler's last pass
    (``OUTPUT_DIR/lab_studies/lab_scheduler_last_pass.json``), the last cycle's experiment steps
    and the newest batch-review doc. Each block degrades alone with a reason; an unknown state is
    ``"unknown"``, never ``"ok"``, and no blinded lab or rule-study figure is passed on (the
    scheduler's events are counted by kind, their text copied only for operational kinds).
    Fail-open read tier; lazy import; any failure is the empty shape with ``error`` set, never a
    500 (CONSTRAINT #6)."""
    try:
        from pilots import testing_health as _testing_health

        return _testing_health.compute_testing_health()
    except Exception as exc:  # noqa: BLE001 -- ImportError included; fail open
        logger.warning("testing health unavailable: %s", exc)
        reason = f"testing health unavailable: {type(exc).__name__}: {exc}"
        unknown = {"state": "unknown", "reason": reason}
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "nightly_ci": {**unknown, "host": None, "head": None, "other": None, "result": "unknown", "exit_code": None, "stamp_local": None,
                           "age_hours": None, "in_progress": None, "log_name": None, "failed_steps": None,
                           "steps": None, "settings_artifacts": {"result": None, "reason": reason}},
            "track_record": {"closed": None, "target": None, "open": None, "kelly_projected_date": None,
                             "reason": reason},
            "lab_scheduler": {**unknown, "started_at": None, "finished_at": None, "exit_code": None,
                              "age_hours": None, "counts": {}, "attention": [], "guards_log_last_at": None},
            "experiment_steps": {"available": False, "reason": reason, "cycle_finished_at": None, "steps": []},
            "batch_review": {"available": False, "reason": reason, "number": None, "date": None, "path": None,
                             "findings_raised": None, "findings_listed": None, "open": None,
                             "open_reason": None},
            "sources": {},
            "error": reason,
        }


# ---------------------------------------------------------------------------
# Data & Automation — WRITE endpoints (Phase 3). Auth posture, per endpoint:
#
#   POST /automation/run     -> require_command_token alone (the posture of
#                                the archived POST /pilots/{id}/follow order-
#                                queue write: FOLLOW_API_TOKEN alone, no
#                                master flag — gating a run trigger
#                                MORE strictly would invert the risk ordering)
#   POST /automation/pause   -> require_command_token alone (same reasoning;
#                                pausing is the SAFE direction)
#   POST /automation/resume  -> + require_automation_writes_enabled, AND
#                                fails 403 when settings.ADVISORY_ONLY is False
#                                (re-enabling LIVE order submission remotely)
#   PUT  /automation/schedule/interval -> + require_automation_writes_enabled
#                                (persists to .env)
#   PUT  /automation/execution-mode    -> + require_automation_writes_enabled
#                                (same risk tier as resume -- can flip
#                                ADVISORY_ONLY/PAPER_TRADING toward live),
#                                AND a typed field-name confirmation for every
#                                settings_keysets.DANGEROUS_KEYS field it is
#                                about to write (see
#                                _require_dangerous_confirmation) -- the SAME
#                                requirement PUT /settings/tunables enforces
#                                for ADVISORY_ONLY/DRY_RUN, so there is no
#                                weaker unconfirmed path to the same fields
# ---------------------------------------------------------------------------


_TRIGGER_ERROR_STATUS: Dict[str, int] = {
    "already_running": 409,
    "kill_switch_active": 423,
    "command_disabled": 503,
    "unauthorized": 503,  # deliberately same as command_disabled -- never
    "unavailable": 503,   # leak which side's token/config is wrong
    "network_error": 503,
    "unexpected_response": 503,
}


@app.post("/automation/run", dependencies=[Depends(require_command_token)])
def trigger_automation_run() -> JSONResponse:
    """Trigger an immediate pipeline cycle. Pure proxy over
    ``shared.daemon_client.trigger_run()`` — no new orchestration logic here, all
    single-flight/kill-switch/auth enforcement already lives in
    ``desktop/daemon_runtime.py`` and ``api/control_api.py``.

    Status mapping (from ``TriggerResponse.error``, see ``gui/daemon_client.py``):
    202 (ok) / 409 already_running / 423 kill_switch_active / 503 for
    command_disabled, unauthorized, unavailable, network_error, and
    unexpected_response — ``unauthorized`` and ``command_disabled`` return the
    IDENTICAL generic message so a caller can never learn which side's token
    is misconfigured (this API's ``FOLLOW_API_TOKEN`` vs. the daemon's own
    ``ORCHESTRATOR_DAEMON_TOKEN``).

    Requires the operator to have set BOTH ``FOLLOW_API_TOKEN`` (browser to
    this API) and ``ORCHESTRATOR_DAEMON_TOKEN`` (this API to the Control API,
    read live by ``shared.daemon_client._auth_headers()``) — same host, same
    ``.env``."""
    result = daemon_client.trigger_run()
    if result.ok:
        return JSONResponse(
            status_code=202, content={"run_id": result.run_id, "state": result.state}
        )

    status_code = _TRIGGER_ERROR_STATUS.get(result.error or "", 503)
    if result.error == "already_running":
        detail: Any = {"detail": "A run is already in flight.", "run_id": result.existing_run_id}
    elif result.error == "kill_switch_active":
        detail = {
            "detail": "Kill switch active — pipeline triggering is paused.",
            "kill_switch_reason": result.kill_switch_reason,
        }
    elif result.error in ("command_disabled", "unauthorized"):
        detail = "Orchestrator daemon command channel is not available."
    else:
        detail = "Orchestrator daemon is not reachable."
    return JSONResponse(status_code=status_code, content={"detail": detail})


@app.post("/automation/pause", dependencies=[Depends(require_command_token)])
def pause_automation(body: PauseRequest) -> Dict[str, Any]:
    """Activate the global kill switch (``execution.kill_switch.GlobalKillSwitch``
    — already imported at module top). Idempotent (the class's own contract).

    This is the DOCUMENTED existing pause mechanism (``docs/RUNBOOK.md`` §6),
    not a new one: in advisory mode the sentinel gates SIGNAL GENERATION (no
    broker to halt); in live mode the same sentinel gates ORDER SUBMISSION.
    Pausing is the safe direction in either mode, so it needs no extra gate
    beyond the command token.

    IMPORTANT caveat the PWA must surface: this does NOT stop the daemon's
    interval timer — cycles still run on schedule, they just produce no
    recommendations (advisory) or submit no orders (live). ``POST
    /automation/run`` returns 423 while paused; the timer keeps ticking."""
    ks = GlobalKillSwitch()
    ks.activate(reason=body.reason)
    return {"active": True, "reason": body.reason}


@app.post(
    "/automation/resume",
    dependencies=[
        Depends(require_command_token),
        Depends(require_automation_writes_enabled),
    ],
)
def resume_automation(body: ResumeRequest) -> Dict[str, Any]:
    """Deactivate the global kill switch.

    FAILS 403 when ``settings.ADVISORY_ONLY is False`` — remote resume is
    allowed exactly while the broker surface is quarantined (resuming just
    resumes recommendations); once live order submission is enabled the same
    sentinel is the last line of defense against a compromised/leaked token
    re-enabling it remotely, so resume must be done at the console in that
    mode. This maps the gate to the actual risk rather than treating pause and
    resume symmetrically."""
    if not settings.ADVISORY_ONLY:
        raise HTTPException(
            status_code=403,
            detail=(
                "Resume is disabled while ADVISORY_ONLY=false (live order "
                "submission is enabled) — deactivate the kill switch at the "
                "console, not remotely."
            ),
        )
    ks = GlobalKillSwitch()
    ks.deactivate()
    return {"active": False, "reason": None}


@app.put(
    "/automation/schedule/interval",
    dependencies=[
        Depends(require_command_token),
        Depends(require_automation_writes_enabled),
    ],
)
def set_automation_interval(body: IntervalUpdateRequest) -> Dict[str, Any]:
    """Write ``ORCHESTRATOR_INTERVAL_SECONDS`` to ``.env`` via the SAME
    allowlist-bounded writer (``shared.env_io.write_setting``) the GUI Settings
    tab uses — not a bespoke file write, so it inherits CONSTRAINT #3's
    enforcement for free. THEN attempts a LIVE apply against a running
    daemon over loopback HTTP (``shared.daemon_client.set_interval`` ->
    ``api/control_api.py``'s ``PUT /interval`` ->
    ``desktop.daemon_runtime.OrchestratorDaemon.set_interval``).

    The ``.env`` write happens FIRST and UNCONDITIONALLY — it is the durable
    record of operator intent and must land even when no daemon is
    reachable (daemon mode off, daemon down, wrong
    ``ORCHESTRATOR_DAEMON_TOKEN``, network error). ``applies`` is
    ``"immediately"`` ONLY when the live apply actually confirms success
    (``live.ok``) — it is NEVER inferred from the ``.env`` write succeeding,
    which says nothing about whether a daemon is even running. Any
    live-apply failure degrades to ``"next_daemon_restart"``, the exact
    honest fallback this endpoint always returned before a live setter
    existed. Pair with ``GET /automation/schedule``'s ``drift`` field so the
    operator SEES a pending live-apply failure rather than assuming the
    change already took effect."""
    encoded = env_io.write_setting("ORCHESTRATOR_INTERVAL_SECONDS", body.interval_seconds)

    live = daemon_client.set_interval(body.interval_seconds)
    applies = "immediately" if live.ok else "next_daemon_restart"

    return {
        "configured_value": body.interval_seconds,
        "written": encoded,
        "applies": applies,
    }


def _validate_strategy_modules(body: StrategyModulesUpdateRequest) -> None:
    """Validate a strategy-modules write, raising ``HTTPException(422)`` with a
    STABLE tag (the frontend branches on the tag, never on the message). Enforces:
    every weight key is a known module (union of configured SIGNAL_WEIGHTS +
    last-run score_components), weights cover EVERY known module (an omitted key
    would be silently zeroed on write), each weight is finite and in
    [0, max_weight], the pinned ``regime_multiplier`` stays 0.0, and every
    disabled entry is a known module."""
    matrix = strategy_matrix_reader.strategy_matrix(snapshot_path=_snapshot_path())
    known = {m["name"] for m in matrix["modules"]}
    max_weight = float(matrix["max_weight"])

    def _fail(tag: str, message: str, **extra: Any) -> None:
        raise HTTPException(status_code=422, detail={"error": tag, "message": message, **extra})

    for name in list(body.weights) + list(body.disabled):
        if not _MODULE_NAME_RE.match(name):
            _fail("invalid_module_name", f"'{name}' is not a valid module name.")
        if name not in known:
            _fail("unknown_module", f"'{name}' is not a known signal module.")

    missing = sorted(known - set(body.weights))
    if missing:
        _fail(
            "incomplete_weights",
            "weights must cover every known module (an omitted module is silently "
            "zeroed on write).",
            missing=missing,
        )

    for name, value in body.weights.items():
        if not math.isfinite(value) or value < 0.0 or value > max_weight:
            _fail(
                "weight_out_of_bounds",
                f"weight for '{name}' must be a finite number in [0, {max_weight}].",
            )
        if name in strategy_matrix_reader._PINNED_ZERO_WEIGHT_MODULES and value != 0.0:
            _fail(
                "pinned_zero_module",
                f"'{name}' is structurally pinned to weight 0.0 and cannot be changed.",
            )


@app.put(
    "/strategy/modules",
    dependencies=[
        Depends(require_command_token),
        Depends(require_strategy_writes_enabled),
    ],
)
def set_strategy_modules(body: StrategyModulesUpdateRequest) -> Dict[str, Any]:
    """Replace ``SIGNAL_WEIGHTS`` + ``DISABLED_SIGNAL_MODULES`` in ``.env`` (full
    idempotent replacement, hence PUT). Both keys are written ATOMICALLY via
    ``env_io.write_many_atomic`` — they are one logical unit (new weights + a stale
    disabled-set silently changes what the platform recommends), so a half-applied
    write is not acceptable.

    Like ``PUT /automation/schedule/interval`` this is an ``.env``-ONLY write: it
    does NOT patch the running ``settings`` singleton (a process-lifetime object),
    so the API + daemon keep using the previous values until restart. ``applies`` is
    therefore always ``"next_daemon_restart"``, and the echoed ``configured_weights``
    reflect the REQUEST BODY, not ``settings`` (which would return the stale values
    and read as a failed write). Pair with ``GET /strategy/matrix``'s ``env_drift``."""
    _validate_strategy_modules(body)
    disabled = sorted(set(body.disabled))
    env_io.write_many_atomic(
        {
            "SIGNAL_WEIGHTS": dict(body.weights),
            "DISABLED_SIGNAL_MODULES": disabled,
        }
    )
    return {
        "written": ["SIGNAL_WEIGHTS", "DISABLED_SIGNAL_MODULES"],
        "configured_weights": dict(body.weights),
        "disabled": disabled,
        "applies": "next_daemon_restart",
        "note": (
            "Written to .env. settings is not patched in-process — this API, the "
            "running daemon, and any already-launched pipeline still use the "
            "previous values until restarted."
        ),
    }


def _require_dangerous_confirmation(dangerous_keys: List[str], confirm: Dict[str, str]) -> None:
    """Fail-closed gate for any write path touching ``settings_keysets.
    DANGEROUS_KEYS`` fields: every key in ``dangerous_keys`` must appear in
    ``confirm`` mapped to ITS OWN NAME (``{"ADVISORY_ONLY": "ADVISORY_ONLY"}``),
    matching the echo-the-name contract ``PUT /settings/tunables`` (via
    ``pilots.settings_meta.is_dangerous`` / ``_validate_and_write_payload``)
    uses for the same key set. Missing -> ``confirmation_required``; present
    but not an exact match -> ``confirmation_mismatch``.

    Deliberately ALL-OR-NOTHING (raises before any write happens) rather than
    the per-key partial-success convention the batch settings editors use —
    this is the one shared choke point every DANGEROUS_KEYS write path outside
    the five ``/settings/*`` editors should route through, but a
    single-purpose endpoint like ``PUT /automation/execution-mode`` represents
    one atomic operator action (a mode change), not a bag of independent
    tunables, so there is no such thing as "half-confirmed" here: either every
    dangerous key this call is about to write is confirmed, or nothing is
    written at all.

    Never silently no-ops: called with an empty ``dangerous_keys`` list this
    is a no-op by construction (nothing to confirm), which is correct only
    because every call site computes ``dangerous_keys`` from the fields it is
    ACTUALLY about to write, never a fixed superset."""
    if not dangerous_keys:
        return
    missing = [k for k in dangerous_keys if k not in confirm]
    mismatched = [k for k in dangerous_keys if k in confirm and confirm[k] != k]
    if not missing and not mismatched:
        return
    raise HTTPException(
        status_code=422,
        detail={
            "error": "confirmation_required" if missing else "confirmation_mismatch",
            "message": (
                "This change touches safety-critical setting(s) "
                f"({', '.join(dangerous_keys)}) and requires typed "
                "confirmation before it can be written -- echo each field's "
                'own name in `confirm`, e.g. {"ADVISORY_ONLY": "ADVISORY_ONLY"}.'
            ),
            "required": dangerous_keys,
            "missing": missing,
            "mismatched": mismatched,
        },
    )


@app.put(
    "/automation/execution-mode",
    dependencies=[
        Depends(require_command_token),
        Depends(require_automation_writes_enabled),
    ],
)
def update_execution_mode(body: ExecutionModeUpdateRequest) -> Dict[str, Any]:
    """1-Click Go Live / Execution Mode Toggle. Sets ``ADVISORY_ONLY`` and,
    unless ``mode == "advisory"`` (which carries no ``DRY_RUN``/``PAPER_TRADING``
    pairing of its own), the ``DRY_RUN``/``PAPER_TRADING`` pair via
    ``shared.strategy_registry.set_active_mode`` (see its docstring for the
    mode -> env-var mapping). ``written`` always reflects exactly which keys
    this call touched -- never a fixed list -- so the response can't claim a
    write that didn't happen (CONSTRAINT #4).

    Every field this call is about to write that is a ``settings_keysets.
    DANGEROUS_KEYS`` member (``ADVISORY_ONLY`` always; ``DRY_RUN`` too when
    ``mode != "advisory"``) requires the caller to echo that field's own name
    in ``body.confirm`` -- see ``_require_dangerous_confirmation``. This
    closes the gap where this endpoint could flip the execution quarantine
    with zero confirmation of any kind while ``PUT /settings/tunables``
    required one for the very same fields. The check runs, and raises 422,
    BEFORE any write -- a rejected call writes nothing, not even the
    confirmed subset. ``PAPER_TRADING`` is written (see ``written`` below)
    and has been a ``settings_keysets.DANGEROUS_KEYS`` member since the
    2026-11 safety sweep (sw001), which makes the generic settings editors
    ask for it; this endpoint keeps its own, older confirmation set
    (``ADVISORY_ONLY``, plus ``DRY_RUN`` for any non-advisory mode), because
    every mode that writes ``PAPER_TRADING`` is already typed-confirmed
    through ``DRY_RUN`` -- one atomic mode change, one confirmation (operator
    decision 2026-08-04 not to harden it further here; revisit before going
    live).

    After the ``.env`` write, every written key is ALSO written to the
    runtime-flags store (``_apply_execution_mode_to_store``), because a stored
    override silently shadows ``.env``. The response reports the real per-key
    ``applies``, ``ok``, ``quarantine_engaged`` and an explicit
    ``store_conflict`` when a key could not be made effective — never a bare
    "updated" for a mode that is not actually in force."""
    from shared import strategy_registry

    dangerous_keys = ["ADVISORY_ONLY"]
    if body.mode != "advisory":
        dangerous_keys += ["DRY_RUN"]
    dangerous_keys = [k for k in dangerous_keys if settings_meta.is_dangerous(k)]
    _require_dangerous_confirmation(dangerous_keys, body.confirm)

    env_io.write_setting("ADVISORY_ONLY", body.advisory_only)
    requested: Dict[str, bool] = {"ADVISORY_ONLY": bool(body.advisory_only)}

    if body.mode != "advisory":
        strategy_registry.set_active_mode(body.mode)
        requested.update(strategy_registry.mode_env_values(body.mode))

    return _apply_execution_mode_to_store(requested, mode=body.mode)


_EXECUTION_MODE_ACTOR = "pilots_api:execution_mode"


def _apply_execution_mode_to_store(requested: Dict[str, bool], *, mode: str) -> Dict[str, Any]:
    """Make the ``.env`` values ``PUT /automation/execution-mode`` just wrote
    actually EFFECTIVE, by writing the same values to the runtime-flags store.

    Why: precedence is shell env > runtime-flags store > ``.env``. A ``.env``
    write alone is silently shadowed by any stored override for the same key,
    so before this, a stored ``ADVISORY_ONLY=false`` (left by an earlier
    Feature Flags/Reference save, or planted by the test suite until #1107 —
    docs/known_issues/runtime_flags_store_test_contamination_2026_10.md) made
    the "Advisory Only" button's quarantine silently NOT engage, while this
    endpoint reported "Execution mode updated."

    Every key is written with ``runtime_flags_writer.write_override`` (actor
    ``pilots_api:execution_mode``). A key counts as effective only if the
    writer reports ``ok`` AND the value now live in this process equals the
    requested one (a shell-exported, env-pinned value that disagrees is a
    conflict, not a success). Anything else lands in ``store_conflict`` and
    the response says so instead of claiming success (CONSTRAINT #4).

    Fail closed on the quarantine: ``quarantine_engaged`` is ``True`` only when
    the ADVISORY_ONLY store write succeeded and ADVISORY_ONLY is ``True`` in
    this process right now. If the request asked for ``True`` and that could
    not be confirmed, it is ``False`` and the note says the quarantine is NOT
    engaged — never a guess in the safe-sounding direction.

    Never raises (CONSTRAINT #6): a missing writer or a writer exception is a
    per-key conflict; the ``.env`` write already happened and stands.
    """
    per_key_applies: Dict[str, str] = {}
    conflicts: Dict[str, str] = {}
    effective: Dict[str, bool] = {}

    try:
        from runtime_flags_writer import write_override  # noqa: PLC0415 - lazy
    except Exception:  # noqa: BLE001 - writer not installed in this checkout
        write_override = None  # type: ignore[assignment]

    for key, value in requested.items():
        if write_override is None:
            per_key_applies[key] = "refused"
            conflicts[key] = "runtime-flags writer unavailable; only .env was written"
            continue
        try:
            result = write_override(key, value, actor=_EXECUTION_MODE_ACTOR)
        except Exception as exc:  # noqa: BLE001 - dead-letter per key
            per_key_applies[key] = "refused"
            conflicts[key] = f"runtime-flags store write failed ({type(exc).__name__})"
            continue
        applies = str(getattr(result, "applies", "refused") or "refused")
        per_key_applies[key] = applies
        if not getattr(result, "ok", False):
            conflicts[key] = str(
                getattr(result, "reason", None) or "runtime-flags store write refused"
            )
            continue
        live_value = getattr(result, "applied_value", None)
        if live_value != value:
            if applies == settings_meta.APPLIES_ENV_PINNED:
                conflicts[key] = (
                    "a shell environment variable pins this key to a different "
                    "value; it overrides both the store and .env"
                )
            else:
                conflicts[key] = (
                    "stored, but not yet live in this process "
                    f"(applies: {applies})"
                )
            continue
        effective[key] = value

    advisory_requested = requested.get("ADVISORY_ONLY")
    if "ADVISORY_ONLY" in effective:
        quarantine_engaged: Optional[bool] = bool(effective["ADVISORY_ONLY"])
    elif advisory_requested:
        # Asked to engage, could not confirm it: fail closed.
        quarantine_engaged = False
    else:
        quarantine_engaged = None  # unknown: the old value may still be live

    ok = not conflicts
    store_conflict: Optional[Dict[str, Any]] = None
    if conflicts:
        message = (
            "Saved to .env, but "
            + ", ".join(sorted(conflicts))
            + " could not be made effective, so the requested mode is NOT fully in force."
        )
        if advisory_requested and quarantine_engaged is not True:
            message += " The ADVISORY_ONLY quarantine is NOT engaged."
        store_conflict = {
            "keys": sorted(conflicts),
            "reasons": conflicts,
            "message": message,
        }
        logger.warning(
            "execution-mode: store conflict for %s; the mode change is not fully effective.",
            sorted(conflicts),
        )

    all_immediate = bool(per_key_applies) and all(
        v == settings_meta.APPLIES_IMMEDIATELY for v in per_key_applies.values()
    )
    return {
        "written": list(requested),
        "advisory_only": bool(requested["ADVISORY_ONLY"]),
        "mode": mode,
        "per_key_applies": per_key_applies,
        "applies": (
            settings_meta.APPLIES_IMMEDIATELY if all_immediate and ok
            else settings_meta.APPLIES_NEXT_RESTART
        ),
        "ok": ok,
        "quarantine_engaged": quarantine_engaged,
        "store_conflict": store_conflict,
        "note": (
            "Execution mode updated and in force."
            if ok
            else store_conflict["message"]  # type: ignore[index]
        ),
    }


# ---------------------------------------------------------------------------
# Settings tunables (GET: fail-open read; PUT: fail-closed command token)
# ---------------------------------------------------------------------------
#
# The PWA's Settings Tunables editor — the mobile port of the Command Center's
# "Dynamic Settings Manager" tab (gui/panels/settings_manager.py). Serves ~37
# NON-secret runtime tunables this screen OWNS (matching the real Streamlit
# tab's _SETTINGS_LAYOUT, gui/panels/settings_manager.py:36-77, exactly),
# deliberately EXCLUDING keys owned by other screens (SIGNAL_WEIGHTS /
# DISABLED_SIGNAL_MODULES -> Strategy Matrix; DEFAULT_TICKERS -> Live Inventory
# / Universe Manager per PR #357; all LLM_*/OPAL_* -> AI Control Center;
# MACRO_REGIME_GATE_ENABLED -> Mission Control; PAPER_TRADING + brokerage ->
# execution-mode toggle). PROMPT_REGISTRY_ENABLED/PROMPT_REGISTRY_BACKEND are
# NOT AI Control Center keys despite the "PROMPT_REGISTRY" naming overlap with
# PROMPT_REGISTRY_PINS/credentials elsewhere — the real Streamlit tab places
# them in ITS OWN _SETTINGS_LAYOUT (general Settings Manager), so they belong
# here too.
#
# Backed ENTIRELY by the existing allowlist-bounded shared.env_io write layer — no
# bespoke .env logic here — so writes inherit its ALLOWED_KEYS/SECRET_KEYS
# enforcement (CONSTRAINT #3) for free, exactly like PUT /strategy/modules and
# PUT /automation/schedule/interval. `_TUNABLE_GROUPS` carries ONLY UI metadata
# (grouping + min/max/step/enum-options); value/default/description are derived
# LIVE from the settings pydantic model (settings.model_fields) so help text and
# defaults never drift from settings.py (repo convention — never re-type them as
# literals). Descriptions are ``null`` for plain-assigned fields that carry no
# pydantic Field(description=...), never fabricated (CONSTRAINT #4).
#
# Auth: PUT sits behind require_command_token ALONE (same fail-closed tier as
# POST /decisions) — NOT a dedicated *_WRITES_ENABLED
# master flag. Every accepted value is still re-checked against
# env_io.ALLOWED_KEYS / SECRET_KEYS at write time (defensive `forbidden_key`
# rejection), and the write goes through env_io.write_many_atomic — all-or-nothing
# so a filesystem failure can't leave a half-applied risk config.

# kind -> wire `type`. float/int both surface as "number" (the contract's numeric
# type); the float/int split is internal, driving coercion + the UI step. "json"
# (a JSON-object-in-a-textarea widget, matching gui/panels/settings_manager.py's
# own st.text_area + json.loads-validate-on-submit convention) surfaces as
# "string" on the wire — a JSON blob is still a string as far as the frontend's
# TunableFieldType contract is concerned; the frontend renders it as a
# multi-line textarea rather than inventing a 5th wire type.
_KIND_TO_TYPE: Dict[str, str] = {
    "float": "number",
    "int": "number",
    "bool": "boolean",
    "enum": "enum",
    "str": "string",
    "json": "string",
}

# NOTE on min/max/step below: these bounds are NEW operator guardrails
# introduced by THIS editor — they are not ported from settings.py (which has
# zero ge=/le= constraints on any of these fields) or from the Streamlit
# Settings Manager tab (gui/panels/settings_manager.py, which has zero
# min_value/max_value anywhere). They exist purely to catch an obvious
# fat-finger entry (e.g. "50" typed into a fraction field that expects "0.5")
# and are deliberately chosen wide enough that no legitimate operator value —
# including the field's own settings.py default — should ever be rejected.
# Widen (never narrow) if a real value gets blocked; these are typo guardrails,
# not policy enforcement.
#
# Ordered (group -> fields) layout. Each field: (key, kind, extras) where extras
# may hold min/max/step (number kinds) or options (enum). Self-contained: NOT an
# import of legacy.streamlit_command_center.panels.settings_manager's _SETTINGS_LAYOUT (mirrors its intent).
_TUNABLE_GROUPS: List[tuple] = [
    (
        "Financial Constants",
        [
            ("RISK_FREE_RATE", "float", {"min": 0.0, "max": 1.0, "step": 0.005}),
            ("MARKET_RISK_PREMIUM", "float", {"min": 0.0, "max": 1.0, "step": 0.005}),
            ("REQUIRED_RETURN_RATE", "float", {"min": 0.0, "max": 1.0, "step": 0.005}),
            ("MAX_PORTFOLIO_HEAT", "float", {"min": 0.0, "max": 1.0, "step": 0.01}),
            ("MULTIFACTOR_MICROCAP_THRESHOLD", "float", {"min": 0.0, "max": 1e12, "step": 1e6}),
            ("CORRELATION_CLUSTER_LOOKBACK_DAYS", "int", {"min": 5, "max": 500, "step": 5}),
            ("CORRELATION_CLUSTER_THRESHOLD", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
            ("FEATURE_DRIFT_PSI_ENABLED", "bool", {}),
        ],
    ),
    (
        "Position Sizing",
        [
            ("KELLY_FRACTION", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
            ("KELLY_CAP", "float", {"min": 0.0, "max": 1.0, "step": 0.01}),
            ("VOL_TARGET", "float", {"min": 0.0, "max": 1.0, "step": 0.01}),
            ("MAX_LEVERAGE", "float", {"min": 0.0, "max": 10.0, "step": 0.1}),
            # Widened to 5.0 (from an originally-invented 1.0): the field's own
            # default is 1.0, which sat exactly AT the old max — a 2x fat-finger
            # check (2.0) would have been rejected even though a leveraged
            # single-position weight above 100% of unlevered equity is a real,
            # legitimate config (bounded in practice by MAX_LEVERAGE's own 10.0
            # ceiling above), not a typo.
            ("MAX_POSITION_WEIGHT", "float", {"min": 0.0, "max": 5.0, "step": 0.05}),
            # Portfolio-level gross exposure cap + cap-aware escalation +
            # cap-event audit/alerting (sizing/position_sizer.py,
            # sizing/cap_audit_store.py). Same typo-guardrail widening
            # convention as MAX_POSITION_WEIGHT above.
            ("MAX_PORTFOLIO_GROSS", "float", {"min": 0.0, "max": 20.0, "step": 0.1}),
            ("SIZING_CAP_ESCALATION_ENABLED", "bool", {}),
            ("SIZING_CAP_ESCALATION_THRESHOLD_CYCLES", "int", {"min": 1, "max": 100, "step": 1}),
            ("SIZING_CAP_ESCALATION_FACTOR", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
            ("SIZING_CAP_AUDIT_ENABLED", "bool", {}),
            ("SIZING_CAP_ALERT_ENABLED", "bool", {}),
            ("SIZING_CAP_ALERT_THRESHOLD_PCT", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
            ("USE_DUAL_MOMENTUM_OVERLAY", "bool", {}),
            ("DUAL_MOMENTUM_SAFE_ASSET", "str", {}),
            ("DUAL_MOMENTUM_RISKY_ASSETS", "json", {}),
        ],
    ),
    (
        # Tracked Universe auto-drop (rating/symbol_rating_store.py). SYMBOL_RATING_ENABLED
        # gates whether a per-symbol rating is computed/persisted at all (diagnostic-only,
        # default True). SYMBOL_RATING_AUTO_DROP_ENABLED is the actual trading-behavior
        # switch -- default False, like every other live-trading-behavior flag in this
        # codebase -- so flipping it here is a deliberate, visible operator action, not
        # something that happens by editing .env in the dark.
        "Symbol Rating",
        [
            ("SYMBOL_RATING_ENABLED", "bool", {}),
            ("SYMBOL_RATING_BAD_SCORE_THRESHOLD", "float", {"min": 0.0, "max": 100.0, "step": 1.0}),
            ("SYMBOL_RATING_AUTO_DROP_ENABLED", "bool", {}),
            ("SYMBOL_RATING_DROP_THRESHOLD_CYCLES", "int", {"min": 1, "max": 100, "step": 1}),
        ],
    ),
    (
        "Risk Gate",
        [
            ("MAX_CORRELATION", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
            ("DAILY_LOSS_LIMIT_PCT", "float", {"min": 0.0, "max": 1.0, "step": 0.005}),
            ("RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", "float", {"min": 0.0, "max": 1.0, "step": 0.001}),
            ("MAX_ORDER_RATE_PER_MIN", "int", {"min": 1, "max": 1000, "step": 1}),
            ("RISK_GATE_ENFORCE_MARKET_HOURS", "bool", {}),
            ("META_LABEL_MIN_CONFIDENCE", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
            ("DRY_RUN", "bool", {}),
            ("EXECUTION_PRIORITY_QUEUE_ENABLED", "bool", {}),
            ("EXECUTION_QUEUE_LEAK_RATE_PER_SEC", "float", {"min": 0.0, "max": 100.0, "step": 0.5}),
            ("FLATTEN_ON_KILL", "bool", {}),
        ],
    ),
    (
        # HMM_RISK_OFF_BLOCK_THRESHOLD moved here from "Risk Gate" -- it's a
        # regime-model parameter, not a risk-gate-specific one, and belongs
        # next to the other HMM regime tunables.
        "Regime Model",
        [
            ("HMM_N_STATES", "int", {"min": 2, "max": 10, "step": 1}),
            ("HMM_RETRAIN_FREQ_DAYS", "int", {"min": 1, "max": 30, "step": 1}),
            ("HMM_RISK_OFF_BLOCK_THRESHOLD", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
            # Calibrated-measure parameters (#1227): in ALLOWED_KEYS since then
            # but served by no editor until now. Read only while
            # HMM_REGIME_CALIBRATION_ENABLED (Feature Flags) is on. Bounds
            # mirror settings.py's field validators (T >= 1 has no upper
            # validator; 128 is an editor cap, not a model limit; the
            # default is 20 since 2026-11-25, 64 before).
            ("HMM_CALIBRATION_TEMPERATURE", "float", {"min": 1.0, "max": 128.0, "step": 1.0}),
            ("HMM_CALIBRATION_TRANSITION_FLOOR", "float", {"min": 0.0, "max": 0.5, "step": 0.01}),
            # Read only while HMM_CREDIT_SPREAD_FEATURE_ENABLED (Feature Flags).
            ("HMM_CREDIT_SPREAD_SERIES", "enum", {"options": ["BAA10Y", "BAMLH0A0HYM2"]}),
            ("HMM_CALIBRATION_SMOOTHING_SESSIONS", "int", {"min": 1, "max": 20, "step": 1}),
            ("HMM_SIDEWAYS_RISK_WEIGHT", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
        ],
    ),
    (
        "Forecasting",
        [
            ("FORECAST_USE_GARCH_SIGMA", "bool", {}),
            ("FORECAST_PROPHET_WEIGHT", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
            ("FORECAST_SKILL_WEIGHTING_ENABLED", "bool", {}),
            ("FORECAST_SKILL_WINDOW_DAYS", "int", {"min": 1, "max": 3650, "step": 1}),
            ("FORECAST_MODEL_PERSISTENCE_ENABLED", "bool", {}),
            ("FORECAST_MODEL_RETRAIN_DAYS", "int", {"min": 1, "max": 3650, "step": 1}),
            ("BETA_LOOKBACK_DAYS", "int", {"min": 1, "max": 3650, "step": 1}),
            ("LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED", "bool", {}),
        ],
    ),
    (
        "Market Data",
        [
            ("MARKET_DATA_PROVIDER", "enum", {"options": ["fmp", "yfinance"]}),
            ("MARKET_DATA_QUOTE_TTL_SECONDS", "int", {"min": 0, "max": 86400, "step": 1}),
            ("MARKET_DATA_BARS_TTL_SECONDS", "int", {"min": 0, "max": 86400, "step": 1}),
            ("FUNDAMENTALS_SOURCE", "enum", {"options": ["yahoo", "yfinance_info", "fmp"]}),
            ("HISTORICAL_STORE_ENABLED", "bool", {}),
        ],
    ),
    (
        "Runtime & Ops",
        [
            ("LOG_LEVEL", "enum", {"options": ["DEBUG", "INFO", "WARNING", "ERROR"]}),
            ("ADVISORY_REUSE_PIPELINE_COMPUTE", "bool", {}),
            ("ADVISORY_ONLY", "bool", {}),
            ("ROBINHOOD_AUTO_REFRESH_ENABLED", "bool", {}),
            ("RUNTIME_FLAGS_REFRESH_ENABLED", "bool", {}),
            ("RUNTIME_FLAGS_REFRESH_INTERVAL_SECONDS", "int", {"min": 1, "max": 3600, "step": 1}),
            ("DAEMON_SHUTDOWN_TIMEOUT_SECONDS", "float", {"min": 1.0, "max": 300.0, "step": 1.0}),
            ("PIPELINE_STALL_ALERT_SECONDS", "int", {"min": 60, "max": 86400, "step": 60}),
        ],
    ),
    (
        # Widgetless / JSON-structured tunables ported from the Streamlit tab's
        # own _SETTINGS_LAYOUT (gui/panels/settings_manager.py:36-77) — all
        # were previously missing from this editor entirely. (The 2
        # SECTOR_FORECAST_CONFIG* rows were retired in forecasting rebuild F4
        # part 1.)
        "Advanced / Config",
        [
            ("PROMPT_REGISTRY_ENABLED", "bool", {}),
            ("PROMPT_REGISTRY_BACKEND", "str", {}),
            ("ORCHESTRATOR_EXTENDED_HOURS_ONLY", "bool", {}),
            ("CORS_ALLOWED_ORIGINS", "json", {}),
            ("GRAVITY_REQUIRE_NATIVE", "bool", {}),
        ],
    ),
    (
        "ML, Data Capture & Audit",
        [
            ("META_LABELING_ENABLED", "bool", {}),
            ("NEWS_HISTORY_CAPTURE_ENABLED", "bool", {}),
            ("PIT_CAPTURE_ENABLED", "bool", {}),
            ("SENTIMENT_AUDIT_ENABLED", "bool", {}),
            ("SENTIMENT_DESENTENCIZE_ENABLED", "bool", {}),
            ("EXCURSION_INTRADAY_ENABLED", "bool", {}),
        ],
    ),
    (
        "Validation Gates",
        [
            ("VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED", "bool", {}),
            ("VALIDATION_HARNESS_OOS_GATE_ENABLED", "bool", {}),
        ],
    ),
    (
        "RLHF Calibration",
        [
            ("RLHF_CALIBRATION_AUTO_APPROVE_ENABLED", "bool", {}),
            ("RLHF_CALIBRATION_CONFIDENCE_THRESHOLD", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
            ("RLHF_CALIBRATION_AUTO_EXPORT_SFT_ENABLED", "bool", {}),
        ],
    ),
]

# Flat {key: (kind, extras)} index built once — its keyset IS the editor scope.
_TUNABLE_INDEX: Dict[str, tuple] = {
    key: (kind, extras)
    for _group, _specs in _TUNABLE_GROUPS
    for key, kind, extras in _specs
}

# Soft drift guard (the HARD one is tests/test_pilots_api_tunables.py): every
# served key must be a writable non-secret. A drift can never actually leak a
# secret — the PUT re-checks each key against ALLOWED_KEYS/SECRET_KEYS at write
# time — so this only logs rather than taking the whole API down at import.
_tunable_drift = [
    k for k in _TUNABLE_INDEX
    if k not in env_io.ALLOWED_KEYS or k in env_io.SECRET_KEYS
]
if _tunable_drift:  # pragma: no cover - config invariant, pinned by test
    logger.error(
        "settings-tunables layout drift: %s not writable non-secrets in env_io.",
        _tunable_drift,
    )


class TunablesUpdateRequest(BaseModel):
    """Body for ``PUT /settings/tunables``. ``values`` is a partial map of
    ``{key: value}`` to write. Typed as ``Any`` values (not a pydantic Union) so
    THIS module does the type/range validation and can return a precise per-key
    ``rejected`` reason rather than a generic 422 — the frontend branches on the
    reason tag.

    ``confirm`` is the dangerous-key acknowledgement. Any key in
    ``settings_keysets.DANGEROUS_KEYS`` must appear here mapped to ITS OWN NAME
    (``{"ADVISORY_ONLY": "ADVISORY_ONLY"}``) or it is rejected — see
    :func:`_validate_and_write_payload`. Echoing the field's own name (rather
    than a bare ``true``) is deliberate: it cannot be satisfied by a blanket
    ``confirm_all`` flag, so a client that confirms one dangerous field has not
    accidentally confirmed a second one it did not intend to touch. Absent for
    an ordinary write, which is the overwhelmingly common case."""

    values: Dict[str, Any] = Field(..., max_length=64)
    confirm: Dict[str, str] = Field(default_factory=dict, max_length=64)


def _tunable_default(fi: Any) -> Any:
    """A settings field's real default — including fields declared with
    ``default_factory=`` (e.g. ``CORS_ALLOWED_ORIGINS``, a list default),
    whose ``fi.default`` is pydantic's
    ``PydanticUndefined`` sentinel rather than the actual default value.
    Dead-letter: a factory that raises degrades to ``None`` (CONSTRAINT #6),
    never a crash."""
    if fi is None:
        return None
    if fi.default_factory is not None:
        try:
            return fi.default_factory()
        except Exception:  # noqa: BLE001 - dead-letter, never fabricate/crash
            return None
    return fi.default


def _tunables_env_drift(index_spec: Dict[str, tuple]) -> Dict[str, Any]:
    """Compare the on-disk ``.env`` value of every tunable ``index_spec`` serves
    against the running process's ``settings`` singleton. Mirrors
    ``_env_drift()`` (Strategy Matrix) but scoped to the caller's editor
    (``_TUNABLE_INDEX`` / ``_SENTIMENT_INDEX`` / ``_SECTOR_SELECTION_INDEX``)
    instead of the two Strategy Matrix keys. A ``.env`` write does NOT reach the
    live singleton, so after a successful PUT this stays serving the OLD values
    until restart — this surfaces that pending change. Dead-letter per key: a
    parse failure for one key is skipped rather than failing the whole check
    (CONSTRAINT #6 — a hand-mangled ``.env`` must never 500 this endpoint).
    Calls ``env_io.read_raw()`` ONCE up front rather than ``env_io.get_value()``
    per key — with up to ~133 tunables served across five of these calls per
    settings-screen refresh, per-key ``get_value()`` calls meant a full ``.env``
    re-parse per key; ``read_raw()`` never raises (see its own docstring), so
    hoisting it above the per-key dead-letter loop is safe."""
    keys: List[str] = []
    raw_env = env_io.read_raw()
    for key, (kind, _extras) in index_spec.items():
        try:
            value = raw_env.get(key)
            raw = "" if value is None else str(value)
            if raw == "":
                continue
            live = getattr(settings, key, None)
            if kind == "json":
                if json.loads(raw) != live:
                    keys.append(key)
            elif kind == "bool":
                on_disk = raw.strip().lower() in {"1", "true", "yes", "on"}
                if on_disk != bool(live):
                    keys.append(key)
            elif kind == "int":
                if int(float(raw)) != live:
                    keys.append(key)
            elif kind == "float":
                if float(raw) != live:
                    keys.append(key)
            else:  # "str" / "enum"
                if raw != live:
                    keys.append(key)
        except Exception as exc:  # noqa: BLE001 - dead-letter, per key
            logger.debug("settings-tunables env_drift check failed for %s: %s", key, exc)
            continue
    return {
        "detected": bool(keys),
        "keys": keys,
        "note": (
            "An .env write is pending — the API and daemon are still running the "
            "previous values. Restart to apply."
            if keys
            else ""
        ),
    }


@app.get("/settings/tunables", dependencies=[Depends(require_read_token)])
def get_settings_tunables() -> Dict[str, Any]:
    """The ~30+ non-secret runtime tunables this editor owns, grouped, with live
    value/default/description (from the settings pydantic model) plus UI
    metadata (type + min/max/step/options).

    Fail-open read (``require_read_token``), mirroring every other GET here. The
    ``value`` reflects the RUNNING process config (the live ``settings``
    singleton) — a pending ``.env`` write only takes effect on the next daemon
    restart, which each field's ``liveness.applies`` states explicitly (matching
    ``GET /strategy/matrix`` / ``GET /llm/status`` which likewise read live
    settings). ``env_drift`` reports whether the on-disk ``.env`` currently
    differs from these live values (mirrors ``GET /strategy/matrix``'s
    ``env_drift``). Never 500s (CONSTRAINT #6)."""
    return _settings_editor_payload(_TUNABLE_GROUPS, _TUNABLE_INDEX)


@app.put(
    "/settings/tunables",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
@app.patch(
    "/settings/tunables",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
def put_settings_tunables(body: TunablesUpdateRequest) -> Dict[str, Any]:
    """Write a partial map of non-secret tunables to ``.env``."""
    return _validate_and_write_payload(body.values, _TUNABLE_INDEX, confirm=body.confirm)


def _build_groups_payload(groups_spec: List[tuple]) -> List[Dict[str, Any]]:
    """Assemble a grouped tunables payload for any ``(group_name, [(key, kind,
    extras), ...])`` spec list — shared by every ``/settings/*`` editor
    (``_TUNABLE_GROUPS``, ``_SENTIMENT_GROUPS``, ``_SECTOR_SELECTION_GROUPS``).
    ``value``/``default``/``description`` are read LIVE from the settings
    pydantic model — never re-typed as literals (repo convention).
    ``description`` is ``null`` when the field has no pydantic
    ``Field(description=...)`` (CONSTRAINT #4 — never fabricated). ``kind ==
    "json"`` fields carry a native dict/list ``value``/``default`` in
    ``settings`` — both are JSON-stringified here so the wire contract's
    ``string`` type holds (a failed ``json.dumps`` dead-letters to ``None``
    rather than 500ing — CONSTRAINT #6).

    Every field additionally carries a ``liveness`` sub-object
    (``pilots.settings_meta.field_metadata``) answering "what happens when I
    save this?" — ``applies`` / ``restart_reason`` / ``capture_sites`` /
    ``env_pinned`` / ``dangerous`` / ``source``. The two per-moment inputs
    (which names a real shell export pins, and which have a runtime-store
    override) are resolved ONCE here for the whole payload but resolved FRESH
    on every request: both can change between two requests, so neither may be
    cached or precomputed."""
    model_fields = type(settings).model_fields
    liveness = settings_meta.load_liveness()
    pinned = settings_meta.env_pinned_keys()
    stored = settings_meta.runtime_store_keys()
    # Whether a live apply is possible AT ALL in this build. Without it a
    # ``live_safe`` field is still only a .env write, so GET must not advertise
    # ``immediately`` for a change the PUT will honestly report as needing a
    # restart — the two must agree.
    live_apply = settings_meta.live_apply_available()
    groups: List[Dict[str, Any]] = []
    for group_name, specs in groups_spec:
        fields: List[Dict[str, Any]] = []
        for key, kind, extras in specs:
            fi = model_fields.get(key)
            default = _tunable_default(fi)
            description = (getattr(fi, "description", None) if fi is not None else None) or None
            value = getattr(settings, key, None)
            if kind == "str" and isinstance(value, datetime):
                value = value.isoformat()  # Optional[datetime] fields travel as ISO strings
            if kind == "json":
                try:
                    value = json.dumps(value) if value is not None else None
                except (TypeError, ValueError):
                    value = None
                try:
                    default = json.dumps(default) if default is not None else None
                except (TypeError, ValueError):
                    default = None
            field: Dict[str, Any] = {
                "key": key,
                "value": value,
                "type": _KIND_TO_TYPE[kind],
                "default": default,
                "description": description,
                "liveness": settings_meta.field_metadata(
                    key,
                    pinned=pinned,
                    stored=stored,
                    data=liveness,
                    live_apply=live_apply,
                ),
            }
            for meta in ("min", "max", "step"):
                if meta in extras:
                    field[meta] = extras[meta]
            if kind == "enum":
                field["options"] = list(extras.get("options", []))
            fields.append(field)
        groups.append({"name": group_name, "fields": fields})
    return groups


def _settings_editor_payload(
    groups_spec: List[tuple], index_spec: Dict[str, tuple]
) -> Dict[str, Any]:
    """The complete ``GET /settings/*`` body for one editor — shared by all five.

    ``applies`` is no longer the hardcoded ``"next_daemon_restart"`` every
    editor used to return unconditionally. That string was true of a pure
    ``.env`` write and became a false blanket claim once ``runtime_flags`` could
    apply a change to the running process; it is now ROLLED UP from the fields
    this editor actually serves (``"immediately"`` / ``"next_daemon_restart"`` /
    ``"no_effect"`` / ``"env_pinned"`` when they all agree, else ``"mixed"``),
    with ``applies_counts`` giving the breakdown so a screen can say something
    honest about its own particular mix instead of one global sentence.
    """
    groups = _build_groups_payload(groups_spec)
    states = [
        f["liveness"]["applies"]
        for g in groups
        for f in g["fields"]
        if isinstance(f.get("liveness"), dict)
    ]
    return {
        **settings_meta.summarize_applies(states),
        "groups": groups,
        "env_drift": _tunables_env_drift(index_spec),
    }


def _validate_and_write_payload(
    values: Dict[str, Any],
    index_spec: Dict[str, tuple],
    *,
    confirm: Optional[Dict[str, str]] = None,
    actor: str = "pilots_api",
) -> Dict[str, Any]:
    """Validate ``values`` against ``index_spec`` (one editor's ``{key: (kind,
    extras)}`` scope — ``_TUNABLE_INDEX`` / ``_SENTIMENT_INDEX`` /
    ``_SECTOR_SELECTION_INDEX``) and write the accepted subset to ``.env``.
    Shared by every ``PUT /settings/*`` endpoint here.

    Per-key rejection reason tags (frontend branches on these, never on a
    message): ``unknown_key`` (outside this editor's scope), ``forbidden_key``
    (defensive: not an env_io writable non-secret, CONSTRAINT #3),
    ``expected_boolean`` / ``expected_number`` / ``expected_integer`` /
    ``expected_string`` / ``invalid_option`` / ``out_of_range`` /
    ``invalid_json`` (``kind == "json"`` only), plus the two confirmation tags
    below.

    For ``kind == "json"`` the accepted value kept in ``accepted`` (and echoed
    in ``written`` below) is the ORIGINAL STRING the caller submitted (only
    validated as parseable, never re-serialized) — it is parsed back to a
    native object immediately before handing it to
    ``env_io.write_many_atomic``, which — matching ``env_io._JSON_KEYS``'s own
    ``json.dumps(value)`` convention for ``SIGNAL_WEIGHTS``/
    ``CORS_ALLOWED_ORIGINS`` etc. — expects a native dict/list, not an
    already-encoded string (handing it a string would double-encode).

    ------------------------------------------------------------------
    Two behaviours this function gained, both load-bearing
    ------------------------------------------------------------------
    **1. Dangerous-key confirmation, scoped to writes through THIS function.**
    ``settings_keysets.DANGEROUS_KEYS`` fields accepted here (``ADVISORY_ONLY``,
    ``DRY_RUN``, ``ROBINHOOD_EXECUTION_MODE``, ``MACRO_REGIME_GATE_ENABLED``,
    ``FMP_BARS_ENABLED``, ``FMP_BARS_ADJUSTMENT``, ``CORS_ALLOWED_ORIGINS`` —
    the other 11 ``DANGEROUS_KEYS`` members are hand-set-only master switches
    never in ``env_io.ALLOWED_KEYS``, so they are already rejected as
    ``forbidden_key`` above and never reach this gate) now require the caller
    to echo the field's own name back in ``confirm``: ``{"values":
    {"ADVISORY_ONLY": false}, "confirm": {"ADVISORY_ONLY": "ADVISORY_ONLY"}}``.
    Missing -> ``confirmation_required``; present but not an exact match ->
    ``confirmation_mismatch``. Before this, five of those fields — including
    ``ADVISORY_ONLY``, the execution quarantine AGENTS.md §2 calls
    load-bearing safety infrastructure — were one ordinary ``PUT`` *through
    this function* away from ``false`` with no confirmation of any kind.
    Rejection is strictly PER KEY: a batch mixing an unconfirmed dangerous key
    with ordinary tunables still writes the ordinary ones (this repo's existing
    partial-success convention), so the gate cannot be worked around by
    bundling and cannot punish an unrelated edit.

    **This gate is scoped to writes through THIS function, but is no longer
    the only DANGEROUS_KEYS-confirming write path.** ``PUT
    /automation/execution-mode`` writes ``ADVISORY_ONLY`` (and, via
    ``shared.strategy_registry.set_active_mode``, ``DRY_RUN``/``PAPER_TRADING``)
    directly and predates this function; it now enforces the SAME echo-the-
    name contract independently, via its own ``_require_dangerous_
    confirmation`` (below) rather than routing through this one — a
    single-purpose atomic action doesn't fit this function's per-key,
    partial-success ``values``/``rejected`` shape. ``PAPER_TRADING`` became a
    ``DANGEROUS_KEYS`` member in the 2026-11 safety sweep (sw001), so it needs
    confirmation here; the execution-mode endpoint covers it with the
    ``DRY_RUN`` confirmation of the same mode change.

    **2. Live apply.** Every accepted key is still written to ``.env`` exactly
    as before (durable across restarts, unchanged). Additionally, a key the
    liveness classifier reports ``live_safe`` and that is NOT env-pinned is
    pushed onto THIS process's ``settings`` singleton via
    ``runtime_flags_writer.write_override``. The per-key ``applies`` reported
    back is the ACTUAL outcome of that attempt (``WriteResult.applies``), never
    the a-priori classification — if the writer refuses, or reports the field
    env-pinned, or is not installed at all, the response says so.
    """
    accepted: Dict[str, Any] = {}
    rejected: Dict[str, str] = {}
    for key, value in values.items():
        spec = index_spec.get(key)
        if spec is None:
            rejected[key] = "unknown_key"
            continue
        kind, extras = spec
        if key in env_io.SECRET_KEYS or key not in env_io.ALLOWED_KEYS:
            rejected[key] = "forbidden_key"
            continue

        if kind == "bool":
            if not isinstance(value, bool):
                rejected[key] = "expected_boolean"
                continue
            accepted[key] = value
        elif kind in ("float", "int"):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                rejected[key] = "expected_number"
                continue
            if isinstance(value, float) and not math.isfinite(value):
                rejected[key] = "expected_number"
                continue
            if kind == "int":
                if isinstance(value, float) and not value.is_integer():
                    rejected[key] = "expected_integer"
                    continue
                coerced: Any = int(value)
            else:
                coerced = float(value)
            lo, hi = extras.get("min"), extras.get("max")
            if (lo is not None and coerced < lo) or (hi is not None and coerced > hi):
                rejected[key] = "out_of_range"
                continue
            accepted[key] = coerced
        elif kind == "enum":
            if not isinstance(value, str):
                rejected[key] = "expected_string"
                continue
            if value not in extras.get("options", []):
                rejected[key] = "invalid_option"
                continue
            accepted[key] = value
        elif kind == "json":
            if not isinstance(value, str):
                rejected[key] = "expected_string"
                continue
            try:
                json.loads(value)
            except (TypeError, ValueError):
                rejected[key] = "invalid_json"
                continue
            accepted[key] = value
        else:
            if not isinstance(value, str):
                rejected[key] = "expected_string"
                continue
            accepted[key] = value

    # ---- dangerous-key confirmation gate (per key, never whole-request) ----
    # Runs AFTER type validation so a malformed dangerous value reports the
    # type problem rather than being masked by a confirmation complaint.
    for key in list(accepted):
        if not settings_meta.is_dangerous(key):
            continue
        echoed = (confirm or {}).get(key)
        if echoed is None:
            rejected[key] = "confirmation_required"
            accepted.pop(key)
        elif echoed != key:
            rejected[key] = "confirmation_mismatch"
            accepted.pop(key)

    if accepted:
        to_write: Dict[str, Any] = {}
        for key, value in accepted.items():
            kind, _extras = index_spec[key]
            to_write[key] = json.loads(value) if kind == "json" else value
        env_io.write_many_atomic(to_write)
        per_key_applies = _apply_live_overrides(to_write, actor=actor)
        store_conflict = _sync_store_overrides_after_env_write(
            to_write, per_key_applies, actor=actor
        )
    else:
        per_key_applies = {}
        store_conflict = None

    applied_now = sorted(
        k for k, v in per_key_applies.items() if v == settings_meta.APPLIES_IMMEDIATELY
    )
    note = _write_note(per_key_applies, applied_now)
    if store_conflict is not None:
        note += " " + store_conflict["message"]
    return {
        "written": accepted,
        "rejected": rejected,
        "per_key_applies": per_key_applies,
        **settings_meta.summarize_applies(list(per_key_applies.values())),
        # A restart is only genuinely required for the keys that did NOT apply
        # live. Reporting True unconditionally (as this endpoint used to) told
        # an operator to restart for a change that was already in force.
        "restart_required": any(
            v != settings_meta.APPLIES_IMMEDIATELY for v in per_key_applies.values()
        ),
        "restart_endpoint": "POST /daemon/restart",
        "note": note,
        # None, or {keys, reasons, message} for keys whose stored
        # runtime-flags override could not be brought in line with .env.
        "store_conflict": store_conflict,
    }


def _sync_store_overrides_after_env_write(
    to_write: Dict[str, Any], per_key_applies: Dict[str, str], *, actor: str
) -> Optional[Dict[str, Any]]:
    """Bring a stored runtime-flags override in line with the ``.env`` write.

    Precedence is shell env > runtime-flags store > ``.env``, so a ``.env``
    write of a key the store also holds is silently shadowed by the stored
    value (CLAUDE.md). A key ``_apply_live_overrides`` applied
    ``immediately`` already went through the store; every other written key
    goes through ``runtime_flags_writer.sync_override_after_env_write``,
    which rewrites an existing override (and does nothing when there is
    none). A stored override that could not be rewritten -- refused, a
    writer failure, or a shell pin that disagrees -- is returned as
    ``{"keys", "reasons", "message"}`` (the same shape as the execution-mode
    endpoint's ``store_conflict``) instead of being assumed away. ``None``
    when nothing conflicts. Never raises (CONSTRAINT #6); the ``.env`` write
    already happened and stands.
    """
    pending = [k for k in to_write if per_key_applies.get(k) != settings_meta.APPLIES_IMMEDIATELY]
    if not pending:
        return None
    conflicts: Dict[str, str] = {}
    try:
        import runtime_flags_writer  # noqa: PLC0415 - lazy, like _apply_live_overrides
    except Exception:  # noqa: BLE001 - writer not installed: its store is never read either
        return None
    for key in pending:
        value = to_write[key]
        try:
            result = runtime_flags_writer.sync_override_after_env_write(key, value, actor=actor)
        except Exception as exc:  # noqa: BLE001 - per key, never raised
            conflicts[key] = f"runtime-flags store sync failed ({type(exc).__name__})"
            continue
        if result is None:
            continue  # no stored override: the .env value is the one in force
        if not getattr(result, "ok", False):
            conflicts[key] = str(
                getattr(result, "reason", None) or "runtime-flags store write refused"
            )
        elif getattr(result, "applied_value", value) != value:
            conflicts[key] = "a shell environment variable pins this key to a different value"
    if not conflicts:
        return None
    keys = sorted(conflicts)
    logger.warning(
        "settings write: stored runtime-flags override not updated for %s; "
        "the stored value still wins over .env.", keys,
    )
    return {
        "keys": keys,
        "reasons": conflicts,
        "message": (
            "But the runtime-flags store still overrides "
            + ", ".join(keys)
            + ", so the .env value is NOT in force for "
            + ("it." if len(keys) == 1 else "them.")
        ),
    }


def _write_note(per_key_applies: Dict[str, str], applied_now: List[str]) -> str:
    """One honest sentence about what a PUT actually did.

    Deliberately NOT the old unconditional "settings is not patched in-process
    — restart the daemon to apply", which is now false for every ``live_safe``
    key. Says what happened to each half of the write.
    """
    if not per_key_applies:
        return "Nothing was written."
    pending = sorted(set(per_key_applies) - set(applied_now))
    if applied_now and not pending:
        return (
            "Saved to .env and applied to the running process — no restart "
            "needed."
        )
    if pending and not applied_now:
        return (
            "Saved to .env. The running process keeps the previous values until "
            "it restarts (POST /daemon/restart)."
        )
    return (
        f"Saved to .env. {len(applied_now)} applied to the running process "
        f"immediately; {len(pending)} take effect on the next restart "
        f"({', '.join(pending)})."
    )


def _apply_live_overrides(to_write: Dict[str, Any], *, actor: str) -> Dict[str, str]:
    """Push every ``live_safe``, non-env-pinned key onto the RUNNING process.

    Returns ``{key: applies}`` for every key in ``to_write`` — the ACTUAL
    outcome, not the a-priori classification. The ``.env`` write has already
    happened and is independent of everything here: this only decides whether
    the operator also has to restart to see the change.

    ``runtime_flags_writer`` is imported lazily and defensively. It is a
    separate, newer module and may legitimately be absent from a given
    checkout; when it is, every key honestly reports ``next_daemon_restart``,
    which is exactly what a ``.env``-only write means. That is the same
    fail-closed direction the rest of this feature takes: a key that is not
    live-applied is never REPORTED as live-applied.

    Never raises (CONSTRAINT #6) — a writer failure degrades one key to
    ``next_daemon_restart`` and leaves the durable ``.env`` write intact.
    """
    liveness = settings_meta.load_liveness()
    pinned = settings_meta.env_pinned_keys()
    out: Dict[str, str] = {}

    try:
        from runtime_flags_writer import write_override  # noqa: PLC0415 - lazy
    except Exception:  # noqa: BLE001 - module not installed in this checkout
        logger.info(
            "settings write: runtime_flags_writer unavailable; %d key(s) written "
            "to .env only and reported as taking effect on the next restart.",
            len(to_write),
        )
        return {key: settings_meta.APPLIES_NEXT_RESTART for key in to_write}

    for key, value in to_write.items():
        # live_apply=True is not an assumption here: the import above succeeded,
        # which is exactly the condition live_apply_available() reports on.
        applies = settings_meta.applies_for(
            key, pinned=pinned, data=liveness, live_apply=True
        )
        if applies != settings_meta.APPLIES_IMMEDIATELY:
            # Not live-safe, env-pinned, or no-op: nothing to apply. The static
            # answer IS the real one here, because we make it so by not writing.
            out[key] = applies
            continue
        try:
            result = write_override(key, value, actor=actor)
        except Exception as exc:  # noqa: BLE001 - dead-letter, per key
            logger.warning(
                "settings write: live apply of %s failed (%s); the .env write "
                "stands and the change takes effect on the next restart.",
                key,
                type(exc).__name__,
            )
            out[key] = settings_meta.APPLIES_NEXT_RESTART
            continue
        # Trust the writer's own verdict over our prediction. It knows things
        # the static classifier cannot (a refusal, a validation failure, an
        # env pin it observed at a different moment).
        reported = getattr(result, "applies", None)
        ok = getattr(result, "ok", False)
        if ok and reported in settings_meta.APPLIES_STATES:
            out[key] = reported
        elif reported == "refused" or not ok:
            reason = getattr(result, "reason", None)
            logger.warning(
                "settings write: live apply of %s was refused by "
                "runtime_flags_writer (%s); the .env write stands.",
                key,
                reason or "no reason given",
            )
            out[key] = settings_meta.APPLIES_NEXT_RESTART
        else:
            out[key] = settings_meta.APPLIES_NEXT_RESTART
    return out


# ---------------------------------------------------------------------------
# Dedicated Sentiment & Sector Selection Schemas
#
# Every key below is a REAL settings.py Field — verified against
# Settings.model_fields, not re-typed from memory. An earlier draft of this
# section invented plausible-sounding names (SENTIMENT_LOOKBACK_DAYS,
# REDDIT_ENABLED, GDELT_ENABLED, SECTOR_SELECTION_WEIGHTING_SCHEME, etc.) that
# do not exist anywhere in the codebase; since Settings' model_config has
# extra="ignore", writing one of those to .env would have been a SILENT NO-OP
# — the GUI would show "Saved to .env" while changing nothing. "Sector
# Selection" here is the semantic Related-Sector-Selection feature
# (data/sector_selection_heat.py, see settings.py's "A DIFFERENT feature from
# SECTOR_HEAT_* above" comment) that backs the existing SectorSelection.tsx
# screen — NOT a momentum/value/volatility factor rotation, which does not
# exist for sectors in this codebase.
# ---------------------------------------------------------------------------

_SENTIMENT_GROUPS = [
    (
        "Sentiment Ingestion Core",
        [
            ("SENTIMENT_INGESTION_ENABLED", "bool", {}),
            ("SENTIMENT_SOURCES", "str", {}),
            ("SENTIMENT_COMMENT_SOURCES", "str", {}),
            ("SENTIMENT_INGESTION_LOOKBACK_DAYS", "int", {"min": 1, "max": 90, "step": 1}),
            ("SENTIMENT_MAX_DOCUMENTS_PER_CYCLE", "int", {"min": 1, "max": 20000, "step": 1}),
            ("SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE", "float", {"min": 1.0, "max": 600.0, "step": 1.0}),
            ("SENTIMENT_CIRCUIT_BREAKER_THRESHOLD", "int", {"min": 1, "max": 20, "step": 1}),
        ],
    ),
    (
        "Sources — StockTwits, EDGAR, GDELT, Google News",
        [
            ("STOCKTWITS_ENABLED", "bool", {}),
            ("GOOGLE_NEWS_LOOKBACK_WINDOW", "str", {}),
            ("EDGAR_FULLTEXT_ENABLED", "bool", {}),
            ("EDGAR_FULLTEXT_FORMS", "str", {}),
            ("EDGAR_FULLTEXT_CHUNK_TOKENS", "int", {"min": 64, "max": 4096, "step": 64}),
            ("GDELT_MIN_REQUEST_INTERVAL_SECONDS", "float", {"min": 0.0, "max": 60.0, "step": 0.5}),
            ("GDELT_MAX_RETRIES", "int", {"min": 0, "max": 10, "step": 1}),
            ("GDELT_RETRY_BACKOFF_SECONDS", "float", {"min": 0.5, "max": 60.0, "step": 0.5}),
            ("GDELT_COOLDOWN_THRESHOLD", "int", {"min": 1, "max": 10, "step": 1}),
            ("GDELT_COOLDOWN_SECONDS", "float", {"min": 10.0, "max": 3600.0, "step": 10.0}),
        ],
    ),
    (
        "FinBERT & Catalyst Scoring",
        [
            ("FINBERT_ENABLED", "bool", {}),
            ("FINBERT_BATCH_SIZE", "int", {"min": 1, "max": 128, "step": 1}),
            ("FINBERT_SCORE_CACHE_ENABLED", "bool", {}),
            ("NEWS_LOOKBACK_DAYS", "int", {"min": 1, "max": 90, "step": 1}),
            ("SENTIMENT_SOCIAL_BLEND_WEIGHT", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
        ],
    ),
    (
        "AI Credibility Verification",
        [
            ("SENTIMENT_LLM_VERIFICATION_ENABLED", "bool", {}),
            ("SENTIMENT_LLM_VERIFICATION_PROVIDER", "enum", {"options": ["claude", "gemini", "openai", "none"]}),
            ("SENTIMENT_LLM_VERIFICATION_MAX_CALLS_PER_CYCLE", "int", {"min": 0, "max": 500, "step": 1}),
        ],
    ),
    (
        "Attention & Sector Heat",
        [
            ("SECTOR_HEAT_ENABLED", "bool", {}),
            ("SECTOR_HEAT_SMOOTHING_SIGMA", "float", {"min": 0.1, "max": 10.0, "step": 0.1}),
            ("SECTOR_HEAT_LOOKBACK_DAYS", "int", {"min": 1, "max": 90, "step": 1}),
            ("WIKIPEDIA_ATTENTION_ENABLED", "bool", {}),
            ("WIKIPEDIA_ATTENTION_LOOKBACK_DAYS", "int", {"min": 1, "max": 365, "step": 1}),
            ("PYTRENDS_ENABLED", "bool", {}),
        ],
    ),
]

_SENTIMENT_INDEX = {
    key: (kind, extras)
    for _group, _specs in _SENTIMENT_GROUPS
    for key, kind, extras in _specs
}

_PAPER_BROKER_GROUPS = [
    (
        "Paper Broker Configuration",
        [
            ("BROKER_BACKEND", "enum", {"options": ["fmp_paper"]}),
            ("FMP_PAPER_STARTING_CASH", "float", {"min": 0.0, "max": 10000000.0, "step": 1000.0}),
            ("PAPER_BROKER_WRITES_ENABLED", "bool", {}),
        ],
    ),
    (
        # The separate paper-lab ledger (execution/paper_lab_ledger.py). Bounds
        # mirror settings.py: starting cash gt=0, arm cash gt=0 (GUI min = one step).
        "Paper-lab ledger",
        [
            ("PAPER_LAB_LEDGER_ENABLED", "bool", {}),
            ("PAPER_LAB_STARTING_CASH", "float", {"min": 500.0, "max": 10000000.0, "step": 500.0}),
            ("PAPER_LAB_ARM_CASH", "float", {"min": 500.0, "max": 100000.0, "step": 500.0}),
            ("PAPER_LAB_START_DATE", "str", {}),
            # The lab sleeves (LabSleeveStep): on/off and the lab ledger's own
            # order rate (settings.py: ge=1, le=600).
            ("LAB_SLEEVES_ENABLED", "bool", {}),
            ("PAPER_LAB_MAX_ORDER_RATE_PER_MIN", "int", {"min": 1, "max": 600, "step": 1}),
        ],
    ),
    (
        # Study O1: option-chain recorder and no-cash shadow book
        # (execution/options_shadow.py). No orders.
        "Options shadow book",
        [
            ("OPTIONS_SHADOW_ENABLED", "bool", {}),
        ],
    ),
    (
        # The separate paper-sleeves ledger (execution/paper_sleeves_ledger.py,
        # 2026-12-01). Starting cash gt=0 (settings.py; GUI min = one step). The switch date is a
        # BOOTSTRAP key (.env + restart) and the DSN a secret: neither is here.
        "Paper sleeves ledger",
        [
            ("PAPER_SLEEVES_LEDGER_ENABLED", "bool", {}),
            ("PAPER_SLEEVES_STARTING_CASH", "float", {"min": 1000.0, "max": 10000000.0, "step": 1000.0}),
            # The sleeves' own order rate (settings.py: ge=1, le=600).
            ("PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN", "int", {"min": 1, "max": 600, "step": 1}),
        ],
    ),
    (
        # The agent paper test's own ledger (execution/paper_agent_ledger.py).
        # The DSN is a secret and not here. Bounds mirror settings.py.
        "Agent paper test",
        [
            ("AGENT_PAPER_ENABLED", "bool", {}),
            ("PAPER_AGENT_ARM_CASH", "float", {"min": 1000.0, "max": 1000000.0, "step": 1000.0}),
            ("PAPER_AGENT_MAX_ORDER_RATE_PER_MIN", "int", {"min": 1, "max": 600, "step": 1}),
        ],
    ),
    (
        "Extended-hours paper fills",
        [
            # Bounds mirror settings.py: spread gt=0, buffers ge=0, age gt=0.
            ("PAPER_EXT_MAX_SPREAD_BPS", "float", {"min": 0.5, "max": 1000.0, "step": 5.0}),
            ("PAPER_EXT_LIMIT_BUFFER_BPS", "float", {"min": 0.0, "max": 500.0, "step": 1.0}),
            ("PAPER_EXT_MAX_QUOTE_AGE_SECONDS", "float", {"min": 1.0, "max": 3600.0, "step": 10.0}),
            # Exits sell below the bid by this wider buffer (settings.py: ge=0, le=500).
            ("PAPER_EXT_EXIT_LIMIT_BUFFER_BPS", "float", {"min": 0.0, "max": 500.0, "step": 5.0}),
        ],
    ),
    (
        "Sleeve budgets",
        [
            ("FORWARD_TEST_SLEEVE_CASH", "float", {"min": 1.0, "max": 1000000.0, "step": 500.0}),
            ("MODULE_SLEEVE_CASH", "float", {"min": 1.0, "max": 1000000.0, "step": 500.0}),
            ("RULE_ARM_SLEEVE_CASH", "float", {"min": 1.0, "max": 1000000.0, "step": 500.0}),
        ],
    ),
]

_PAPER_BROKER_INDEX = {
    key: (kind, extras)
    for _group, _specs in _PAPER_BROKER_GROUPS
    for key, kind, extras in _specs
}

_SECTOR_SELECTION_GROUPS = [
    (
        "Related Sector Selection",
        [
            ("SECTOR_SELECTION_ENABLED", "bool", {}),
            ("SECTOR_SELECTION_TOP_N", "int", {"min": 1, "max": 11, "step": 1}),
            ("SECTOR_SELECTION_W1", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
            ("SECTOR_SELECTION_W2", "float", {"min": 0.0, "max": 1.0, "step": 0.05}),
            ("SECTOR_SELECTION_HEAT_LOOKBACK_DAYS", "int", {"min": 1, "max": 252, "step": 1}),
            ("SECTOR_SELECTION_HEAT_A", "float", {"min": 0.0, "max": 5.0, "step": 0.05}),
            ("SECTOR_SELECTION_HEAT_B", "float", {"min": 0.0, "max": 5.0, "step": 0.05}),
            ("SECTOR_SELECTION_HEAT_C", "float", {"min": 0.05, "max": 5.0, "step": 0.05}),
            ("SECTOR_SIMILARITY_EMBEDDER", "enum", {"options": ["sbert", "openai", "none"]}),
            ("SECTOR_SIMILARITY_MODEL", "str", {}),
            ("SECTOR_SIMILARITY_POOLING", "enum", {"options": ["max", "mean"]}),
        ],
    ),
]

_SECTOR_SELECTION_INDEX = {
    key: (kind, extras)
    for _group, _specs in _SECTOR_SELECTION_GROUPS
    for key, kind, extras in _specs
}

_FMP_GROUPS = [
    (
        "Client & Resiliency",
        [
            ("FMP_BASE_URL", "str", {}),
            ("FMP_TIMEOUT_SECONDS", "float", {"min": 1.0, "max": 120.0, "step": 1.0}),
            ("FMP_MIN_REQUEST_INTERVAL_SECONDS", "float", {"min": 0.0, "max": 60.0, "step": 0.05}),
            ("FMP_MAX_RETRIES", "int", {"min": 0, "max": 10, "step": 1}),
            ("FMP_RETRY_BACKOFF_SECONDS", "float", {"min": 0.1, "max": 60.0, "step": 0.5}),
            ("FMP_COOLDOWN_THRESHOLD", "int", {"min": 1, "max": 20, "step": 1}),
            ("FMP_COOLDOWN_SECONDS", "float", {"min": 1.0, "max": 3600.0, "step": 10.0}),
            ("FMP_FALLBACK_ENABLED", "bool", {}),
            ("FMP_MAX_SECONDS_PER_CYCLE", "float", {"min": 1.0, "max": 600.0, "step": 1.0}),
        ],
    ),
    (
        "Primary Feeds",
        [
            ("FMP_QUOTES_ENABLED", "bool", {}),
            ("FMP_QUOTES_REALTIME", "bool", {}),
            ("FMP_BARS_ENABLED", "bool", {}),
            ("FMP_BARS_ADJUSTMENT", "enum", {"options": ["dividend-adjusted", "light", "full", "non-split-adjusted"]}),
            ("FMP_FUNDAMENTALS_ENABLED", "bool", {}),
        ],
    ),
    (
        "Diagnostic & Supplement Feeds",
        [
            ("FMP_ANALYST_ENABLED", "bool", {}),
            ("FMP_ANALYST_REFRESH_HOURS", "int", {"min": 1, "max": 168, "step": 1}),
            ("FMP_EARNINGS_ENABLED", "bool", {}),
            ("FMP_EARNINGS_REFRESH_HOURS", "int", {"min": 1, "max": 168, "step": 1}),
            ("FMP_MACRO_ENABLED", "bool", {}),
            ("FMP_ECON_INDICATORS", "str", {}),
            ("FMP_ECON_CALENDAR_ENABLED", "bool", {}),
            ("FMP_INSIDER_ENABLED", "bool", {}),
            ("FMP_INSIDER_REFRESH_DAYS", "int", {"min": 1, "max": 30, "step": 1}),
            ("FMP_INSIDER_MIN_LAG_DAYS", "int", {"min": 0, "max": 90, "step": 1}),
            ("FMP_SECTOR_SNAPSHOT_ENABLED", "bool", {}),
            ("FMP_UNIVERSE_ENABLED", "bool", {}),
            ("FMP_NEWS_ENABLED", "bool", {}),
            ("FMP_NEWS_PAGE_LIMIT", "int", {"min": 1, "max": 1000, "step": 1}),
            ("FMP_NEWS_MAX_PAGES", "int", {"min": 1, "max": 1000, "step": 1}),
            ("FMP_PEERS_ENABLED", "bool", {}),
        ],
    ),
]

_FMP_INDEX = {
    key: (kind, extras)
    for _group, _specs in _FMP_GROUPS
    for key, kind, extras in _specs
}

@app.get("/settings/sentiment", dependencies=[Depends(require_read_token)])
def get_settings_sentiment() -> Dict[str, Any]:
    """Get sentiment & news ingestion configuration."""
    return _settings_editor_payload(_SENTIMENT_GROUPS, _SENTIMENT_INDEX)


@app.put(
    "/settings/sentiment",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
@app.patch(
    "/settings/sentiment",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
def put_settings_sentiment(body: TunablesUpdateRequest) -> Dict[str, Any]:
    """Update sentiment & news ingestion configuration in .env."""
    return _validate_and_write_payload(body.values, _SENTIMENT_INDEX, confirm=body.confirm)


@app.get("/settings/sector-selection", dependencies=[Depends(require_read_token)])
def get_settings_sector_selection() -> Dict[str, Any]:
    """Get sector selection configuration."""
    return _settings_editor_payload(_SECTOR_SELECTION_GROUPS, _SECTOR_SELECTION_INDEX)


@app.put(
    "/settings/sector-selection",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
@app.patch(
    "/settings/sector-selection",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
def put_settings_sector_selection(body: TunablesUpdateRequest) -> Dict[str, Any]:
    """Update sector selection configuration in .env."""
    return _validate_and_write_payload(body.values, _SECTOR_SELECTION_INDEX, confirm=body.confirm)


@app.get("/settings/paper-broker", dependencies=[Depends(require_read_token)])
def get_settings_paper_broker() -> Dict[str, Any]:
    return _settings_editor_payload(_PAPER_BROKER_GROUPS, _PAPER_BROKER_INDEX)

@app.put(
    "/settings/paper-broker",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
@app.patch(
    "/settings/paper-broker",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
def put_settings_paper_broker(body: TunablesUpdateRequest) -> Dict[str, Any]:
    return _validate_and_write_payload(body.values, _PAPER_BROKER_INDEX, confirm=body.confirm)


# A handful of the DANGEROUS_KEYS-tier fields are not plain booleans and
# need the same enum/json treatment their OTHER editors already give them
# (_FMP_GROUPS's own FMP_BARS_ADJUSTMENT entry, _TUNABLE_GROUPS's own
# CORS_ALLOWED_ORIGINS entry) -- inferring kind from the pydantic type
# annotation alone would render FMP_BARS_ADJUSTMENT and
# ROBINHOOD_EXECUTION_MODE as free-text inputs with no options constraint,
# which is precisely wrong for the two highest-risk string fields in the
# whole registry.
#
# The PAPER_PIPELINE_* numeric knobs (#1224/#1236) joined DANGEROUS_KEYS as
# ints/floats. Before they were listed here they fell through to "bool", so
# the Feature Flags screen drew ATR multiple 2.5 as an on/off switch and
# every numeric PUT was rejected `expected_boolean`. Their bounds mirror the
# settings.py Field(ge=, le=). `_feature_flag_spec` also derives a kind from
# the annotation for any future non-bool key, so a number never renders as a
# switch again (tests/test_pilots_api_feature_flags_kinds.py pins this).
_FEATURE_FLAGS_NON_BOOL_SPECS: Dict[str, tuple] = {
    "ROBINHOOD_EXECUTION_MODE": ("enum", {"options": ["off", "review", "live"]}),
    "DAEMON_AGENTIC_QUEUE_MODE": ("enum", {"options": ["off", "shadow", "primary"]}),
    # signals/dynamic_weights.py mode (a DANGEROUS_KEYS member, so it joins
    # this registry automatically); a str field, never an on/off switch.
    "DYNAMIC_SIGNAL_WEIGHTS_MODE": ("enum", {"options": ["off", "shadow", "on"]}),
    "FMP_BARS_ADJUSTMENT": (
        "enum",
        {"options": ["dividend-adjusted", "light", "full", "non-split-adjusted"]},
    ),
    "CORS_ALLOWED_ORIGINS": ("json", {}),
    "PAPER_PIPELINE_PROBE_WEIGHT": ("float", {"min": 0.0, "max": 0.05, "step": 0.005}),
    "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY": ("int", {"min": 0, "max": 100, "step": 1}),
    "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR": ("int", {"min": 0, "max": 100, "step": 1}),
    "PAPER_PIPELINE_ATR_STOP_MULTIPLE": ("float", {"min": 0.0, "max": 10.0, "step": 0.5}),
    "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS": ("int", {"min": 0, "max": 30, "step": 1}),
    "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS": ("int", {"min": 0, "max": 30, "step": 1}),
    "PAPER_PIPELINE_MAX_RUNUP_20D": ("float", {"min": 0.0, "max": 2.0, "step": 0.01}),
    # Optional[float]: None (served as null, an empty input) = use the shared
    # HMM_BEAR_MIN_SIZE_MULTIPLIER; written by rule-study auto-adoption (Stage 3).
    "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER": ("float", {"min": 0.0, "max": 1.0, "step": 0.05}),
    # Optional[datetime] (data/fmp_usage.py boost end): an ISO string; empty = no boost.
    "FMP_PLAN_BOOST_UNTIL": ("str", {}),
}


def _feature_flag_spec(key: str) -> tuple:
    """(kind, extras) for one Feature Flags key: the explicit spec above, else
    a kind derived from the Settings annotation (bool, int/float with the
    Field's ge/le bounds, a Literal as an enum). Unknown shapes stay "bool",
    the historical default for this registry."""
    explicit = _FEATURE_FLAGS_NON_BOOL_SPECS.get(key)
    if explicit is not None:
        return explicit
    field = Settings.model_fields.get(key)
    if field is None:
        return ("bool", {})
    annotation = field.annotation
    if annotation is bool:
        return ("bool", {})
    if typing.get_origin(annotation) is typing.Literal:
        return ("enum", {"options": [str(v) for v in typing.get_args(annotation)]})
    if annotation in (int, float):
        extras: Dict[str, Any] = {"step": 1} if annotation is int else {}
        for meta in field.metadata:
            if getattr(meta, "ge", None) is not None:
                extras["min"] = meta.ge
            if getattr(meta, "le", None) is not None:
                extras["max"] = meta.le
        return ("int" if annotation is int else "float", extras)
    return ("bool", {})


def _build_feature_flags_index():
    dangerous_specs = [
        (key, *_feature_flag_spec(key))
        for key in sorted(settings_keysets.DANGEROUS_KEYS | set(feature_flags.WRITE_GATE_REASONS))
    ]
    diagnostic_specs = [
        (key, *_feature_flag_spec(key))
        for key in sorted(feature_flags.DIAGNOSTIC_FLAG_REASONS)
    ]
    groups = [
        ("Write & Execution Gates", dangerous_specs),
        ("Diagnostic & Data Features", diagnostic_specs),
    ]
    index = {k: (knd, ext) for _, sps in groups for k, knd, ext in sps}
    return groups, index

_FEATURE_FLAGS_GROUPS, _FEATURE_FLAGS_INDEX = _build_feature_flags_index()

@app.get("/settings/feature-flags", dependencies=[Depends(require_read_token)])
def get_feature_flags_settings() -> Dict[str, Any]:
    """Return current values and metadata for every admin/write/execution
    gate and read-only diagnostic feature flag in one place -- the single,
    clearly-labeled Feature Flags screen. See pilots/feature_flags.py's
    module docstring for the three-tier registry this is built from."""
    return _settings_editor_payload(
        _FEATURE_FLAGS_GROUPS, _FEATURE_FLAGS_INDEX
    )

@app.put(
    "/settings/feature-flags",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
@app.patch(
    "/settings/feature-flags",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
def put_feature_flags_settings(body: TunablesUpdateRequest) -> Dict[str, Any]:
    """Update feature flags in .env. Gated by
    require_general_settings_writes_enabled -- matching every other
    /settings/* editor's PUT (not require_automation_writes_enabled, whose
    own docstring scopes it to the daemon interval and kill-switch resume
    specifically and says every sibling flag must not ride in on it)."""
    return _validate_and_write_payload(body.values, _FEATURE_FLAGS_INDEX, confirm=body.confirm)


@app.get("/settings/fmp", dependencies=[Depends(require_read_token)])
def get_settings_fmp() -> Dict[str, Any]:
    """Get Financial Modeling Prep (FMP) configuration."""
    return _settings_editor_payload(_FMP_GROUPS, _FMP_INDEX)


@app.put(
    "/settings/fmp",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
@app.patch(
    "/settings/fmp",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
def put_settings_fmp(body: TunablesUpdateRequest) -> Dict[str, Any]:
    """Update Financial Modeling Prep (FMP) configuration in .env."""
    return _validate_and_write_payload(body.values, _FMP_INDEX, confirm=body.confirm)


# ---------------------------------------------------------------------------
# Settings Reference (GET /settings/reference)
# ---------------------------------------------------------------------------


def _build_editable_at_index() -> Dict[str, str]:
    """Reverse-index mapping every setting key served across all the /settings/*
    editors to its canonical edit route. Built once at import time. Dedicated
    editors take precedence over the broader Tunables/Feature Flags screens."""
    editors: List[tuple[str, List[tuple]]] = [
        ("/settings/sentiment", _SENTIMENT_GROUPS),
        ("/settings/sector-selection", _SECTOR_SELECTION_GROUPS),
        ("/settings/paper-broker", _PAPER_BROKER_GROUPS),
        ("/settings/fmp", _FMP_GROUPS),
        ("/settings/feature-flags", _FEATURE_FLAGS_GROUPS),
        ("/settings/tunables", _TUNABLE_GROUPS),
    ]
    index: Dict[str, str] = {}
    for route, groups in editors:
        for _gname, specs in groups:
            for spec in specs:
                key = spec[0]
                if key not in index:
                    index[key] = route
    return index


_EDITABLE_AT_INDEX: Dict[str, str] = _build_editable_at_index()


class SettingsReferenceUpdateRequest(BaseModel):
    """Body for ``PUT``/``PATCH /settings/reference``. Same shape as
    :class:`TunablesUpdateRequest` (``values`` + ``confirm``) — this endpoint
    is not a new write mechanism, it is :func:`_validate_and_write_payload`
    scoped to :data:`_REFERENCE_WRITE_INDEX` instead of one of the other
    editors' hand-curated indexes."""

    values: Dict[str, Any] = Field(..., max_length=64)
    confirm: Dict[str, str] = Field(default_factory=dict, max_length=64)


def _infer_reference_field_type(fi: Any) -> str:
    """Infer wire type ('boolean' | 'number' | 'string') from a pydantic FieldInfo."""
    if fi is None:
        return "string"
    annotation = getattr(fi, "annotation", None)
    origin = getattr(typing, "get_origin", lambda x: None)(annotation)
    args = getattr(typing, "get_args", lambda x: ())(annotation)
    if origin is Union:
        args = [a for a in args if a is not type(None)]
        if len(args) == 1:
            annotation = args[0]
            origin = getattr(typing, "get_origin", lambda x: None)(annotation)
    if annotation is bool:
        return "boolean"
    if annotation in (int, float):
        return "number"
    return "string"


def _build_reference_write_index() -> Dict[str, tuple]:
    """Every non-secret, non-``no_op`` BOOLEAN field on ``Settings`` — the
    ``PUT``/``PATCH /settings/reference`` write scope, letting an operator
    toggle any real on/off flag directly from the Settings Reference screen
    rather than only the handful of fields a dedicated editor happens to also
    cover.

    DERIVED from live introspection (``Settings.model_fields`` +
    ``env_io.ALLOWED_KEYS`` + ``docs/settings_liveness.json``'s ``no_op``
    bucket), not hand-listed — mirroring this codebase's own established
    convention for a flag registry that must never silently miss a
    newly-added field (see ``pilots.feature_flags.FEATURE_FLAG_KEYS``
    inheriting ``settings_keysets.DANGEROUS_KEYS`` by import rather than by
    copy, for the identical reason). A brand-new boolean ``Settings`` field
    becomes toggleable here automatically, with zero code change in this
    function. Non-boolean fields are structurally excluded — even a
    maliciously/incorrectly crafted request body cannot write one through
    this endpoint, since ``_validate_and_write_payload`` rejects any key
    outside its ``index_spec`` as ``unknown_key`` before it ever inspects the
    submitted value.

    ``no_op`` fields (read nowhere in production code) are excluded on
    purpose, matching the caution applied when choosing which fields to
    promote into the ``_TUNABLE_GROUPS`` editor: a live-looking Toggle
    switch for a field that provably does nothing on write would be
    CONSTRAINT #4-adjacent — technically not a fabricated VALUE, but a
    fabricated IMPLICATION that the control does something. The GET response
    still reports these fields (``writable`` mirrors this same exclusion, see
    below) with their own honest "not read anywhere" callout instead of a
    toggle."""
    no_op_keys = settings_meta.load_liveness().get("no_op", frozenset())
    return {
        key: ("bool", {})
        for key, fi in Settings.model_fields.items()
        if key in env_io.ALLOWED_KEYS
        and _infer_reference_field_type(fi) == "boolean"
        and key not in no_op_keys
    }


_REFERENCE_WRITE_INDEX: Dict[str, tuple] = _build_reference_write_index()


@app.get("/settings/reference", dependencies=[Depends(require_read_token)])
def get_settings_reference() -> Dict[str, Any]:
    """Return all settings fields across the platform, domain-classified,
    with secret-masked values, pydantic descriptions, liveness metadata, and
    links to their dedicated editor route if editable."""
    model_fields = Settings.model_fields
    liveness = settings_meta.load_liveness()
    pinned = settings_meta.env_pinned_keys()
    stored = settings_meta.runtime_store_keys()
    live_apply = settings_meta.live_apply_available()

    fields: List[Dict[str, Any]] = []
    for key, fi in model_fields.items():
        is_secret = key in env_io.SECRET_KEYS
        if is_secret:
            category = "secret"
        elif key in env_io.EXCLUDED_FROM_GUI:
            category = "excluded"
        elif key in env_io.ALLOWED_KEYS:
            category = "allowed"
        else:
            category = "excluded"

        val = getattr(settings, key, None)
        if is_secret:
            value = "•••• (set)" if val else "(not set)"
        else:
            if isinstance(val, Path):
                value = str(val)
            else:
                try:
                    json.dumps(val)
                    value = val
                except (TypeError, ValueError):
                    value = str(val) if val is not None else None

        default_val = _tunable_default(fi)
        if isinstance(default_val, Path):
            default_val = str(default_val)
        else:
            try:
                json.dumps(default_val)
            except (TypeError, ValueError):
                default_val = str(default_val) if default_val is not None else None
        # A secret field's compile-time default must never be echoed in the
        # clear, even though `value` (the live value) already is masked above
        # — the field-level literal `Field(default=...)` is just as much a
        # potential credential as the running value would be (CONSTRAINT #3).
        if is_secret:
            default_val = "•••• (set)" if default_val else "(not set)"

        description = getattr(fi, "description", None) or None
        domain = settings_domains.KEY_DOMAIN.get(key, "Filesystem/Bootstrap")
        dangerous = key in settings_keysets.DANGEROUS_KEYS
        field_type = _infer_reference_field_type(fi)
        # True iff a bare boolean toggle on this screen actually writes
        # somewhere real — mirrors `_REFERENCE_WRITE_INDEX`'s own membership
        # test exactly (same two conditions), so this can never drift from
        # what the PUT endpoint below will actually accept.
        writable = key in _REFERENCE_WRITE_INDEX
        live_meta = settings_meta.field_metadata(
            key,
            pinned=pinned,
            stored=stored,
            data=liveness,
            live_apply=live_apply,
        )
        editable_at = _EDITABLE_AT_INDEX.get(key, None)

        fields.append({
            "key": key,
            "category": category,
            "value": value,
            "default": default_val,
            "type": field_type,
            "description": description,
            "domain": domain,
            "dangerous": dangerous,
            "writable": writable,
            "liveness": live_meta,
            "editable_at": editable_at,
        })

    return {
        "fields": fields,
        "total": len(fields),
        "domains": settings_domains.DOMAINS,
    }


@app.put(
    "/settings/reference",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
@app.patch(
    "/settings/reference",
    dependencies=[
        Depends(require_command_token),
        Depends(require_general_settings_writes_enabled),
    ],
)
def put_settings_reference(body: SettingsReferenceUpdateRequest) -> Dict[str, Any]:
    """Toggle any non-secret BOOLEAN ``Settings`` field on/off directly from
    the Settings Reference screen.

    Goes through the exact same shared :func:`_validate_and_write_payload`
    every other ``/settings/*`` editor already uses — the same
    ``DANGEROUS_KEYS`` typed-confirmation gate, the same bootstrap-key
    live-apply refusal, the same per-key liveness reporting — scoped to
    :data:`_REFERENCE_WRITE_INDEX` instead of a hand-curated editor group. A
    non-boolean field, a secret, or an excluded field is rejected as
    ``unknown_key``/``forbidden_key`` exactly as it would be on any other
    editor; nothing new is introduced here beyond the write scope itself."""
    return _validate_and_write_payload(body.values, _REFERENCE_WRITE_INDEX, confirm=body.confirm)


# ---------------------------------------------------------------------------
# Report Library (GET /reports, GET /reports/{name}) + Dead-Letter Queue
# (GET /dead-letter, POST /dead-letter/retry) — webapp parity gaps G5/G6.
#
# ``pilots/reports.py`` and ``pilots/dead_letter.py`` are new, dependency-light
# (stdlib + ``settings`` only) read helpers — see their own module docstrings.
# Imported LAZILY per function (matching ``shared.decision_log``/
# ``pilots.watchlist_writer`` elsewhere in this file) rather than added to the
# multi-line ``from pilots import (...)`` block above, so this block stays a
# self-contained append with no edit to that shared block.
# ---------------------------------------------------------------------------


def require_dead_letter_retry_enabled() -> None:
    """FAIL-CLOSED master-switch guard for ``POST /dead-letter/retry``. A
    DEDICATED flag (``settings.DEAD_LETTER_RETRY_ENABLED``), NOT any sibling
    ``require_*_writes_enabled`` flag: the endpoint triggers a REAL FULL
    orchestrator-daemon cycle (a fresh data fetch and a full pipeline run for
    the whole universe, including the broker step) — a materially different
    cost/risk than any existing flag was scoped for. Mirrors
    ``require_automation_writes_enabled`` — GUI-writable (as of 2026-08-08;
    ``shared/env_io.py`` ``ALLOWED_KEYS``, a ``DANGEROUS_KEYS`` member so the
    write needs typed confirmation), surfaced in the Feature Flags screen.
    ``GET /dead-letter`` is read-only and NOT gated by this flag
    (``require_read_token`` alone, matching every other GET here)."""
    if not settings.DEAD_LETTER_RETRY_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Dead-letter retry is disabled (DEAD_LETTER_RETRY_ENABLED=false).",
        )


class DeadLetterRetryRequest(BaseModel):
    """Body for ``POST /dead-letter/retry``. ``symbol`` names the dead-lettered
    entry the operator is retrying; it is validated by the endpoint against
    ``pilots.watchlist_writer._SYMBOL_RE`` (422 ``invalid_symbol``) and echoed
    back, but it does NOT influence what runs: the endpoint triggers one full
    orchestrator-daemon cycle over the whole universe, never a single-symbol
    run (see :func:`post_dead_letter_retry`)."""

    symbol: str = Field(..., min_length=1, max_length=16)


@app.get("/reports", dependencies=[Depends(require_read_token)])
def get_reports() -> Dict[str, Any]:
    """Manifest of every generated report file the Streamlit Report Library
    tab (``gui/panels/reports_library.py``) enumerates: the daily report, the
    two orchestrator dashboards, daily briefings (``briefing_*.md``), and
    validation reports (``*_validation_summary.json`` / ``validation_*.html``).

    Fail-open read (``require_read_token``), mirroring every other GET here.
    Reuses THIS module's own ``_reports_dir()`` (validation files only —
    briefings/dashboards/the daily report all resolve off
    ``settings.OUTPUT_DIR`` directly, matching every other reader in this
    file) so tests can point it at a fixture dir the same way they already do
    for ``GET /strategy/health`` and ``GET /strategy/validation-trend``.
    Never 500s — an empty universe degrades to ``reports: []`` plus an
    honest ``reason`` (CONSTRAINT #6)."""
    from pilots import reports as reports_reader

    return reports_reader.list_reports(reports_dir=_reports_dir())


@app.get("/reports/{name}", dependencies=[Depends(require_read_token)])
def get_report_content(name: str) -> Dict[str, Any]:
    """Content for one report file: markdown text (a briefing), HTML text
    (the daily report / an orchestrator dashboard / a validation HTML
    report), or a parsed JSON object (a validation summary).

    SECURITY: ``name`` is resolved ONLY against the manifest
    ``pilots.reports.get_report_content`` itself builds by globbing the real
    report directories (see that function's docstring) — this handler never
    joins the client-supplied ``name`` onto a filesystem path. Mirrors
    ``pilots.commands.resolve_command``'s identical discipline for
    ``POST /jobs``'s command execution. A ``name`` absent from that manifest
    — including any ``../`` traversal attempt, which can never match a real
    globbed basename — 404s honestly rather than attempting a read."""
    from pilots import reports as reports_reader

    result = reports_reader.get_report_content(name, reports_dir=_reports_dir())
    if result is None:
        raise HTTPException(status_code=404, detail=f"No report named {name!r}.")
    return result


@app.get("/dead-letter", dependencies=[Depends(require_read_token)])
def get_dead_letter() -> Dict[str, Any]:
    """The last pipeline run's dead-letter queue (failed symbols) —
    ``output/dead_letter.json``, rewritten by the pipeline's
    ``StrategyEvalStep`` (``pipeline/production_steps.py``) each time a daemon
    cycle reaches that step — nothing else writes it.

    Fail-open read (``require_read_token``). ``retry_enabled`` mirrors the
    ``writable`` convention used elsewhere (``GET /strategy/matrix``,
    ``GET /agentic/discovery``) so the PWA can hide/disable the Retry control
    before the operator hits a 403 on ``POST /dead-letter/retry``. Never
    500s — a missing/corrupt file degrades to ``entries: []`` with an honest
    ``reason`` and ``is_clean: null`` (CONSTRAINT #6; ``null``, not ``true``,
    since "no run has completed yet" is not the same claim as "the last run
    was clean")."""
    from pilots import dead_letter as dead_letter_reader

    payload = dead_letter_reader.read_dead_letter()
    payload["retry_enabled"] = bool(settings.DEAD_LETTER_RETRY_ENABLED)
    return payload


_DEAD_LETTER_RETRY_NOTE = (
    "Queued one FULL orchestrator-daemon cycle - not a retry of {symbol} alone. "
    "The whole tracked universe (held positions, watchlist and discovered "
    "symbols) is re-run, exactly as POST /automation/run would; the old "
    "per-symbol retry was never truly per-symbol either, it merged {symbol} "
    "with the held and discovered symbols. The dead-letter list does not "
    "change until that cycle finishes: a cycle is what rewrites "
    "dead_letter.json (only the daemon's strategy-evaluation step writes it), "
    "and {symbol} drops off only if it evaluates cleanly this time. Unlike the "
    "old advisory-only retry, a cycle is a full pipeline run - it also "
    "rewrites the state snapshot and, depending on DAEMON_AGENTIC_QUEUE_MODE "
    "and the paper-trading settings, the execution queue and paper orders."
)


@app.post(
    "/dead-letter/retry",
    dependencies=[
        Depends(require_command_token),
        Depends(require_dead_letter_retry_enabled),
    ],
)
def post_dead_letter_retry(body: DeadLetterRetryRequest) -> JSONResponse:
    """Re-run the pipeline after a dead-lettered symbol by triggering ONE FULL
    orchestrator-daemon cycle (``shared.daemon_client.trigger_run()``, via
    :func:`trigger_automation_run` — so single-flight, kill-switch and auth
    enforcement, and the error -> HTTP mapping in ``_TRIGGER_ERROR_STATUS``,
    are shared with ``POST /automation/run`` rather than re-implemented).

    This is NOT a single-symbol run and never was: the previous implementation
    spawned ``main.py`` with ``WATCHLIST=<symbol>``, which was merged with the
    held and discovered symbols, and it could not clear a dead-letter entry
    because ``output/dead_letter.json`` is only ever rewritten by the daemon's
    ``StrategyEvalStep``. The symbol is therefore validated (422
    ``invalid_symbol`` against ``pilots.watchlist_writer._SYMBOL_RE``) and
    echoed back, but it does not influence what is triggered —
    ``trigger_run()`` is called with no arguments. A cycle is a full pipeline
    run (state snapshot, and — depending on ``DAEMON_AGENTIC_QUEUE_MODE`` and
    the paper-trading settings — the execution queue and paper orders), unlike
    the old advisory-only subprocess; the response ``note`` says so.

    Sits behind ``require_command_token`` STACKED with the dedicated
    ``require_dead_letter_retry_enabled`` master switch (same "auth tier AND
    feature flag" pattern as ``PUT /strategy/modules`` / ``POST
    /agentic/watch``).

    Does not wait for the cycle to finish. Success (HTTP 200)::

        {"symbol": str, "run_id": str | None, "applies": "immediately",
         "note": str}

    ``applies: "immediately"`` means the cycle is queued now; the dead-letter
    list itself only changes when that cycle completes (poll
    ``GET /dead-letter`` / the run status). Failures are passed through from
    :func:`trigger_automation_run` unchanged: 409 ``already_running`` (with
    the in-flight ``run_id``), 423 ``kill_switch_active`` (with the reason),
    503 for ``command_disabled`` / ``unauthorized`` / ``unavailable`` /
    ``network_error`` / ``unexpected_response`` (``unauthorized`` and
    ``command_disabled`` return the identical generic body so a caller can
    never learn which side's token is misconfigured)."""
    from pilots.watchlist_writer import _SYMBOL_RE

    symbol = body.symbol.strip().upper()
    if not _SYMBOL_RE.match(symbol):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_symbol",
                "message": f"{symbol!r} is not a valid ticker shape.",
            },
        )

    triggered = trigger_automation_run()
    if triggered.status_code >= 300:
        # 409 / 423 / 503: the exact response /automation/run would send.
        return triggered
    try:
        raw_run_id = json.loads(triggered.body).get("run_id")
    except (TypeError, ValueError, AttributeError):
        raw_run_id = None
    return JSONResponse(
        content={
            "symbol": symbol,
            # None, never a placeholder, if the daemon did not report an id.
            "run_id": raw_run_id if isinstance(raw_run_id, str) else None,
            "applies": "immediately",
            "note": _DEAD_LETTER_RETRY_NOTE.format(symbol=symbol),
        }
    )


# =============================================================================
# Prompt Registry (webapp parity gap G4) — pilots/prompt_registry.py wraps
# prompt_registry.registry.get_registry(). Self-contained block, appended at
# the end of the file per this repo's multi-agent collision protocol (other
# agents append their own new endpoints elsewhere in this same file
# concurrently on separate branches — appending here avoids a merge conflict
# on a shared line range near the top of the file).
#
# GET /prompts and GET /prompts/{id} are fail-open reads (require_read_token
# alone, matching every other GET on this API). PUT /prompts/pin changes
# WHICH PROMPT TEXT THE PLATFORM ACTUALLY RUNS -- a real behavioral change,
# not a config tunable -- so it sits behind BOTH the fail-closed command
# token (require_command_token, i.e. FOLLOW_API_TOKEN) AND a NEW dedicated
# master flag (require_prompt_registry_writes_enabled ->
# settings.PROMPT_REGISTRY_WRITES_ENABLED), mirroring
# require_strategy_writes_enabled's exact reasoning. `sync`/`verify`/
# `rollback`/`diff` are deliberately NOT new endpoints here -- they are
# already CLI-drivable via POST /jobs {job_type: "command", params:
# {command: "prompt_registry", subcommand: "sync"|"verify"|"rollback"|"diff"}}
# (see pilots/commands.py + cli_introspect/command_manifest.json), so building
# a bespoke HTTP path for them would duplicate existing, tested capability.
# =============================================================================

from pilots import prompt_registry as prompt_registry_reader  # noqa: E402


def require_prompt_registry_writes_enabled() -> None:
    """FAIL-CLOSED master-switch guard for ``PUT /prompts/pin`` (pins/clears a
    prompt ID's entry in ``PROMPT_REGISTRY_PINS`` -> ``.env``). A DEDICATED
    flag (``settings.PROMPT_REGISTRY_WRITES_ENABLED``), NOT
    ``STRATEGY_WRITES_ENABLED``/``GENERAL_SETTINGS_WRITES_ENABLED``/any other
    sibling flag: pinning a prompt version changes WHICH PROMPT TEXT THE
    PLATFORM ACTUALLY RUNS, its own risk class distinct from a numeric
    tunable or a signal weight, and must not ride in on a flag scoped to a
    different concern. Mirrors ``require_strategy_writes_enabled`` exactly —
    GUI-writable (as of 2026-08-08) (absent from BOTH ``gui/env_io.py``'s
    ``ALLOWED_KEYS`` and ``SECRET_KEYS``), surfaced in the Feature Flags screen.
    ``GET /prompts`` and ``GET /prompts/{id}`` are read-only and NOT gated by
    this flag (``require_read_token`` alone, matching ``GET /strategy/matrix``
    and every other GET on this API)."""
    if not settings.PROMPT_REGISTRY_WRITES_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Prompt Registry writes are disabled (PROMPT_REGISTRY_WRITES_ENABLED=false).",
        )


class PromptPinRequest(BaseModel):
    """Body for ``PUT /prompts/pin``. ``version=None`` CLEARS any existing pin
    for ``prompt_id`` (resolves to remote latest / cache / baseline again on
    the next daemon restart) rather than pinning it — a single endpoint covers
    both the Streamlit tab's "Set pin" and "Clear pin" actions. Auto-rollback
    (pin to the previous cached version) is a client-side computation: fetch
    ``GET /prompts`` for the cached-version count / current pin, then call
    this endpoint with the desired older version — no separate rollback
    endpoint exists here (see this block's module-level comment)."""

    prompt_id: str = Field(..., min_length=1)
    version: Optional[str] = Field(default=None, min_length=1)


@app.get("/prompts", dependencies=[Depends(require_read_token)])
def get_prompts() -> Dict[str, Any]:
    """Every known prompt ID with its resolved version, source, pinned state,
    and cached-version count (ports ``gui/panels/prompt_registry.py``'s
    "Registered prompts" table). Fail-open read, mirroring every other GET on
    this API. Never 500s — a disabled/unconstructible registry degrades to
    ``{"enabled": ..., "prompts": [], "reason": "..."}`` (CONSTRAINT #6).

    Adds two API-layer fields to the pure reader's payload — ``writable``
    (tracks ``PROMPT_REGISTRY_WRITES_ENABLED``, so the PWA can disable the
    pin/clear-pin UI instead of a surprise 403) and ``note`` — mirroring
    ``GET /strategy/matrix``'s identical ``writable``/``note`` addition over
    its own pure reader's payload."""
    payload = prompt_registry_reader.list_prompts()
    writable = bool(settings.PROMPT_REGISTRY_WRITES_ENABLED)
    payload["writable"] = writable
    payload["note"] = (
        "Pins persist to .env and apply on the next daemon restart."
        if writable
        else "Pin writes are disabled (PROMPT_REGISTRY_WRITES_ENABLED=false)."
    )
    return payload


@app.get("/prompts/{prompt_id}", dependencies=[Depends(require_read_token)])
def get_prompt(prompt_id: str, version: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    """The resolved body for one prompt ID — the full resolution chain when
    ``?version=`` is omitted, or one specific version (a cached version
    string, or the literal ``"baseline"``) when provided. Fail-open read. The
    client computes a unified diff between two versions itself from two calls
    to this endpoint — no server-side diff endpoint exists (the plan's own
    decision to keep the surface minimal: a diff is trivial to produce
    client-side once both bodies are in hand).

    ``found: false`` (never a 404 — an unknown prompt ID / version is an
    honest, structurally-expected outcome on this endpoint, not an error) is
    returned with a ``reason`` when nothing resolves."""
    return prompt_registry_reader.get_prompt_body(prompt_id, version=version)


def _current_prompt_pins() -> Dict[str, str]:
    """Merge base for ``PUT /prompts/pin``: the pins already in ``.env``.

    The endpoint writes ``.env`` only and never patches ``settings``, so the
    in-process ``settings.PROMPT_REGISTRY_PINS`` is stale after the first pin;
    merging onto it made a second pin (before a restart) silently drop the
    first (docs/known_issues/prompt_pin_second_write_drops_first_2026_11.md).
    Falls back to ``settings`` when ``.env`` has no value or an unparseable /
    non-dict one."""
    try:
        raw = env_io.get_value("PROMPT_REGISTRY_PINS", "")
        if raw and raw.strip():
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items()}
    except Exception as exc:  # noqa: BLE001 - fall back to the live view
        logger.warning("prompts pin: could not read .env pins (%s); using settings.", type(exc).__name__)
    return dict(settings.PROMPT_REGISTRY_PINS or {})


@app.put(
    "/prompts/pin",
    dependencies=[
        Depends(require_command_token),
        Depends(require_prompt_registry_writes_enabled),
    ],
)
def put_prompts_pin(body: PromptPinRequest) -> Dict[str, Any]:
    """Pin (or, when ``version`` is omitted, clear the pin for) one prompt ID
    in ``PROMPT_REGISTRY_PINS`` -> ``.env`` via ``shared.env_io.write_setting``.

    Fail-closed command token (``require_command_token``, i.e.
    ``FOLLOW_API_TOKEN``) STACKED with the dedicated
    ``PROMPT_REGISTRY_WRITES_ENABLED`` master flag
    (``require_prompt_registry_writes_enabled``) — same "auth tier AND
    feature flag" pattern as ``PUT /strategy/modules``. A pin-set request is
    verified to actually resolve (manifest / disk cache / the ``"baseline"``
    keyword) BEFORE being persisted — pinning to a version that doesn't exist
    anywhere would silently degrade every future resolution for this ID down
    to the sentinel string, so that returns 422 ``version_not_found`` instead.

    The merge base for the OTHER prompt IDs' pins is read from
    ``settings.PROMPT_REGISTRY_PINS`` (the live process's view — the same
    source ``GET /prompts`` reads via the registry singleton it was
    constructed from) rather than re-reading ``.env`` directly, matching every
    other multi-key JSON ``.env`` writer in this file. Like every other
    ``.env`` write here this does NOT patch the running ``settings``
    singleton, so ``applies`` is always ``"next_daemon_restart"`` and the
    echoed ``pins``/``version`` reflect the REQUEST BODY merged onto that base
    — NOT a re-read of ``settings`` after the write (which would return the
    stale pre-write values and read as a failed write)."""
    prompt_id = body.prompt_id.strip()
    if not prompt_id:
        raise HTTPException(
            status_code=422,
            detail={"error": "invalid_prompt_id", "message": "prompt_id must not be empty."},
        )

    pins: Dict[str, str] = _current_prompt_pins()

    if body.version is None:
        pins.pop(prompt_id, None)
        note = f"Pin cleared for {prompt_id!r}. Saved to .env; effective on next daemon restart."
    else:
        resolved = prompt_registry_reader.get_prompt_body(prompt_id, version=body.version)
        if not resolved.get("found"):
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "version_not_found",
                    "message": (
                        f"Version {body.version!r} of {prompt_id!r} not found in the "
                        "manifest, disk cache, or committed baseline."
                    ),
                },
            )
        pins[prompt_id] = body.version
        note = (
            f"Pinned {prompt_id!r} -> {body.version!r}. Saved to .env; effective on "
            "next daemon restart."
        )

    env_io.write_setting("PROMPT_REGISTRY_PINS", pins)
    # Keep a stored runtime-flags override in step (it would beat .env).
    try:
        import runtime_flags_writer  # noqa: PLC0415 - lazy

        synced = runtime_flags_writer.sync_override_after_env_write(
            "PROMPT_REGISTRY_PINS", pins, actor="pilots_api:prompts_pin",
        )
        if synced is not None and not synced.ok:
            logger.warning(
                "prompts pin: written to .env, but the stored runtime-flags "
                "override could not be updated (%s).", synced.reason,
            )
    except Exception as exc:  # noqa: BLE001 - store sync failure is non-fatal
        logger.warning("prompts pin: store-override sync failed (%s).", type(exc).__name__)

    return {
        "prompt_id": prompt_id,
        "version": body.version,
        "pins": pins,
        "applies": "next_daemon_restart",
        "note": note,
    }


class RagQueryRequest(BaseModel):
    query: str


@app.post(
    "/rag/query",
    dependencies=[
        Depends(require_command_token),
        Depends(require_rag_query_enabled),
    ],
)
def post_rag_query(body: RagQueryRequest) -> Dict[str, Any]:
    """Portfolio-aware RAG query -- the first production caller of
    ``agents/rag_orchestrator.py::run_rag_query`` (previously wired to
    nothing but that module's own ``__main__`` block).

    Fail-closed command token (``require_command_token``, i.e.
    ``FOLLOW_API_TOKEN``) STACKED with the dedicated
    ``RAG_QUERY_API_ENABLED`` master flag (``require_rag_query_enabled``) —
    the same "auth tier AND feature flag" pattern as ``PUT /strategy/modules``
    / ``PUT /llm/setting``, required here because this calls a real, paid LLM
    provider (via ``llm/router.py::get_rationale_provider``), exactly the
    risk class ``api/data_api.py``'s ``_require_ai_generation_enabled`` gates
    on the Data API.

    ``run_rag_query`` never raises (dead-letter safe by its own design) --
    it returns an honest descriptive string for every degraded case
    (langgraph/qdrant/sentence-transformers missing, no LLM provider
    configured, an LLM call failure) and only an empty string on a genuine
    internal exception. ``available`` is ``False`` (and ``analysis`` is
    ``None``, never a fabricated placeholder -- CONSTRAINT #4) ONLY in that
    empty-string case; every other string -- including the degraded-mode
    messages -- is passed through verbatim as honest, human-readable status
    text, not something this endpoint tries to reinterpret."""
    query = body.query.strip()
    if not query:
        raise HTTPException(
            status_code=422,
            detail={"error": "empty_query", "message": "query must not be empty."},
        )

    analysis = run_rag_query(query)
    return {
        "query": query,
        "analysis": analysis if analysis else None,
        "available": bool(analysis),
    }


class PaperBrokerResetRequest(BaseModel):
    # NaN/Infinity rejected with a 422 (docs/known_issues/pilots_api_nonfinite_request_bodies_2026_11.md).
    model_config = ConfigDict(allow_inf_nan=False)

    cash: Optional[float] = Field(default=None, gt=0)


class EquityOrderRequestModel(BaseModel):
    # NaN/Infinity rejected with a 422 (docs/known_issues/pilots_api_nonfinite_request_bodies_2026_11.md).
    model_config = ConfigDict(allow_inf_nan=False)

    symbol: str
    side: Optional[str] = "buy"
    quantity: Optional[float] = None
    dollar_amount: Optional[float] = None
    order_type: Optional[str] = "market"
    limit_price: Optional[float] = None
    isLive: bool = False
    # Idempotency key: a retried / double-tapped ticket with the same id fills
    # once (PaperAccountStore.apply_fill no-ops on an already-FILLED id).
    client_order_id: Optional[str] = Field(default=None, max_length=64)


class RollOrderRequest(BaseModel):
    symbol: str
    close_legs: List[Dict[str, Any]]
    open_legs: List[Dict[str, Any]]
    limit_price: Optional[float] = None
    contracts: Optional[int] = 1
    order_type: Optional[str] = "market"
    is_live: Optional[bool] = False


#: ``?ledger=`` on the Paper Broker read routes: "main" (default, the main FMP
#: paper account, response unchanged), "lab" (the separate paper-lab ledger,
#: execution/paper_lab_ledger.py) or "sleeves" (the separate paper-sleeves
#: ledger, execution/paper_sleeves_ledger.py). Any other value is a 422.
#: "agent" (the agent-test ledger) is accepted only to be refused with its
#: reason (pilots/paper_broker.py::AGENT_LEDGER_WITHHELD): the account route
#: returns it as ``error``, the list routes as a 503.
PaperLedgerParam = Literal["main", "lab", "sleeves", "agent"]


def _ledger_unavailable_503(what: str, exc: Exception) -> HTTPException:
    """A lab or sleeves ledger that cannot be read is a 503 with its honest reason."""
    return HTTPException(status_code=503, detail=f"{what} unavailable: {exc}")


@app.get("/pilots/paper-broker/account", dependencies=[Depends(require_read_token)])
def get_paper_broker_account(ledger: PaperLedgerParam = Query("main")) -> Dict[str, Any]:
    """Paper account totals (pilots/paper_broker.py::get_account). Never 500s: a
    failure is all-None numbers with ``error`` set, never a fabricated 0.
    ``?ledger=lab`` / ``?ledger=sleeves`` read the paper-lab / paper-sleeves
    ledger and add its configuration."""
    try:
        from pilots.paper_broker import get_account
        # The main call is exactly today's (no new argument).
        return get_account() if ledger == "main" else get_account(ledger)
    except Exception as exc:  # noqa: BLE001 -- honest unavailable shape, never a 500
        logger.warning("GET /pilots/paper-broker/account failed: %s", exc)
        body = {"equity": None, "cash": None, "buying_power": None, "unpriced_symbols": None,
                "error": f"paper account unavailable: {type(exc).__name__}: {exc}"}
        if ledger != "main":
            body["ledger"] = ledger
        return body

@app.get("/pilots/paper-broker/positions", dependencies=[Depends(require_read_token)])
def get_paper_broker_positions(ledger: PaperLedgerParam = Query("main")) -> List[Dict[str, Any]]:
    """Open paper positions (``?ledger=lab`` / ``?ledger=sleeves``: that ledger's). A read
    failure is a 503, never an empty list (which would claim "no positions")."""
    try:
        from pilots.paper_broker import LedgerUnavailable, get_positions
        try:
            return get_positions() if ledger == "main" else get_positions(ledger)
        except LedgerUnavailable as exc:
            raise _ledger_unavailable_503("paper positions", exc) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 -- 503, never a fabricated empty list
        logger.warning("GET /pilots/paper-broker/positions failed: %s", exc)
        raise HTTPException(
            status_code=503, detail=f"paper positions unavailable: {type(exc).__name__}: {exc}",
        ) from exc

@app.get("/pilots/paper-broker/orders", dependencies=[Depends(require_read_token)])
def get_paper_broker_orders(
    status: Optional[str] = None, limit: int = Query(100, ge=1, le=1000),
    ledger: PaperLedgerParam = Query("main"),
) -> List[Dict[str, Any]]:
    """Recent paper orders with their session (order_kind / order time) and fill quote
    (``?ledger=lab`` / ``?ledger=sleeves``: that ledger's). A read failure is a 503,
    never an empty list (which would claim "no orders")."""
    try:
        from pilots.paper_broker import LedgerUnavailable, get_orders
        try:
            if ledger == "main":
                return get_orders(status=status, limit=limit)
            return get_orders(status=status, limit=limit, ledger=ledger)
        except LedgerUnavailable as exc:
            raise _ledger_unavailable_503("paper orders", exc) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 -- 503, never a fabricated empty list
        logger.warning("GET /pilots/paper-broker/orders failed: %s", exc)
        raise HTTPException(
            status_code=503, detail=f"paper orders unavailable: {type(exc).__name__}: {exc}",
        ) from exc

@app.get("/pilots/paper-broker/closed-trades", dependencies=[Depends(require_read_token)])
def get_paper_broker_closed_trades(
    symbol: Optional[str] = None, limit: int = Query(100, ge=1, le=1000),
    ledger: PaperLedgerParam = Query("main"),
) -> List[Dict[str, Any]]:
    """Realized-PnL history for flattened/expired/rolled paper positions, with
    each trade's entry and exit session (``?ledger=lab`` / ``?ledger=sleeves``:
    that ledger's). A read failure is a 503, never an empty list (which would claim
    "no closed trades")."""
    try:
        from pilots.paper_broker import LedgerUnavailable, get_closed_trades
        try:
            if ledger == "main":
                return get_closed_trades(symbol=symbol, limit=limit)
            return get_closed_trades(symbol=symbol, limit=limit, ledger=ledger)
        except LedgerUnavailable as exc:
            raise _ledger_unavailable_503("paper closed trades", exc) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 -- 503, never a fabricated empty list
        logger.warning("GET /pilots/paper-broker/closed-trades failed: %s", exc)
        raise HTTPException(
            status_code=503, detail=f"paper closed trades unavailable: {type(exc).__name__}: {exc}",
        ) from exc

@app.get("/pilots/paper-broker/session", dependencies=[Depends(require_read_token)])
def get_paper_broker_session() -> Dict[str, Any]:
    """The paper session clock now (pre / regular / post / closed / unknown) from
    the OFFLINE NYSE calendar (no FMP call), its window, the live PAPER_EXT_*
    settings and today's ext_* entry-decision skips (pilots/paper_sessions.py,
    15 s cache). A sync ``def`` so FastAPI runs it in its threadpool. Never 500s."""
    try:
        from pilots.paper_sessions import compute_session_status
        return compute_session_status()
    except Exception as exc:  # noqa: BLE001 -- honest unknown shape, never a 500
        logger.warning("GET /pilots/paper-broker/session failed: %s", exc)
        try:
            from pilots.paper_sessions import session_status_fallback
            return session_status_fallback(exc)
        except Exception:  # noqa: BLE001 -- the module itself failed to import
            reason = f"session status unavailable: {type(exc).__name__}: {exc}"
            return {"generated_at": datetime.now(timezone.utc).isoformat(), "state": "unknown",
                    "session": None, "window_start": None, "window_end": None, "reason": reason,
                    "clock_source": "offline_calendar",
                    "settings": {"max_spread_bps": None, "limit_buffer_bps": None,
                                 "max_quote_age_seconds": None, "exit_limit_buffer_bps": None},
                    "ext_skips_today": None, "ext_skips_error": reason,
                    "ext_skips_scope": "main_pipeline entry decisions only"}

@app.get("/pilots/paper-broker/portfolio", dependencies=[Depends(require_read_token)])
def get_paper_broker_portfolio() -> Dict[str, Any]:
    """Paper portfolio workbench: exposure, owners, movers, concentration,
    realized and the main_pipeline track record (pilots/paper_portfolio.py).
    Never 500s: a failure is the empty shape with ``error`` set."""
    try:
        from pilots.paper_portfolio import compute_portfolio
        return compute_portfolio()
    except Exception as exc:  # noqa: BLE001 -- honest empty shape, never a 500
        logger.warning("GET /pilots/paper-broker/portfolio failed: %s", exc)
        try:
            from pilots.paper_portfolio import portfolio_fallback
            return portfolio_fallback(exc)
        except Exception:  # noqa: BLE001 -- the helper itself failed to import
            return {"generated_at": datetime.now(timezone.utc).isoformat(),
                    "error": f"paper portfolio unavailable: {type(exc).__name__}: {exc}",
                    "account": None, "unrealized_pl": None, "unpriced_positions": 0,
                    "positions": [], "owners": [], "contributors": [], "detractors": [],
                    "concentration": {"largest": None, "top5_pct": None, "multi_owner_symbols": []},
                    "realized": {"trades": 0, "realized_pnl": None, "wins": 0, "losses": 0,
                                 "win_rate": None, "by_close_reason": [],
                                 "main_pipeline": {"trades": 0, "realized_pnl": None, "win_rate": None}},
                    "track_record": {"closed": None, "target": None, "reason": "unavailable"}}

@app.get("/pilots/paper-broker/risk", dependencies=[Depends(require_read_token)])
def get_paper_broker_risk() -> Dict[str, Any]:
    """What the main_pipeline paper book is betting on: sector shares, joint
    sensitivities to stocks, Treasury prices and credit, independent bets,
    groups that move together, and how many recent entries a working
    correlation limit would have stopped (pilots/paper_book_risk.py).
    Descriptive only. A sync ``def`` (threadpool). Never 500s."""
    from pilots.paper_book_risk import book_risk_fallback, compute_book_risk
    try:
        return compute_book_risk()
    except Exception as exc:  # noqa: BLE001 -- honest empty shape, never a 500
        logger.warning("GET /pilots/paper-broker/risk failed: %s", exc)
        return book_risk_fallback(exc)

# ── BE-2: corporate actions + today changes ──
@app.get("/pilots/paper-broker/corporate-actions", dependencies=[Depends(require_read_token)])
def get_paper_broker_corporate_actions(limit: int = Query(100, ge=1, le=500)) -> Dict[str, Any]:
    """Applied paper corporate actions (splits / cash dividends) with their
    per-position effects, plus the attention rows (main ledger, read-only;
    pilots/paper_corporate_actions_view.py). A missing table is
    ``available: false`` + reason, an empty one ``available: true`` with empty
    lists. A sync ``def`` (threadpool). Never 500s."""
    try:
        from pilots.paper_corporate_actions_view import get_corporate_actions_view
        return get_corporate_actions_view(limit=limit)
    except Exception as exc:  # noqa: BLE001 -- honest empty shape, never a 500
        logger.warning("GET /pilots/paper-broker/corporate-actions failed: %s", exc)
        return {"available": False, "actions": [], "attention": [],
                "reason": f"corporate actions unavailable: {type(exc).__name__}: {exc}"}


@app.get("/today/changes", dependencies=[Depends(require_read_token)])
def get_today_changes(since: Optional[str] = Query(None, max_length=64),
                      limit: int = Query(50, ge=1, le=200)) -> Dict[str, Any]:
    """"Since you last looked" change feed for the Today cockpit: corporate
    actions, partial fills, stuck exits, rule adoptions/rollbacks and agentic
    cycle/review, newest first, ``ts: null`` standing rows last
    (pilots/today_changes.py). ``since`` defaults to now-24h, clamped to
    >= now-7d; a bad value falls back and is said in ``notes``. Each source
    degrades alone (``sources``). A sync ``def``. Never 500s."""
    try:
        from pilots.today_changes import get_today_changes as _changes
        return _changes(since=since, limit=limit)
    except Exception as exc:  # noqa: BLE001 -- honest empty shape, never a 500
        logger.warning("GET /today/changes failed: %s", exc)
        reason = f"today changes unavailable: {type(exc).__name__}: {exc}"
        now = datetime.now(timezone.utc).isoformat()
        return {"generated_at": now, "since": None, "needs_attention_count": None,
                "attention_complete": False, "events": [], "sources": {}, "notes": [reason]}
# ── end BE-2 ──


@app.get("/pilots/paper-broker/positions/{symbol}/detail", dependencies=[Depends(require_read_token)])
def get_paper_broker_position_detail(symbol: str) -> Dict[str, Any]:
    """Every open leg of ``symbol`` across owners, its ATR stop (main_pipeline
    longs), sector, stored price history, orders and closed trades. A symbol
    not held now is 200 with ``legs: []``. Never 500s."""
    try:
        from pilots.paper_portfolio import compute_position_detail
        return compute_position_detail(symbol)
    except Exception as exc:  # noqa: BLE001 -- honest empty shape, never a 500
        logger.warning("GET /pilots/paper-broker/positions/%s/detail failed: %s", symbol, exc)
        try:
            from pilots.paper_portfolio import detail_fallback
            return detail_fallback(symbol, exc)
        except Exception:  # noqa: BLE001
            reason = f"position detail unavailable: {type(exc).__name__}: {exc}"
            return {"generated_at": datetime.now(timezone.utc).isoformat(),
                    "symbol": str(symbol or "").upper(), "error": reason, "legs": [],
                    "net_qty": 0.0, "net_value": None, "sector": None, "sector_reason": reason,
                    "price_history": None, "price_history_reason": reason,
                    "orders": [], "closed_trades": []}

@app.get("/pilots/paper-broker/trades/{trade_id}/retrospective", dependencies=[Depends(require_read_token)])
def get_paper_broker_trade_retrospective(trade_id: int) -> dict[str, Any]:
    """Single composed trade retrospective record with entry context, excursion metrics, and calibration.

    M1 blinding (operator answer 5): a module-sleeve trip entered after M1's
    cutoff keeps this shape with its outcome, excursion, exit context and
    outcome-derived narrative withheld (``outcome_withheld`` says why) until
    M1's read is frozen; a failed blinding check withholds every module trip
    (``pilots/m1_blind.py``)."""
    from pilots.m1_blind import redact_retrospective
    from pilots.retrospective_composer import RetrospectiveComposer
    composer = RetrospectiveComposer()
    record = composer.compose_trade_retrospective(trade_id=trade_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Paper trade {trade_id} not found")
    return redact_retrospective(record)

@app.get("/pilots/paper-broker/retrospective/insights", dependencies=[Depends(require_read_token)])
def get_paper_broker_retrospective_insights(
    limit: int = Query(100, ge=1, le=1000),
    symbol: str | None = None,
    strategy_id: str | None = None,
) -> dict[str, Any]:
    """Batch retrospective insights strictly partitioned by cohort with zero blended metrics.

    M1 blinding (operator answer 5): until M1's read is frozen, module-sleeve
    trips entered after M1's cutoff are left out of every cohort, with or
    without a ``strategy_id`` filter; ``m1_withheld_trips`` counts them and
    ``m1_withheld_reason`` says why (``pilots/m1_blind.py``, fail closed)."""
    from pilots.m1_blind import drop_withheld, insights_blinding_fields, withhold_check
    from pilots.retrospective_composer import RetrospectiveComposer
    from pilots.retrospective_insights import generate_batch_retrospective_insights
    composer = RetrospectiveComposer()
    records = composer.compose_retrospectives_batch(symbol=symbol, strategy_id=strategy_id, limit=limit)
    check, info = withhold_check()
    records, n_withheld = drop_withheld(records, check)
    payload = generate_batch_retrospective_insights(
        composed_records=records,
        limit=limit,
        paper_store=composer.paper_store,
    )
    payload.update(insights_blinding_fields(n_withheld, info))
    return payload

@app.get("/pilots/paper-broker/bridge/metrics", dependencies=[Depends(require_read_token)])
def get_paper_broker_bridge_metrics() -> dict[str, Any]:
    """Completeness and reliability metrics for the paper-to-transactions bridge."""
    from data.paper_account_store import PaperAccountStore
    # readonly=True: this is a pure GET read -- a write-mode store runs real
    # schema/data side effects at construction time (Base.metadata.create_all,
    # seeding a funded PaperAccount row, a migration that can outright raise
    # on a partially-migrated DB) that don't belong behind this endpoint, and
    # it makes get_bridge_completeness_metrics()'s own readonly cold-start
    # honesty branch reachable here.
    store = PaperAccountStore(readonly=True, shared_engine=True)
    return store.get_bridge_completeness_metrics()


@app.post("/pilots/paper-broker/reset", dependencies=[Depends(require_command_token), Depends(require_paper_broker_writes_enabled)])
def post_paper_broker_reset(body: Optional[PaperBrokerResetRequest] = None) -> Dict[str, Any]:
    from data.paper_account_store import PaperAccountStore, UnresolvedUnverifiedCloses
    store = PaperAccountStore()
    starting_cash = body.cash if body and body.cash is not None else None
    try:
        store.reset_account(starting_cash=starting_cash)
    except UnresolvedUnverifiedCloses as exc:
        # Nothing was reset: an unresolved unverified close would re-enter
        # Kelly once its paper row is deleted (batch review #6, item 1).
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    acc = store.get_account()
    return {"status": "ok", "message": "Paper account reset", "cash": acc.cash}

@app.post("/pilots/paper-broker/order", dependencies=[Depends(require_command_token), Depends(require_paper_broker_writes_enabled)])
def post_paper_broker_equity_order(body: EquityOrderRequestModel) -> Dict[str, Any]:
    """Execute a manual equity paper order (Paper Broker Quick Trade)."""
    from pilots.paper_broker import execute_equity_order
    return execute_equity_order(
        symbol=body.symbol,
        side=body.side or "buy",
        quantity=body.quantity,
        dollar_amount=body.dollar_amount,
        order_type=body.order_type or "market",
        limit_price=body.limit_price,
        is_live=body.isLive,
        client_order_id=body.client_order_id,
    )


@app.get("/pilots/execution/pending", dependencies=[Depends(require_read_token)])

def get_live_trade_pending() -> Dict[str, Any]:
    from pilots.live_trade_proposals import get_pending_proposals
    return {"proposals": get_pending_proposals()}

@app.post(
    "/pilots/execution/{token}/approve",
    dependencies=[
        Depends(require_command_token),
        Depends(require_live_trade_approval_enabled),
    ],
)
def post_live_trade_approve(token: str) -> Dict[str, Any]:
    from execution.live_trade_proposals_store import (
        LiveTradeProposalAlreadyDecidedError,
        LiveTradeProposalNotFoundError,
        LiveTradeProposalStore,
    )
    from pilots.live_trade_proposals import _serialize

    store = LiveTradeProposalStore()
    try:
        proposal = store.approve_proposal(token, approved_by="operator")
    except LiveTradeProposalNotFoundError:
        raise HTTPException(status_code=404, detail="not_found")
    except LiveTradeProposalAlreadyDecidedError:
        raise HTTPException(status_code=409, detail="already_decided")
    return _serialize(proposal)

@app.post(
    "/pilots/execution/{token}/reject",
    dependencies=[
        Depends(require_command_token),
        Depends(require_live_trade_approval_enabled),
    ],
)
def post_live_trade_reject(token: str) -> Dict[str, Any]:
    from execution.live_trade_proposals_store import (
        LiveTradeProposalAlreadyDecidedError,
        LiveTradeProposalNotFoundError,
        LiveTradeProposalStore,
    )
    from pilots.live_trade_proposals import _serialize

    store = LiveTradeProposalStore()
    try:
        proposal = store.reject_proposal(token, approved_by="operator")
    except LiveTradeProposalNotFoundError:
        raise HTTPException(status_code=404, detail="not_found")
    except LiveTradeProposalAlreadyDecidedError:
        raise HTTPException(status_code=409, detail="already_decided")
    return _serialize(proposal)
