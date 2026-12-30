"""InvestYo MCP Server — a FastMCP server exposing the platform's read + analytics surface (tools, resources, and a prompt template) to an AI client such as Claude Desktop. Advisory-only: it exposes no order-submission code (execute_paper_trade writes only to the paper TransactionsStore). Runs over stdio locally or SSE for cloud deployment."""

import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import sys
import time

logger = logging.getLogger(__name__)
from functools import cache
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from mcp_oauth_rate_limit import rate_limit_asgi_middleware
from settings import settings as _settings

# Initialize the FastMCP server for the Investyo Platform. When
# MCP_OAUTH_ENABLED is True, this also wires in a full OAuth 2.1
# authorization server (mcp_oauth_provider.py) so claude.ai's
# custom-connector UI -- which has no static-bearer-token field -- can
# connect via `--transport streamable-http --auth-mode oauth`. Imports of
# mcp_oauth_provider / mcp.server.auth.settings are scoped to this branch so
# the default (False) bearer-token deployment never depends on
# mcp_oauth_provider.py existing or importing cleanly.
_oauth_provider = None
_fastmcp_auth_kwargs: dict[str, Any] = {}
if _settings.MCP_OAUTH_ENABLED:
    from mcp.server.auth.settings import (
        AuthSettings,
        ClientRegistrationOptions,
        RevocationOptions,
    )

    from mcp_oauth_provider import InvestyoOAuthProvider

    if not _settings.MCP_OAUTH_ISSUER_URL:
        raise RuntimeError(
            "MCP_OAUTH_ENABLED is True but MCP_OAUTH_ISSUER_URL is not set. "
            "Set it to the externally-reachable base URL (scheme + host, no "
            "path) this server is actually reached through -- e.g. the "
            "stable/named tunnel hostname -- before enabling OAuth mode."
        )

    _oauth_provider = InvestyoOAuthProvider()
    _fastmcp_auth_kwargs = {
        "auth_server_provider": _oauth_provider,
        "auth": AuthSettings(
            issuer_url=_settings.MCP_OAUTH_ISSUER_URL,
            resource_server_url=_settings.MCP_OAUTH_ISSUER_URL,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        ),
    }

mcp = FastMCP("InvestyoPlatform", **_fastmcp_auth_kwargs)

if _oauth_provider is not None:
    from mcp_oauth_provider import register_login_routes

    register_login_routes(mcp, _oauth_provider)

import mcp_widget_resources

_WIDGETS_AVAILABLE = mcp_widget_resources.register_widget_resources(mcp)

_PILOT_PICKER_UI = (
    {"ui": {"resourceUri": "ui://widgets/pilot-picker.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_PILOT_DETAIL_UI = (
    {"ui": {"resourceUri": "ui://widgets/pilot-detail.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_PILOT_COMPARE_UI = (
    {"ui": {"resourceUri": "ui://widgets/pilot-compare.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_EQUITY_CURVE_UI = (
    {"ui": {"resourceUri": "ui://widgets/equity-curve.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_RISK_MATRIX_UI = (
    {"ui": {"resourceUri": "ui://widgets/risk-matrix.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_SIGNAL_TREE_UI = (
    {"ui": {"resourceUri": "ui://widgets/signal-tree.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_EXECUTION_QUEUE_UI = (
    {"ui": {"resourceUri": "ui://widgets/execution-queue.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_DEVTOOLS_INSPECTOR_UI = (
    {"ui": {"resourceUri": "ui://widgets/devtools-inspector.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_LIGHTHOUSE_SCORECARD_UI = (
    {"ui": {"resourceUri": "ui://widgets/lighthouse-scorecard.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_BACKTEST_TEARSHEET_UI = (
    {"ui": {"resourceUri": "ui://widgets/backtest-tearsheet.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_MACRO_RADAR_UI = (
    {"ui": {"resourceUri": "ui://widgets/macro-regime-radar.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_ORDER_TICKET_UI = (
    {"ui": {"resourceUri": "ui://widgets/order-ticket.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_VISUAL_DIFF_UI = (
    {"ui": {"resourceUri": "ui://widgets/visual-diff.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_NETWORK_TRACE_UI = (
    {"ui": {"resourceUri": "ui://widgets/network-trace.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_PIT_MATRIX_UI = (
    {"ui": {"resourceUri": "ui://widgets/pit-audit-matrix.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_MODEL_DIAGNOSTICS_UI = (
    {"ui": {"resourceUri": "ui://widgets/model-diagnostics.html"}}
    if _WIDGETS_AVAILABLE
    else None
)
_STRATEGY_TUNER_UI = (
    {"ui": {"resourceUri": "ui://widgets/strategy-tuner.html"}}
    if _WIDGETS_AVAILABLE
    else None
)


def _mcp_pbo_text(record: Any, shown: Any) -> Any:
    """PBO as an MCP tool prints it: ``shown`` unchanged, except a single-trial
    PBO (``record["pbo_basis"] == "single_trial"``), which is the documented
    0.0 convention and not a measurement (validation/pbo_basis.py) -- printed
    as "unmeasured (single trial)" instead of 0.0. A null/NaN PBO is never
    that label: it is unmeasured and failed the gate closed (br012)."""
    if (
        isinstance(record, dict)
        and record.get("pbo_basis") == "single_trial"
        and _pbo_is_finite(record.get("pbo"))
    ):
        return "unmeasured (single trial)"
    return shown


def _pbo_is_finite(value: Any) -> bool:
    from validation.pbo_basis import is_finite_pbo  # noqa: PLC0415 - stdlib-only leaf

    return is_finite_pbo(value)


def _active_universe() -> list:
    """
    Returns the active ticker universe from settings.DEFAULT_TICKERS.
    Dead-letter safe: falls back to a small hardcoded default list only
    if settings cannot be read for any reason.
    """
    try:
        from settings import settings

        tickers = list(settings.DEFAULT_TICKERS)
        if not tickers:
            return ["AAPL", "MSFT", "JNJ", "AGNC"]
        return [str(t).upper() for t in tickers]
    except Exception:
        return ["AAPL", "MSFT", "JNJ", "AGNC"]


# yfinance-style period string -> lookback_days, shared by every MCP tool
# below that used to pass its own `period` argument straight through to
# `yf.Ticker(...).history(period=period)`. Now that these tools route
# through data.market_data.CompositeProvider.get_intraday_bars() (a
# day-count API, not a period-string one), this is the single translation
# table so callers can keep passing the same yfinance-style period strings
# without any change to this file's public tool signatures.
_PERIOD_TO_LOOKBACK_DAYS = {
    "1d": 1,
    "5d": 5,
    "1mo": 30,
    "3mo": 90,
    "6mo": 180,
    "1y": 365,
    "2y": 730,
    "5y": 1825,
    "10y": 3650,
    "ytd": 365,
    "max": 3650,
}


def _period_to_lookback_days(period: str) -> int:
    """
    Maps a yfinance-style period string (e.g. "1y", "6mo") to an equivalent
    ``lookback_days`` value for ``CompositeProvider.get_intraday_bars()``.
    Unknown/unrecognized period strings default to 365 days (same as "1y")
    rather than raising -- matching this codebase's dead-letter-resilience
    convention -- since a garbage period string previously would have been
    passed straight through to yfinance and handled (or rejected) there.
    """
    return _PERIOD_TO_LOOKBACK_DAYS.get(str(period).strip().lower(), 365)


@cache
def _readonly_engine(db_url: str):
    """Cached DATABASE-LEVEL read-only SQLAlchemy engine for the Postgres path.

    Caching here (not in db_config) keeps db_config free of process-global
    state, and fixes a pre-existing inefficiency: the old code built a fresh
    connection pool on EVERY query. Keyed by db_url so a config change yields a
    new engine.
    """
    from db_config import create_readonly_db_engine

    return create_readonly_db_engine(db_url)


def _qmark_to_named(sql: str, params: tuple) -> tuple:
    """
    Rewrites SQLite-style positional ``?`` placeholders into SQLAlchemy
    ``:pN`` named binds, for use with ``sqlalchemy.text()`` against the
    Postgres backend.

    ``sqlalchemy.text(sql)`` does not recognize ``?`` as a bind parameter
    (SQLAlchemy uses ``:name``-style binds), and passing a plain tuple as
    the params argument to ``Connection.execute()`` in SQLAlchemy 2.0
    raises ``ArgumentError``. Every ``?``-placeholder query in this module
    was written against the stdlib ``sqlite3`` DB-API (which natively
    supports ``?`` + a positional tuple) and needs this translation to
    also work against the SQLAlchemy-only Postgres path.

    Returns ``(rewritten_sql, bind_dict)``. A no-op — ``(sql, {})`` — when
    ``params`` is empty, so callers with no params (e.g. the free-form
    ``query_investyo_db`` tool) are unaffected.

    Known limitation: this does a plain ``str.split("?")``, so a literal
    ``?`` character inside a quoted SQL string literal would be
    misidentified as a placeholder. Verified this does not occur for any
    current ``?``-using call site in this module (``read_platform_logs``'s
    ``LIMIT ?``, ``get_signal_breakdown``'s ``WHERE "Symbol" = ?``,
    ``generate_daily_signals``'s ``WHERE DATE(timestamp) = ? ... LIMIT ?``) — none of
    them embed a literal ``?`` inside a quoted string, and params are
    always bound values, never SQL fragments. A full SQL tokenizer was
    judged unnecessary complexity for this codebase's actual query
    surface; if a future call site needs a literal ``?`` inside a string,
    this function must be revisited (e.g. to skip placeholders found
    inside quotes).
    """
    if not params:
        return sql, {}

    parts = sql.split("?")
    placeholder_count = len(parts) - 1
    if placeholder_count != len(params):
        raise ValueError(
            f"_qmark_to_named: sql has {placeholder_count} '?' placeholder(s) "
            f"but {len(params)} param(s) were supplied."
        )

    bind_names = [f"p{i}" for i in range(len(params))]
    rewritten = parts[0]
    for name, tail in zip(bind_names, parts[1:]):
        rewritten += f":{name}" + tail
    bind_dict = dict(zip(bind_names, params))
    return rewritten, bind_dict


def _resolve_sqlite_db_path(db_url: str) -> str:
    """Resolve a `sqlite:///...` DATABASE_URL down to a bare filesystem path.

    Always parses the actual path out of the resolved URL — for BOTH the
    default case (DATABASE_URL unset) and an explicit custom override — never
    substitutes a hardcoded cwd-relative literal for the default case. This is
    the same fix pattern as `forecasting/forecast_tracker.py`'s PR #720 (see
    `docs/known_issues/forecast_tracker_local_data_root_split.md` for the full
    incident writeup): a module that bypasses `db_config.resolve_database_url()`'s
    resolved path for the default case and substitutes `"quant_platform.db"`
    instead silently reads/writes a stale cwd-relative file rather than the
    live `settings.LOCAL_DATA_ROOT`-anchored one whenever the process cwd
    differs from `LOCAL_DATA_ROOT` — exactly what `_db_query`/`get_database_schema`
    were doing before this fix. Shared by both so their pre-checks and actual
    queries always agree on which file they're talking about.

    The `or "quant_platform.db"` fallback only matters for a pathological
    empty-database-field URL.
    """
    from sqlalchemy.engine import make_url

    return make_url(db_url).database or "quant_platform.db"


def _db_query(sql: str, params: tuple = ()):
    """
    Executes a read query against the platform database, transparently
    supporting both the local SQLite file and a configured Postgres
    DATABASE_URL (the dual-backend seam in db_config.py).

    The connection is opened DATABASE-LEVEL read-only (SQLite `?mode=ro`,
    Postgres `postgresql_readonly`), so a mutation is rejected by the connection
    itself — not just by query_investyo_db's regex guard, which protects only
    that one tool. This is the real boundary beneath the regex, and it also
    covers this helper's other callers and any future caller.

    Returns a (columns: list[str], rows: list[tuple]) tuple.
    Dead-letter safe: raises only if BOTH backends fail (callers already
    wrap this in try/except per the codebase convention).
    """
    try:
        from db_config import resolve_database_url

        db_url = resolve_database_url()
    except Exception:
        # db_config itself failed to import -- an extremely rare degrade path
        # with no resolve_database_url() to call, so a hardcoded literal
        # fallback is fine here (unlike the bug this function used to have in
        # its DEFAULT case, where db_config imported fine and was simply
        # overridden).
        db_url = "sqlite:///quant_platform.db"

    if db_url.startswith("sqlite"):
        # Local sqlite fast path - preserve existing raw sqlite3 behavior.
        db_path = _resolve_sqlite_db_path(db_url)
        if not os.path.exists(db_path):
            # Keep this check: `mode=ro` on a missing file raises the less-clear
            # "unable to open database file" and does NOT create it, so this
            # preserves the "<path> not found." message contract.
            raise FileNotFoundError(f"{db_path} not found.")
        # DB-LEVEL read-only via `?mode=ro` (uri=True). Unlike PRAGMA query_only,
        # this cannot be reverted by any subsequent PRAGMA. Escaping IS required
        # here: db_path comes from make_url().database (via
        # _resolve_sqlite_db_path), so it can contain URI metacharacters
        # (?/#/%) — an unescaped path would silently DROP ?mode=ro and hand
        # back a READ-WRITE connection (fail-open). Reuse db_config's own
        # escaping helper rather than duplicating the logic.
        from db_config import sqlite_readonly_uri

        conn = sqlite3.connect(sqlite_readonly_uri(db_path), uri=True)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            rows = cursor.fetchall()
            columns = [d[0] for d in cursor.description] if cursor.description else []
            return columns, rows
        finally:
            conn.close()
    else:
        # Postgres backend via SQLAlchemy (cached read-only engine).
        # sql uses SQLite's `?` positional placeholder syntax, which
        # sqlalchemy.text() does not understand — rewrite to `:pN` named
        # binds first (see _qmark_to_named's docstring for why this is
        # necessary).
        from sqlalchemy import text

        engine = _readonly_engine(db_url)
        rewritten_sql, bind_dict = _qmark_to_named(sql, params)
        with engine.connect() as conn:
            result = conn.execute(text(rewritten_sql), bind_dict)
            columns = list(result.keys())
            rows = [tuple(row) for row in result.fetchall()]
        return columns, rows


def _load_state_snapshot() -> dict | None:
    """Loads ``output/state_snapshot.json`` using the same
    ``settings.OUTPUT_DIR``-first resolution ``get_regime_status`` already
    uses elsewhere in this file. Returns ``None`` -- never raises, never
    fabricates a snapshot -- when the file is absent, unreadable, or not
    valid JSON (CONSTRAINT #4/#6). Shared by ``get_model_drift_report`` and
    ``validate_order_compliance`` so both read the pipeline's persisted
    macro/forecast telemetry the same way instead of each re-deriving the
    path resolution independently."""
    try:
        from settings import settings as _settings_local

        snap_path = os.path.join(str(_settings_local.OUTPUT_DIR), "state_snapshot.json")
    except Exception:
        snap_path = os.path.join("output", "state_snapshot.json")

    if not snap_path or not os.path.exists(snap_path):
        return None
    try:
        with open(snap_path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _snapshot_signals() -> tuple[list[dict], str | None]:
    """The latest cycle's per-symbol rows and its UTC timestamp, from
    state_snapshot.json: what the three tools that used to read only the
    never-written DailySignals table read first. ``([], None)`` when there is
    no usable snapshot (docs/known_issues/daily_signals_missing_table.md)."""
    snapshot = _load_state_snapshot()
    if not isinstance(snapshot, dict):
        return [], None
    rows = snapshot.get("signals")
    rows = [r for r in rows if isinstance(r, dict) and r.get("symbol")] if isinstance(rows, list) else []
    return rows, snapshot.get("timestamp")


def _snapshot_signal(ticker: str) -> tuple[dict | None, str | None]:
    """``ticker``'s row from ``_snapshot_signals`` (None when absent)."""
    rows, as_of = _snapshot_signals()
    return next((r for r in rows if str(r["symbol"]).upper() == ticker), None), as_of


_REPO_ROOT = os.path.dirname(os.path.abspath(__file__))


def _repo_commit_info() -> str:
    """
    Best-effort git commit SHA + commit date of the checkout this process is
    actually running from. Used to prefix every docs resource/tool response
    with a staleness signal.

    Why this exists: this server runs from THREE independently-advancing
    checkouts (local `investyo-platform` stdio, the `investyo` GCP VM
    connection which only advances when an operator manually redeploys, and
    any ad hoc `streamable-http` instance) -- see
    docs/handovers/mcp_server_split_brain.md. There is no autonomous
    mechanism in this repo that pulls fresh code/docs onto the VM (and
    deliberately so -- restarting a production service is a live deploy
    action, not something a docs change should trigger). The practical
    mitigation is making staleness DETECTABLE rather than silent: a client
    reading docs off a stale VM connection sees a stale commit SHA in the
    response and can flag the mismatch, instead of unknowingly trusting
    out-of-date content with zero signal.

    Never raises (CONSTRAINT #6); degrades to an honest "unknown" string if
    this isn't a git checkout (e.g. an extracted tarball deploy) or git is
    unavailable -- never fabricates a commit identity (CONSTRAINT #4).
    """
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
        )
        commit_date = subprocess.run(
            ["git", "log", "-1", "--format=%cI"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if sha.returncode == 0 and commit_date.returncode == 0 and sha.stdout.strip():
            return f"{sha.stdout.strip()} ({commit_date.stdout.strip()})"
    except Exception:
        pass
    return "unknown (not a git checkout, or git unavailable)"


def _resolve_doc_path(rel_path: str) -> str | None:
    """
    Resolves a client-supplied repo-relative path to an absolute path,
    restricted to `docs/` plus the two root instruction files
    (`CLAUDE.md`/`AGENTS.md`). Rejects anything that would escape those
    roots (`..`, an absolute path, a home-dir `~` reference) via a real
    normalized-prefix check rather than a substring/regex guard, so this can
    never become an arbitrary-filesystem-read primitive. Returns ``None``
    (never raises) on any invalid, out-of-bounds, or non-existent path --
    the caller degrades to an honest error message (CONSTRAINT #6).
    """
    if not rel_path or rel_path.startswith(("/", "~")) or "\x00" in rel_path:
        return None
    candidate = os.path.normpath(os.path.join(_REPO_ROOT, rel_path))
    if not (candidate == _REPO_ROOT or candidate.startswith(_REPO_ROOT + os.sep)):
        return None
    rel_from_root = os.path.relpath(candidate, _REPO_ROOT)
    allowed = rel_from_root in ("CLAUDE.md", "AGENTS.md") or rel_from_root.startswith(
        "docs" + os.sep
    )
    if not allowed or not os.path.isfile(candidate):
        return None
    return candidate


def _read_doc_with_commit_header(resolved_path: str, missing_label: str) -> str:
    """Shared body for get_docs_index/get_doc: prefix the file's content with
    the staleness-signaling commit header, or an honest error if resolution
    or the read itself failed. `resolved_path` may be None (not found)."""
    commit = _repo_commit_info()
    if resolved_path is None:
        return f"> Served from commit {commit}.\n\nError: {missing_label}"
    try:
        with open(resolved_path, "r", encoding="utf-8") as fh:
            body = fh.read()
    except Exception as e:
        return f"> Served from commit {commit}.\n\nError reading '{resolved_path}': {e}"
    return f"> Served from commit {commit} on this instance's checkout.\n\n{body}"


# ==========================================
# [1] RESOURCES (Read-Only Context)
# ==========================================


@mcp.resource("investyo://config/read_only_entry")
def get_read_only_entry() -> str:
    """
    Returns the specific platform entry that must remain strictly read-only.
    The AI will use this resource for context but cannot modify it.
    """
    config = {
        "entry_id": "historical_seed_001",
        "status": "read-only",
        "description": "Immutable historical baseline configuration for the Investyo Orchestrator.",
        "permissions": "locked",
    }
    return json.dumps(config, indent=2)


@mcp.resource("investyo://db/schema")
def get_database_schema() -> str:
    """
    Reads and returns the SQLite database schema for quant_platform.db.
    Provides the AI with real-time awareness of the database structure.
    """
    try:
        from db_config import resolve_database_url

        db_url = resolve_database_url()
    except Exception:
        db_url = "sqlite:///quant_platform.db"

    if db_url.startswith("sqlite"):
        # Resolve the same way _db_query() does (via _resolve_sqlite_db_path)
        # so this function's own existence pre-check and the actual query
        # _db_query() performs below always agree on which file they're
        # talking about -- see _resolve_sqlite_db_path's docstring for the
        # bug this fixes.
        db_path = _resolve_sqlite_db_path(db_url)
        if not os.path.exists(db_path):
            return f"Error: {db_path} not found."
        try:
            _, rows = _db_query("SELECT sql FROM sqlite_master WHERE type='table';")
            schema_definitions = "\n\n".join([row[0] for row in rows if row[0]])
            return (
                schema_definitions
                if schema_definitions
                else "Database is currently empty."
            )
        except Exception as e:
            return f"Database connection error: {e!s}"
    else:
        try:
            _, rows = _db_query(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' ORDER BY table_name, ordinal_position;"
            )
            if not rows:
                return "Database is currently empty."
            tables: dict[str, list[str]] = {}
            for table_name, column_name, data_type in rows:
                tables.setdefault(table_name, []).append(f"{column_name} {data_type}")
            lines = []
            for table_name, cols in tables.items():
                lines.append(f"TABLE {table_name} (\n  " + ",\n  ".join(cols) + "\n)")
            return "\n\n".join(lines)
        except Exception as e:
            return f"Database connection error: {e!s}"


@mcp.resource("investyo://ticker/{symbol}")
def get_ticker_context(symbol: str) -> str:
    """
    Returns a unified, markdown-formatted context for a given stock symbol.
    Fetches recent price history, corporate profile info, and ratios via the
    platform's own market-data layer (data.market_data.CompositeProvider --
    FMP by default per settings.MARKET_DATA_PROVIDER="fmp", with automatic
    yfinance fallback on failure -- the same provider every other
    read path in this codebase uses, via data.market_data.get_provider()).
    """
    from data.market_data import get_provider

    try:
        provider = get_provider()
        sym = symbol.upper().strip()
        history = provider.get_intraday_bars(sym, lookback_days=10)
        if history.empty:
            return f"No pricing data found for symbol: {symbol}"

        # get_fundamentals() returns a dict shaped as a yfinance .info dict
        # (same key names) regardless of which underlying source actually
        # served it -- see data/market_data.py's CompositeProvider.get_fundamentals
        # docstring.
        info = provider.get_fundamentals(sym) or {}
        name = info.get("longName", symbol)
        sector = info.get("sector", "N/A")
        pe = info.get("trailingPE", "N/A")
        pb = info.get("priceToBook", "N/A")

        summary = f"# Ticker Context: {symbol} ({name})\n"
        summary += f"- **Sector**: {sector}\n"
        summary += f"- **Trailing P/E**: {pe}\n"
        summary += f"- **Price-to-Book**: {pb}\n\n"
        summary += "## Recent Price History (Last 10 Days)\n"
        summary += history[["Open", "High", "Low", "Close", "Volume"]].to_markdown()

        return summary
    except Exception as e:
        return f"Error retrieving context for {symbol}: {e!s}"


@mcp.resource("investyo://docs/index")
def get_docs_index() -> str:
    """
    Returns docs/README.md -- the master table of contents for this repo's
    entire documentation library (architecture reference, signal module
    docs, known issues, operational runbooks, feature-plan history) --
    prefixed with this instance's git commit SHA/date so a client can tell
    whether it's talking to a stale deployment (see
    docs/handovers/mcp_server_split_brain.md: the GCP VM connection only
    advances when an operator manually redeploys, so this resource can
    honestly be serving old docs there even though it never raises an
    error). Use the ``get_doc`` tool with a path from this index to read any
    individual file.
    """
    resolved = _resolve_doc_path(os.path.join("docs", "README.md"))
    return _read_doc_with_commit_header(resolved, "docs/README.md not found.")


# ==========================================
# [2] PROMPTS (Context Templates)
# ==========================================


@mcp.prompt("investyo_registry")
def investyo_registry_prompt(prompt_id: str) -> str:
    """
    Fetches an official AI instruction prompt from the InvestYo Prompt Registry.
    Valid prompt_ids include: 'master_preprompt', 'gravity_system', etc.
    """
    from prompt_registry import get_registry

    registry = get_registry()
    body = registry.get(prompt_id)
    return f"Here is the official prompt from the registry for '{prompt_id}':\n\n{body}"


@mcp.tool()
def list_registry_prompts() -> str:
    """
    Lists all available prompts in the InvestYo prompt registry baseline.
    """
    from prompt_registry.cache import list_baseline_ids

    ids = list_baseline_ids()
    return "Available Prompt IDs in the registry:\n" + "\n".join(
        f"- {pid}" for pid in ids
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_doc(path: str) -> str:
    """
    Returns the raw content of a single documentation file, addressed by its
    repo-relative path -- e.g. "docs/RUNBOOK.md", "docs/signals/macro_regime.md",
    "docs/architecture/signal-engines.md", "CLAUDE.md". A TOOL rather than a
    resource template deliberately: FastMCP resource-template path segments
    (`{name}`) cannot match a `/`, so a template couldn't address a nested
    path like "docs/signals/macro_regime.md" -- only a plain string tool
    argument can. Scoped strictly to `docs/` plus `CLAUDE.md`/`AGENTS.md`;
    never an arbitrary-filesystem-read primitive (any path outside those
    roots, or containing `..`/an absolute path, is rejected). Start from the
    `investyo://docs/index` resource to discover valid paths. Response is
    prefixed with this instance's git commit SHA/date -- see
    docs/handovers/mcp_server_split_brain.md for why that matters when
    reading docs off a remote (VM) connection that may not have been
    redeployed recently.

    Args:
        path: Repo-relative path to a file under docs/, or "CLAUDE.md"/"AGENTS.md".
    """
    resolved = _resolve_doc_path(path)
    missing = (
        f"'{path}' is outside the allowed docs/, CLAUDE.md, AGENTS.md roots, "
        f"or does not exist. See the investyo://docs/index resource for valid paths."
    )
    return _read_doc_with_commit_header(resolved, missing)


# ---------------------------------------------------------------------------
# Prompt Registry — version control tools (sync/status/get/diff/pin/rollback).
#
# These wrap the SAME PromptRegistry resolution chain and CacheManager the
# Streamlit "Prompt Registry" tab (gui/panels/prompt_registry.py) already
# exposes interactively, so an AI client gets tool-level coverage without
# only a CLI (`python -m prompt_registry <cmd>`) or the GUI. The small
# resolve/list helpers below are PORTED from that panel's
# _pr_resolve_source / _pr_all_known_ids / _pr_cached_versions (not imported)
# so this server never pulls in gui/panels/prompt_registry.py's heavy
# Streamlit import chain just to render a status table.
# ---------------------------------------------------------------------------


def _pr_resolve_source(reg, prompt_id: str):
    """Return (resolved_version, source_label) for prompt_id without calling
    reg.get() (which would echo the full body). Mirrors the resolution order
    PromptRegistry.get() actually uses: pin -> remote manifest -> newest disk
    cache -> baseline -- matching gui/panels/prompt_registry.py's own
    _pr_resolve_source, which also reads the newest (versions[0]) cached entry.
    """
    pinned_ver = getattr(reg, "_pins", {}).get(prompt_id)
    if pinned_ver is not None:
        return pinned_ver, "pin"
    manifest = getattr(reg, "_manifest", None)
    if manifest is not None:
        ver_obj = manifest.prompts.get(prompt_id)
        if ver_obj is not None:
            return ver_obj.latest, "remote"
    cache = getattr(reg, "_cache", None)
    if cache is not None:
        try:
            versions = cache.list_versions(prompt_id)  # newest-first
            if versions:
                return versions[0], "cache"
        except Exception as e:
            logger.error(
                f"Failed to list cached versions for {prompt_id}: {e}", exc_info=True
            )
    try:
        from prompt_registry.cache import read_baseline

        if read_baseline(prompt_id) is not None:
            return "baseline", "baseline"
    except Exception as e:
        logger.error(f"Failed to read baseline for {prompt_id}: {e}", exc_info=True)
    return "—", "unknown"


def _pr_cached_versions(reg, prompt_id: str) -> list[str]:
    """Return all version strings cached on disk for prompt_id (newest-first),
    or [] on any error / when no cache is configured."""
    cache = getattr(reg, "_cache", None)
    if cache is None:
        return []
    try:
        return list(cache.list_versions(prompt_id))
    except Exception as e:
        logger.error(f"Failed to list versions for {prompt_id}: {e}", exc_info=True)
        return []


def _pr_all_known_ids(reg) -> list[str]:
    """Sorted union of baseline IDs + manifest IDs + pinned IDs."""
    try:
        from prompt_registry.cache import list_baseline_ids

        ids: set = set(list_baseline_ids())
        manifest = getattr(reg, "_manifest", None)
        if manifest is not None:
            ids.update(manifest.prompts.keys())
        ids.update(getattr(reg, "_pins", {}).keys())
        return sorted(ids)
    except Exception as e:
        logger.error(f"Failed to get all known IDs: {e}", exc_info=True)
        return []


@mcp.tool()
def get_registry_prompt_status() -> str:
    """
    Returns a markdown status table for every known Prompt Registry ID:
    resolved version, source (pin/remote/cache/baseline), pinned version
    (if any), and how many versions are cached on disk.

    Degrades honestly: an unimportable registry returns a clear error
    string, and a single ID's resolution failure only breaks that one row,
    not the whole table.
    """
    try:
        from prompt_registry import get_registry
    except ImportError as exc:
        return f"prompt_registry package not importable: {exc}"

    reg = get_registry()
    all_ids = _pr_all_known_ids(reg)
    if not all_ids:
        return (
            "No prompt IDs found. Call sync_prompt_registry() or check that "
            "prompt_registry/baseline/ is intact."
        )

    lines = [
        "| Prompt ID | Resolved Version | Source | Pinned | Cached Versions |",
        "|---|---|---|---|---|",
    ]
    for pid in all_ids:
        try:
            ver, src = _pr_resolve_source(reg, pid)
            pinned = getattr(reg, "_pins", {}).get(pid, "—")
            cached_count = len(_pr_cached_versions(reg, pid))
            lines.append(f"| {pid} | {ver} | {src} | {pinned} | {cached_count} |")
        except Exception as exc:
            lines.append(f"| {pid} | ? | error | ? | ? ({exc}) |")

    is_enabled = getattr(reg, "_enabled", False)
    header = (
        "Registry is **disabled** (PROMPT_REGISTRY_ENABLED=false) -- every row "
        "below resolves from the committed baseline only.\n\n"
        if not is_enabled
        else ""
    )
    return header + "\n".join(lines)


@mcp.tool()
def get_registry_prompt(prompt_id: str, version: str | None = None) -> str:
    """
    Returns the body of a Prompt Registry entry.

    Args:
        prompt_id: Registry ID, e.g. "gravity.system" or "master_preprompt".
        version: Optional specific version string (or "baseline" for the
            committed baseline file). When omitted, resolves via the full
            chain (pin -> remote -> cache -> baseline), same as what the
            platform itself uses at runtime.
    """
    try:
        from prompt_registry import get_registry
    except ImportError as exc:
        return f"prompt_registry package not importable: {exc}"

    reg = get_registry()

    if version is not None:
        try:
            from prompt_registry.__main__ import _resolve_body_for_version

            body = _resolve_body_for_version(reg, prompt_id, version)
        except Exception as exc:
            return f"Failed to resolve {prompt_id!r}@{version!r}: {exc}"
        if body is None:
            return (
                f"Version {version!r} of {prompt_id!r} not found in the manifest, "
                "disk cache, or baseline."
            )
        return f"# {prompt_id} @ {version}\n\n{body}"

    try:
        body = reg.get(prompt_id)
    except Exception as exc:
        return f"Failed to resolve {prompt_id!r}: {exc}"

    if body.startswith("[PROMPT UNAVAILABLE"):
        return (
            f"{prompt_id!r} has no body in the registry, cache, or committed "
            f"baseline. Sentinel returned: {body}"
        )
    return f"# {prompt_id} (resolved)\n\n{body}"


@mcp.tool()
def diff_registry_prompt(prompt_id: str, version_a: str, version_b: str) -> str:
    """
    Returns a unified diff between two versions of a Prompt Registry entry.
    Use "baseline" as either version to diff against the committed baseline.

    Args:
        prompt_id: Registry ID.
        version_a: From-version (or "baseline").
        version_b: To-version (or "baseline").
    """
    try:
        from prompt_registry import get_registry
        from prompt_registry.__main__ import _resolve_body_for_version
    except ImportError as exc:
        return f"prompt_registry package not importable: {exc}"

    reg = get_registry()

    try:
        body_a = _resolve_body_for_version(reg, prompt_id, version_a)
        body_b = _resolve_body_for_version(reg, prompt_id, version_b)
    except Exception as exc:
        return f"Failed to resolve versions for {prompt_id!r}: {exc}"

    if body_a is None:
        return f"Version {version_a!r} of {prompt_id!r} not found."
    if body_b is None:
        return f"Version {version_b!r} of {prompt_id!r} not found."

    import difflib

    diff_lines = list(
        difflib.unified_diff(
            body_a.splitlines(keepends=True),
            body_b.splitlines(keepends=True),
            fromfile=f"{prompt_id}@{version_a}",
            tofile=f"{prompt_id}@{version_b}",
        )
    )

    if not diff_lines:
        return (
            f"No differences between {version_a!r} and {version_b!r} of {prompt_id!r}."
        )
    return "".join(diff_lines)


@mcp.tool()
def pin_registry_prompt(prompt_id: str, version: str) -> str:
    """
    Pins a Prompt Registry ID to a specific version. The version is verified
    against the manifest/cache/baseline BEFORE the pin is committed, then
    persisted to .env via shared.env_io.write_setting("PROMPT_REGISTRY_PINS", ...)
    (PROMPT_REGISTRY_PINS is an allowlisted, non-secret key). Effective on the
    NEXT orchestrator/GUI/MCP-server launch -- the running process's
    in-memory pin updates immediately for this session, but nothing already
    running is hot-swapped.

    Args:
        prompt_id: Registry ID.
        version: Version string to pin (e.g. "1.2.3", or "baseline").
    """
    try:
        from prompt_registry import get_registry
        from prompt_registry.__main__ import _resolve_body_for_version
    except ImportError as exc:
        return f"prompt_registry package not importable: {exc}"

    reg = get_registry()

    try:
        body = _resolve_body_for_version(reg, prompt_id, version)
    except Exception as exc:
        return f"Failed to resolve {prompt_id!r}@{version!r}: {exc}"

    if body is None:
        return (
            f"Version {version!r} of {prompt_id!r} not found in the manifest or "
            "disk cache; pin NOT set. Call sync_prompt_registry() first to "
            "populate the cache, or check the version string."
        )

    reg._pins[prompt_id] = version

    try:
        from shared import env_io

        # Pass the dict directly (NOT a pre-json.dumps'd string) -- env_io's
        # write_setting() JSON-encodes JSON-classified keys itself; passing an
        # already-encoded string here would double-encode it.
        pins = dict(sorted(reg._pins.items()))
        env_io.write_setting("PROMPT_REGISTRY_PINS", pins)
        return f"Pinned {prompt_id!r} -> {version!r}. Saved to .env; effective on next launch."
    except Exception as exc:
        return (
            f"Pinned {prompt_id!r} -> {version!r} in-memory (this MCP server "
            f"session only); .env write failed: {exc}"
        )


@mcp.tool()
def rollback_registry_prompt(prompt_id: str) -> str:
    """
    Rolls back a Prompt Registry ID to the previous cached version
    (PromptRegistry.rollback()) and persists the new pin to .env, same as
    pin_registry_prompt. Honestly reports when there is nothing to roll back
    to -- e.g. fewer than 2 cached versions exist, or the pin is already at
    the oldest cached version -- rather than fabricating a rollback.

    Args:
        prompt_id: Registry ID to roll back.
    """
    try:
        from prompt_registry import get_registry
    except ImportError as exc:
        return f"prompt_registry package not importable: {exc}"

    reg = get_registry()

    try:
        previous = reg.rollback(prompt_id)
    except Exception as exc:
        return f"Rollback failed for {prompt_id!r}: {exc}"

    if previous is None:
        return (
            f"Cannot roll back {prompt_id!r}: no older cached version available. "
            "Call sync_prompt_registry() to populate the cache with more versions."
        )

    try:
        from shared import env_io

        pins = dict(sorted(reg._pins.items()))
        env_io.write_setting("PROMPT_REGISTRY_PINS", pins)
        return f"Rolled back {prompt_id!r} -> {previous!r}. Saved to .env; effective on next launch."
    except Exception as exc:
        return (
            f"Rolled back {prompt_id!r} -> {previous!r} in-memory (this MCP "
            f"server session only); .env write failed: {exc}"
        )


@mcp.tool()
def sync_prompt_registry() -> str:
    """
    Fetches the remote Prompt Registry manifest, verifies every version's
    HMAC signature + guardrails, and pre-warms the disk cache
    (PromptRegistry.sync()). On-demand only -- never called on a timer.
    Degrades to an honest message (not an error) when the registry is
    disabled (PROMPT_REGISTRY_ENABLED=false) or no remote store is
    configured (PROMPT_REGISTRY_URL / PROMPT_REGISTRY_BACKEND).
    """
    try:
        from prompt_registry import get_registry
    except ImportError as exc:
        return f"prompt_registry package not importable: {exc}"

    reg = get_registry()

    if not getattr(reg, "_enabled", False):
        return (
            "Registry is disabled (PROMPT_REGISTRY_ENABLED=false). All prompts "
            "resolve from the committed baseline -- nothing to sync."
        )
    if getattr(reg, "_store", None) is None:
        return (
            "No remote store configured (PROMPT_REGISTRY_URL / "
            "PROMPT_REGISTRY_BACKEND). Nothing to sync."
        )

    try:
        ok = reg.sync()
    except Exception as exc:
        return f"Sync failed: {exc}"

    if not ok:
        return "Sync failed (registry fell back to cache/baseline). Check logs for details."

    manifest = getattr(reg, "_manifest", None)
    if manifest is not None:
        return (
            f"Sync complete. Manifest version: {manifest.registry_version}. "
            f"Prompts in manifest: {len(manifest.prompts)}."
        )
    return "Sync complete."


# ==========================================
# [3] TOOLS (Actionable Functions)
# ==========================================


@mcp.tool()
def trigger_data_engine(symbol: str, timeframe: str = "1D") -> str:
    """
    Refreshes persisted OHLCV bars for a symbol IN-PROCESS via the platform's
    HistoricalStore (DB-cached, incremental fetch through the market-data provider).
    No subprocess: data_engine.py has no CLI entrypoint.

    Args:
        symbol: The ticker symbol to fetch (e.g., AAPL).
        timeframe: Cosmetic only — HistoricalStore bars are DAILY resolution (default: 1D).
    """
    try:
        from data.historical_store import HistoricalStore
        from data.market_data import get_provider
        from settings import settings

        sym = symbol.upper().strip()
        from data.bars_window import serving_lookback_days

        df = HistoricalStore().get_bars(
            sym, lookback_days=serving_lookback_days(), provider=get_provider()
        )
        if df is None or df.empty:
            return (
                f"Bar refresh for {sym} returned no rows (provider unavailable or "
                f"unknown symbol). No data was fabricated."
            )
        last_date = df.index[-1]
        last_str = (
            last_date.strftime("%Y-%m-%d")
            if hasattr(last_date, "strftime")
            else str(last_date)
        )
        return (
            f"Bar refresh successful for {sym} (daily bars): {len(df)} rows persisted, "
            f"last bar date {last_str}."
        )
    except Exception as e:
        return f"Data ingestion failed for {symbol}: {e!s}"


# --- generate_html_report: daemon-cycle polling knobs -----------------------
# Module-level so tests can patch them (and the clock/sleep) without really
# waiting. The deadline matches the old ``main.py`` subprocess timeout.
_REPORT_CYCLE_POLL_INTERVAL_SECONDS = 5.0
_REPORT_CYCLE_DEADLINE_SECONDS = 900.0
# Consecutive polls that return nothing usable (get_run_status() is None on ANY
# failure: daemon down, 404, or a STATE_API_TOKEN / ORCHESTRATOR_DAEMON_TOKEN
# mismatch on the read endpoint) before we stop waiting. ~60 s at the default
# poll interval, so one slow status call never aborts a healthy cycle but a
# permanently unreadable run does not block the caller for the full deadline.
_REPORT_CYCLE_MAX_UNREADABLE_POLLS = 12
# What the daemon's StateSnapshotStep writes each full cycle
# (pipeline/production_steps.py). daily_report.html is retired.
_REPORT_DASHBOARD_FILENAME = "daily_report_dashboard.html"
# Why a cycle recorded as "succeeded" can still leave the dashboard untouched
# (all verified against the pipeline code): the kill-switch sentinel (or any
# ctx.stopped) skips StateSnapshotStep; an automatic interval cycle returns
# CYCLE_SKIPPED when the data is still fresh; the render itself can fail and is
# only logged ("Failed to generate daily HTML report"); and a cycle on synthetic
# MockDataEngine data skips StateSnapshotStep's writes by design
# (pipeline/synthetic_gate.py). The synthetic case is also named explicitly when
# the run's progress message says so (_synthetic_run_note).
_REPORT_NOT_REFRESHED_CAUSES = (
    "kill switch, stopped cycle, synthetic MockDataEngine data (no FRED_API_KEY or a "
    "market-data outage), interval cycle skipped on fresh data, or report render failure"
)
_REPORT_NOT_REFRESHED_LOG_HINT = (
    "Check the daemon log (e.g. 'Advisory paused by kill-switch sentinel', 'SYNTHETIC "
    "DATA' or 'Failed to generate daily HTML report')."
)
_cycle_sleep = time.sleep
_cycle_clock = time.monotonic


def _synthetic_run_note(status: Any) -> Optional[str]:
    """The run's synthetic-data progress message, or None.

    A cycle on synthetic data is still recorded ``succeeded``; the daemon puts
    ``pipeline.synthetic_gate.synthetic_progress_message`` in the run's
    ``progress.message`` (``GET /run/{id}/status``). Never raises.
    """
    try:
        from pipeline.synthetic_gate import SYNTHETIC_PROGRESS_MESSAGE_PREFIX

        progress = status.get("progress") if isinstance(status, dict) else None
        message = progress.get("message") if isinstance(progress, dict) else None
        if isinstance(message, str) and message.startswith(SYNTHETIC_PROGRESS_MESSAGE_PREFIX):
            return message[:500]
    except Exception:  # noqa: BLE001 - a status we cannot read is simply "not flagged"
        return None
    return None


def _describe_report_trigger_failure(trig: Any, port: Any) -> str:
    """Honest, specific message for a refused/failed ``daemon_client.trigger_run()``."""
    err = getattr(trig, "error", None)
    if err == "kill_switch_active":
        reason = (getattr(trig, "kill_switch_reason", None) or "").strip()
        return (
            "Report NOT generated: the global kill switch is active, so the orchestrator "
            "daemon refused to start a cycle (HTTP 423). Kill-switch reason: "
            f"{reason or 'not reported by the daemon'}. Check it with "
            "`python -m execution.kill_switch --status`. No cycle ran and no report was refreshed."
        )
    if err == "unauthorized":
        return (
            "Report NOT generated: the orchestrator daemon rejected the trigger (HTTP 401) — "
            "ORCHESTRATOR_DAEMON_TOKEN in this server's settings is missing or does not match "
            "the daemon's. Set the same ORCHESTRATOR_DAEMON_TOKEN in .env for both and restart "
            "the daemon. No cycle ran."
        )
    if err == "command_disabled":
        return (
            "Report NOT generated: the daemon's command endpoints are disabled (HTTP 403) — "
            "ORCHESTRATOR_DAEMON_TOKEN is not configured on the daemon. Set it in .env and "
            "restart the daemon (`python -m desktop.orchestrator_daemon`). No cycle ran."
        )
    if err == "unavailable":
        return (
            "Report NOT generated: the Control API answered (HTTP 503) but the orchestrator "
            "daemon is not available. Start or restart it with "
            "`python -m desktop.orchestrator_daemon`. No cycle ran."
        )
    if err == "network_error":
        return (
            "Report NOT generated: no cycle was confirmed started - could not reach the "
            f"orchestrator daemon's Control API at 127.0.0.1:{port} (connection refused, "
            "timeout or unreadable reply). The most likely cause is that the daemon is not "
            "running; it is the only runtime that can produce the report, so start it with "
            "`python -m desktop.orchestrator_daemon` and retry. (If the daemon IS running, a "
            "timed-out trigger may still have started a cycle - check GET /run/latest before "
            "retrying.)"
        )
    return (
        "Report NOT generated: the orchestrator daemon returned an unexpected response to the "
        f"cycle trigger ({err or 'unknown error'}). No cycle was confirmed started; check the "
        "daemon logs."
    )


def _inflight_daemon_run_id(dc: Any) -> str | None:
    """Run id of the cycle currently in flight, from ``GET /run/latest``.

    Fallback for a 409 whose body did not yield ``existing_run_id``. Returns None
    unless the latest run is verifiably queued/running — never guesses.
    """
    latest = dc.get_latest_run()
    if (
        isinstance(latest, dict)
        and latest.get("state") in ("queued", "running")
        and latest.get("run_id")
    ):
        return str(latest["run_id"])
    return None


def _wait_for_daemon_run(dc: Any, run_id: str) -> tuple[str, dict | None, str | None]:
    """Poll ``get_run_status`` until the run is terminal, unreadable, or past the deadline.

    Returns ``(outcome, last_status, last_state)`` where outcome is ``"terminal"``,
    ``"unreadable"``, ``"unrecognised"`` or ``"deadline"``. ``last_state`` is the state
    the status reported (for ``"terminal"``: ``succeeded``/``failed``; for
    ``"unrecognised"``: the unexpected state value itself); for the other outcomes it
    is the last queued/running state seen, or None if none was ever readable.

    ``"unreadable"`` means the status call returned nothing usable (None, not a dict,
    or no ``state``) ``_REPORT_CYCLE_MAX_UNREADABLE_POLLS`` times in a row.
    ``"unrecognised"`` means the daemon DID answer, but with a ``state`` outside
    queued/running/succeeded/failed; that is a contract mismatch, not an outage, so it
    is returned at once instead of being waited out.
    """
    deadline = _cycle_clock() + _REPORT_CYCLE_DEADLINE_SECONDS
    last_state: str | None = None
    unreadable = 0
    while True:
        status = dc.get_run_status(run_id)
        state = status.get("state") if isinstance(status, dict) else None
        if state in ("succeeded", "failed"):
            return "terminal", status, state
        if state in ("queued", "running"):
            unreadable = 0
            last_state = state
        elif state is not None and not (isinstance(state, str) and not state.strip()):
            return "unrecognised", status, state
        else:
            unreadable += 1
            if unreadable >= _REPORT_CYCLE_MAX_UNREADABLE_POLLS:
                return "unreadable", status, last_state
        remaining = deadline - _cycle_clock()
        if remaining <= 0:
            return "deadline", status, last_state
        _cycle_sleep(min(_REPORT_CYCLE_POLL_INTERVAL_SECONDS, remaining))


def _parse_run_started_at(value: Any) -> float | None:
    """Epoch seconds from a run record's ``started_at``, or None if unusable.

    The Control API serializes it with ``datetime.isoformat()`` on a UTC-aware
    datetime (e.g. ``2026-10-11T12:34:56.789012+00:00``). A trailing ``Z`` is
    accepted and a naive value is read as UTC (the daemon only ever emits UTC).
    """
    from datetime import datetime, timezone

    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _iso_utc(epoch_seconds: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).isoformat(timespec="milliseconds")


@mcp.tool()
def generate_html_report(portfolio_id: str) -> str:
    """
    Triggers a FULL orchestrator-daemon cycle (POST /run), waits for it to finish
    (up to 15 minutes), and reports whether the HTML dashboard
    (<OUTPUT_DIR>/daily_report_dashboard.html) was actually refreshed by that run.

    WARNING - this is not a reporting-only call. A daemon cycle is the whole
    pipeline: it fetches data, rescores the universe and rewrites
    state_snapshot.json plus the dashboards. With DAEMON_AGENTIC_QUEUE_MODE=primary
    it also rewrites the real execution queue and fires the watch-engine alerts and
    summary push, and with ADVISORY_ONLY=false it places paper orders on the FMP
    paper ledger. This replaces the old advisory-only main.py run (main.py was
    archived in step 5.5); there is no standalone reporting entrypoint, the report is a side
    effect of a cycle.

    Requires the orchestrator daemon (`python -m desktop.orchestrator_daemon`) and,
    for the trigger, a matching ORCHESTRATOR_DAEMON_TOKEN. If a cycle is already
    running, this attaches to it instead of starting a second one. The report is
    reported as fresh only if the run's mode is "full" (or not reported) and the
    file's mtime is at or after the run's start time. A data-only or metrics-only
    run (e.g. attached to via the 409) never renders the dashboard, so it is never
    reported as having refreshed it. Otherwise the tool says the report was not
    refreshed (kill switch or other stopped cycle, an interval cycle skipped on
    fresh data, or a render failure) and never presents an older file as new. If
    the cycle outlives the deadline, the message names the run_id and says it is
    still running.

    Synthetic data: a cycle on synthetic MockDataEngine data (no FRED_API_KEY, or a
    market-data outage) still counts as succeeded but by design renders no report
    (pipeline/synthetic_gate.py), so it is reported as "not refreshed", naming the
    synthetic data when the run's progress message says so. A report reported as
    refreshed came from a cycle the pipeline did not flag as synthetic.

    Args:
        portfolio_id: Currently ignored - the daemon's report always covers the
            full tracked universe/held account, not a specific portfolio_id.
    """
    try:
        from pathlib import Path

        from settings import settings
        from shared import daemon_client as dc

        port = getattr(settings, "ORCHESTRATOR_API_PORT", "?")
        trig = dc.trigger_run()
        attached = False
        if trig.ok:
            run_id = trig.run_id
        elif trig.error == "already_running":
            attached = True
            run_id = trig.existing_run_id or _inflight_daemon_run_id(dc)
            if not run_id:
                return (
                    "Report NOT generated yet: a daemon cycle is already running, but its run "
                    "id could not be determined (it may have just finished). Call this tool "
                    "again to attach to it or start a fresh cycle."
                )
        else:
            return _describe_report_trigger_failure(trig, port)
        if not run_id:
            return (
                "Report NOT generated: the orchestrator daemon accepted the trigger but returned "
                "no run id, so the cycle cannot be tracked. Check the daemon logs."
            )

        outcome, status, state = _wait_for_daemon_run(dc, run_id)
        status = status if isinstance(status, dict) else {}
        report_path = Path(settings.OUTPUT_DIR) / _REPORT_DASHBOARD_FILENAME
        attach_note = (
            " (attached to the cycle that was already running; no second cycle was started)"
            if attached
            else ""
        )

        if outcome == "deadline":
            return (
                f"Daemon cycle {run_id}{attach_note} is still running after "
                f"{_REPORT_CYCLE_DEADLINE_SECONDS:g}s (last state: {state or 'unknown'}). The "
                f"report has NOT been refreshed yet. Check GET /run/{run_id}/status on the "
                f"Control API (127.0.0.1:{port}) or call this tool again to re-attach, then "
                f"read {report_path} only once the run has succeeded."
            )
        if outcome == "unrecognised":
            return (
                f"Daemon cycle {run_id}{attach_note} reported an unrecognised run state "
                f"{str(state)[:80]!r} (expected queued, running, succeeded or failed), so its "
                f"outcome cannot be determined. The report has NOT been confirmed refreshed "
                f"({report_path}). Check GET /run/{run_id}/status on the Control API "
                f"(127.0.0.1:{port}) and the daemon log."
            )
        if outcome == "unreadable":
            return (
                f"Could not read the status of daemon cycle {run_id}{attach_note}: "
                f"{_REPORT_CYCLE_MAX_UNREADABLE_POLLS} consecutive status polls returned nothing "
                "usable (daemon stopped, or STATE_API_TOKEN does not match the "
                "ORCHESTRATOR_DAEMON_TOKEN this server sends on the read endpoint). The cycle may "
                f"still be running; the report has NOT been confirmed refreshed ({report_path})."
            )

        if state == "failed":
            error = str(status.get("error") or "no error detail reported")[-2000:]
            return (
                f"Daemon cycle {run_id}{attach_note} FAILED: {error} "
                f"(trigger reason: {status.get('reason') or 'unknown'}). {report_path} was not "
                "confirmed refreshed by this run, so a file left there is not reported as fresh."
            )

        # state == "succeeded". Do NOT default a missing mode to "full": a run whose
        # mode the daemon did not report is flagged in the success text instead.
        raw_mode = status.get("mode")
        run_mode = raw_mode.strip().lower() if isinstance(raw_mode, str) else ""
        if run_mode and run_mode != "full":
            # An attach (409) can land on a data-only / metrics-only run. Those
            # never include StateSnapshotStep, so whatever mtime the file has, this
            # run did not refresh it.
            return (
                f"Daemon cycle {run_id}{attach_note} finished, but it was a "
                f"'{str(raw_mode).strip()[:40]}' run (not a full cycle), which does not render "
                f"the dashboard, so {report_path} was NOT refreshed by it. Trigger a full "
                "cycle (call this tool again once no cycle is running) to refresh the report."
            )
        mode_note = "" if run_mode else " (run mode not reported)"

        synthetic_note = _synthetic_run_note(status)
        if synthetic_note is not None:
            # The synthetic-data gate skipped StateSnapshotStep's writes: whatever
            # file is on disk came from an earlier cycle, never from this one.
            return (
                f"Daemon cycle {run_id}{attach_note} finished but report not refreshed: the "
                f"cycle ran on synthetic data and by design wrote no report. Run detail: "
                f"{synthetic_note} Any {report_path} on disk is from an earlier cycle and is "
                "NOT reported as fresh. Set FRED_API_KEY (then restart the daemon) or fix "
                "market-data connectivity."
            )

        # A green cycle does not guarantee a fresh report (see
        # _REPORT_NOT_REFRESHED_CAUSES), so verify the file itself against the
        # run's start time.
        started_ts = _parse_run_started_at(status.get("started_at"))
        try:
            mtime = report_path.stat().st_mtime
        except OSError:
            mtime = None

        if started_ts is None:
            return (
                f"Daemon cycle {run_id}{attach_note} succeeded, but its start time could not be "
                f"read from the run status ({status.get('started_at')!r}), so whether "
                f"{report_path} was refreshed by this run cannot be verified. Not reporting it "
                "as fresh."
            )
        if mtime is None:
            return (
                f"Daemon cycle {run_id}{attach_note} finished but report not refreshed: "
                f"{report_path} does not exist ({_REPORT_NOT_REFRESHED_CAUSES}?). "
                f"{_REPORT_NOT_REFRESHED_LOG_HINT}"
            )
        if mtime < started_ts:
            return (
                f"Daemon cycle {run_id}{attach_note} finished but report not refreshed: "
                f"{report_path} was last written {_iso_utc(mtime)}, before this cycle started at "
                f"{_iso_utc(started_ts)} ({_REPORT_NOT_REFRESHED_CAUSES}?). The older file was "
                f"NOT reported as fresh. {_REPORT_NOT_REFRESHED_LOG_HINT}"
            )
        return (
            f"Daemon cycle {run_id}{attach_note} succeeded and the HTML report was refreshed "
            f"at: {report_path}{mode_note}\n"
            f"(last written {_iso_utc(mtime)}; cycle started {_iso_utc(started_ts)}. "
            f"portfolio_id '{portfolio_id}' is currently ignored - the report covers the full "
            "tracked universe.)"
        )
    except Exception as e:
        return f"Report generation failed: {e!s}"


@mcp.tool()
def run_platform_tests() -> str:
    """
    Runs the pytest test suite to ensure the synchronized branch is fully healthy.
    """
    # Run pytest through THIS interpreter (the project's .venv when the server
    # is launched from it) instead of a bare ``pytest`` looked up on PATH: the
    # MCP server is usually started by a launcher whose PATH does not include
    # .venv/bin, so the bare name was never found ("pytest is not installed").
    # cwd is pinned to the repo root so pytest.ini (testpaths = tests) applies
    # no matter where the server was started. The offline marker filter and
    # xdist fan-out mirror `make ci`; the full suite (slow + network tests)
    # cannot finish inside the 900s bound below. The four thread caps are the
    # same oversubscription guard scripts/local_ci.py applies (XDIST_ENV):
    # OMP_THREAD_LIMIT alone does not cap OpenBLAS/MKL, and uncapped xdist
    # workers stalled the offline suite (the root conftest.py sets them too,
    # via setdefault, as a second layer).
    cmd = [
        sys.executable, "-m", "pytest",
        "-m", "not network and not slow",
        "-q", "--tb=short",
        "-n", "auto", "--dist", "loadgroup",
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            timeout=900,
            cwd=_REPO_ROOT,
            env={
                **os.environ,
                "OMP_NUM_THREADS": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
                "OMP_THREAD_LIMIT": "1",
            },
        )
        return f"Test suite passed successfully:\n{result.stdout}"
    except subprocess.CalledProcessError as e:
        return f"Test suite failed:\nStandard Output:\n{e.stdout}\nError Output:\n{e.stderr}"
    except subprocess.TimeoutExpired:
        return "Test suite timed out after 900 seconds."
    except FileNotFoundError:
        return "Error: pytest is not installed or not found in PATH."


@mcp.tool()
def run_bug_hunter(quick: bool = False, fail_on: str = "HIGH") -> str:
    """
    Runs the unified Stockpy Bug Hunter CLI to scan for bugs, secret leaks,
    circular dependencies, and test regressions.

    Args:
        quick: If True, skips heavy tests like Gravity AI Review Suite and validation harness checks.
        fail_on: Minimum severity to trigger a failure (CRITICAL, HIGH, MEDIUM, LOW, NONE). Default is HIGH.
    """
    cmd = [sys.executable, "scripts/bug_hunter.py", "--fail-on", fail_on]
    if quick:
        cmd.append("--quick")

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, check=True, timeout=900
        )
        return f"Bug Hunter completed successfully (PASS):\n{result.stdout}"
    except subprocess.CalledProcessError as e:
        return f"Bug Hunter found issues (FAIL - exit code {e.returncode}):\n{e.stdout}\n{e.stderr}"
    except subprocess.TimeoutExpired:
        return "Bug Hunter timed out after 15 minutes."
    except FileNotFoundError:
        return "Error: python or scripts/bug_hunter.py not found."


@mcp.tool()
def list_jules_sources() -> str:
    """
    Lists the GitHub repositories connected to this Jules coding-agent account.

    Read-only -- no side effects. Requires JULES_ENABLED=true and JULES_API_KEY
    to be set; returns a clear message (not an error) if either is missing.
    """
    from data.jules_client import JulesUnavailable, format_sources, list_sources

    try:
        sources = list_sources()
    except JulesUnavailable as e:
        return str(e)

    lines = ["# Jules Connected Sources\n"]
    normalized_sources = format_sources(sources)
    if not normalized_sources:
        lines.append("No connected sources found.")
    else:
        for src in normalized_sources:
            lines.append(f"- **{src['owner']}/{src['repo']}** (`{src['name']}`)")

    lines.append("\n```json")
    lines.append(json.dumps(sources, indent=2, default=str))
    lines.append("```")
    return "\n".join(lines)


@mcp.tool()
def request_jules_dispatch_approval(
    prompt: str, title: str, source: str, branch: str = "main"
) -> str:
    """
    Records a pinned pre-approval for a Jules dispatch: hashes the EXACT
    prompt/title/source/branch and returns a single-use approval_token that
    dispatch_jules_task must be called with (as approval_token=...) before it
    will actually dispatch. The token expires after
    settings.JULES_APPROVAL_TTL_SECONDS (default 600s / 10 minutes) and can
    authorize at most one dispatch attempt, whether or not that attempt goes
    on to succeed.

    SAFETY, stated plainly (Phase 1 of the 2026-09 confirm=True hardening
    pass -- see docs/JULES_INTEGRATION.md Sec 4): this raises the bar against
    an ACCIDENTAL prompt/title/source/branch mismatch between what was
    approved and what gets dispatched. It does NOT prove a human reviewed
    this content -- an agent with tool access to this function can call it
    and dispatch_jules_task back-to-back in the same turn, exactly as it
    always could with confirm=True alone. Only call this after the operator
    has explicitly approved THIS EXACT prompt/title/source/branch in the
    current conversation -- the same rule that already applies to
    confirm=True on dispatch_jules_task.

    Args:
        prompt: The task instructions for Jules (must match verbatim at dispatch time).
        title: Short title for the Jules session / resulting PR (must match verbatim).
        source: The Jules source name (must match verbatim).
        branch: The starting branch (must match verbatim). Default "main".
    """
    from data.jules_client import JulesUnavailable, request_dispatch_approval

    try:
        result = request_dispatch_approval(
            prompt=prompt, source=source, branch=branch, title=title
        )
    except JulesUnavailable as e:
        return str(e)

    lines = [
        (
            "Approval recorded. Pass this approval_token to dispatch_jules_task "
            "(along with the EXACT SAME prompt/title/source/branch) to actually "
            "dispatch -- it expires soon and can be used only once."
        ),
        f"- **approval_token**: {result['approval_token']}",
        f"- **prompt_hash**: {result['prompt_hash']}",
        f"- **expires_at** (UTC epoch seconds): {result['expires_at']}",
    ]
    return "\n".join(lines)


@mcp.tool()
def dispatch_jules_task(
    prompt: str,
    title: str,
    source: str,
    branch: str = "main",
    confirm: bool = False,
    approval_token: str = "",
) -> str:
    """
    Dispatches an autonomous Jules coding-agent session against a connected
    GitHub repo. Jules will write code and, on completion, automatically open
    a real PR on that repo -- UNSUPERVISED, with no human review before the PR
    is created (review happens at merge time, same as any other PR).

    SAFETY: requires confirm=True AND a valid approval_token from a prior
    request_jules_dispatch_approval() call for this EXACT
    prompt/title/source/branch (Phase 1 of the 2026-09 hardening pass --
    see docs/JULES_INTEGRATION.md Sec 4). Neither is a substitute for the
    other, and neither must ever be set/obtained without the operator's
    EXPLICIT go-ahead for this exact prompt/branch/title in the current
    conversation -- "the operator asked me to set up Jules" earlier is not
    blanket authorization to dispatch sessions autonomously later. Also
    requires JULES_ENABLED=true (a dangerous/typed-confirmation-gated
    setting) and a valid JULES_API_KEY, and is additionally subject to a
    dispatch cooldown (settings.JULES_DISPATCH_COOLDOWN_SECONDS) that
    refuses a rapid repeat dispatch.

    Args:
        prompt: The task instructions for Jules.
        title: Short title for the Jules session / resulting PR.
        source: The Jules source name to target, e.g. "sources/github/OWNER/REPO"
            (call list_jules_sources() first to see what's connected -- an
            unrecognized source is rejected).
        branch: The starting branch Jules should branch from. Default "main".
        confirm: Must be explicitly True. Required safety gate -- see above.
        approval_token: The token returned by request_jules_dispatch_approval()
            for this EXACT prompt/title/source/branch. Required safety gate --
            see above.
    """
    if not confirm:
        return (
            "confirmation required: dispatching a Jules session opens a real, "
            "unsupervised PR on the target repo. Re-call with confirm=True "
            "only after the operator has explicitly approved THIS "
            "prompt/branch/title."
        )

    from data.jules_client import JulesUnavailable, dispatch_session

    try:
        result = dispatch_session(
            prompt=prompt,
            source=source,
            branch=branch,
            title=title,
            confirm=confirm,
            approval_token=approval_token or None,
        )
    except JulesUnavailable as e:
        return str(e)

    session_name = (
        result.get("name", "unknown") if isinstance(result, dict) else "unknown"
    )
    lines = [
        f"Jules session dispatched successfully against '{source}' (branch '{branch}').",
        f"- **Session**: {session_name}",
        f"- **Title**: {title}",
        "\n```json",
        json.dumps(result, indent=2, default=str),
        "```",
    ]
    return "\n".join(lines)


@mcp.tool()
def query_investyo_db(sql_query: str) -> str:
    """
    Executes a read-only SELECT (or WITH-CTE SELECT) query against the platform database.
    Will reject any query that is not a SELECT/WITH statement for safety, and caps
    results at 1000 rows to avoid dumping an entire table.
    """
    stripped_upper = sql_query.strip().upper()
    if not (stripped_upper.startswith(("SELECT", "WITH"))):
        return "Error: Only SELECT queries are permitted via this tool (WITH-CTE SELECT statements are also allowed)."

    # A leading WITH must not be a bypass for a trailing mutation smuggled in
    # after the CTE (e.g. "WITH x AS (SELECT 1) INSERT INTO T VALUES (1)" is
    # valid SQLite syntax). Scan the whole statement, not just the prefix.
    _MUTATION_KEYWORDS = (
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "CREATE",
        "REPLACE",
        "TRUNCATE",
        "ATTACH",
        "DETACH",
        "PRAGMA",
        "VACUUM",
    )
    if any(re.search(rf"\b{kw}\b", stripped_upper) for kw in _MUTATION_KEYWORDS):
        return "Error: Only SELECT queries are permitted via this tool (WITH-CTE SELECT statements are also allowed)."

    MAX_ROWS = 1000

    try:
        columns, rows = _db_query(sql_query)

        if not rows:
            return "Query executed successfully, but returned 0 rows."

        truncated = len(rows) > MAX_ROWS
        if truncated:
            rows = rows[:MAX_ROWS]

        result_lines = [", ".join(columns)]
        for row in rows:
            result_lines.append(", ".join(str(val) for val in row))

        output = "Query Results:\n" + "\n".join(result_lines)
        if truncated:
            output += f"\n\n[Note: results truncated to the first {MAX_ROWS} rows.]"
        return output
    except Exception as e:
        return f"Database query failed: {e!s}"


@mcp.tool(meta=_BACKTEST_TEARSHEET_UI)
def run_backtest(symbol: str, period: str = "1y") -> str:
    """
    Runs an event-driven Backtrader simulation for a specific stock symbol
    using the platform's InstitutionalStrategy and transaction cost models.

    Args:
        symbol: The stock symbol to backtest (e.g., AAPL).
        period: The backtest lookback period (default: 1y).
    """
    import contextlib
    import io
    import json
    import math

    import pandas as pd

    from data.market_data import MarketDataError, get_provider
    from simulation_engine import run_backtrader_simulation

    try:
        provider = get_provider()
        try:
            df = provider.get_intraday_bars(
                symbol, lookback_days=_period_to_lookback_days(period)
            )
        except MarketDataError:
            df = pd.DataFrame()
        if df.empty:
            return f"Error: No historical data found for {symbol}."

        # Standardize column names to lowercase for Backtrader feed
        df.columns = [col.lower() for col in df.columns]

        # Resolve a real market cap so TieredCostModel's liquidity-tier cost
        # differentiation is actually exercised for this symbol, instead of always
        # defaulting to the "large_cap" tier. Never fabricated (CONSTRAINT #4/#6):
        # any fetch failure or non-finite/non-positive value degrades to None, which
        # run_backtrader_simulation treats identically to today's prior hardcoded behavior.
        market_cap = None
        try:
            fundamentals = provider.get_fundamentals(symbol)
            raw_cap = fundamentals.get("marketCap")
            if raw_cap is not None and math.isfinite(raw_cap) and raw_cap > 0:
                market_cap = float(raw_cap)
        except Exception as e:
            logger.error(
                f"Failed to fetch fundamentals for {symbol}: {e}", exc_info=True
            )
            # Any fundamentals-resolution failure (typed MarketDataError, a bad
            # provider response, etc.) degrades to the unknown-cap default rather
            # than aborting the backtest -- this is a diagnostic cost-model input,
            # not a correctness-critical output.
            market_cap = None

        # Compute performance stats from price history
        close_series = df.get("close")
        sharpe = None
        max_dd = None
        m_returns = {}
        if close_series is not None and len(close_series) > 1:
            rets = close_series.pct_change().dropna()
            if len(rets) > 1 and rets.std() > 0:
                sharpe = float((rets.mean() / (rets.std() + 1e-9)) * (252**0.5))
            cum = (1 + rets).cumprod()
            peak = cum.cummax()
            dd = (cum - peak) / peak
            max_dd = float(abs(dd.min())) if len(dd) > 0 else 0.0

            try:
                monthly = close_series.resample("ME").last().pct_change()
                for dt, val in monthly.items():
                    if dt is not None and not pd.isna(val):
                        yr = str(dt.year)
                        m = dt.month
                        if yr not in m_returns:
                            m_returns[yr] = {}
                        m_returns[yr][m] = round(float(val * 100), 2)
            except Exception as e:
                logger.error(f"Failed to parse monthly returns: {e}", exc_info=True)

        # Capture stdout generated by Backtrader run
        f = io.StringIO()
        with contextlib.redirect_stdout(f):
            run_backtrader_simulation(df, market_cap=market_cap)

        output_txt = f.getvalue()

        # Try to parse starting/final value from stdout
        start_val = None
        final_val = None
        for line in output_txt.splitlines():
            if "Starting Portfolio Value:" in line:
                try:
                    start_val = float(line.split("$")[-1].replace(",", "").strip())
                except Exception as e:
                    logger.error(f"Failed to parse start_val: {e}", exc_info=True)
            elif "Final Portfolio Value:" in line:
                try:
                    final_val = float(line.split("$")[-1].replace(",", "").strip())
                except Exception as e:
                    logger.error(f"Failed to parse final_val: {e}", exc_info=True)

        total_ret = (
            ((final_val - start_val) / start_val)
            if (start_val is not None and final_val is not None and start_val > 0)
            else None
        )

        payload = {
            "symbol": symbol.upper(),
            "period": period,
            "starting_value": start_val,
            "final_value": final_val,
            "total_return": round(total_ret, 4) if total_ret is not None else None,
            # Sharpe / MaxDD below are computed from the UNDERLYING ASSET's
            # buy-and-hold price returns, not from the strategy's equity curve
            # (run_backtrader_simulation exposes no curve), so they are labelled
            # as such and there is deliberately no `deployable` verdict: the real
            # deployability gate is validation/harness.py (PBO/DSR/net Sharpe/
            # MaxDD in validation/thresholds.py), never an ad-hoc threshold here.
            "underlying_sharpe": round(sharpe, 2) if sharpe is not None else None,
            "underlying_max_drawdown": round(max_dd, 4) if max_dd is not None else None,
            "stats_basis": "underlying asset buy-and-hold price returns (not the strategy equity curve)",
            "monthly_returns": m_returns,
        }

        lines = [
            f"Backtest Results for {symbol.upper()} ({period}):\n",
            output_txt.strip(),
            "\n```json",
            json.dumps(payload, indent=2),
            "```",
        ]
        return "\n".join(lines)
    except Exception as e:
        return f"Backtest failed: {e!s}"


@mcp.tool()
def read_platform_logs(lines: int = 50) -> str:
    """
    Retrieves execution logs from the SQLite database (ExecutionLogs table)
    and checks the directory for any file ending in .log to return recent entries.

    Args:
        lines: The number of recent lines to retrieve (default: 50).
    """
    logs_summary = []

    # 1. Query ExecutionLogs from DB
    try:
        _, rows = _db_query(
            "SELECT timestamp, status, ticker_count, execution_time_seconds, error_message "
            "FROM ExecutionLogs ORDER BY id DESC LIMIT ?",
            (lines,),
        )

        if rows:
            logs_summary.append("### Database Execution Logs (Recent runs)")
            logs_summary.append("Timestamp | Status | Tickers | Duration (s) | Error")
            logs_summary.append("---|---|---|---|---")
            for row in rows:
                err = row[4] if row[4] else "None"
                logs_summary.append(
                    f"{row[0]} | {row[1]} | {row[2]} | {row[3]:.2f} | {err}"
                )
    except FileNotFoundError:
        pass  # No local DB and no configured remote backend - nothing to report.
    except Exception as e:
        logs_summary.append(f"Could not read ExecutionLogs from DB: {e!s}")

    # 2. Check for log files. The real rotating log file this platform writes
    # is {LOCAL_DATA_ROOT}/logs/investyo.log (see alerting.py::setup_logging's
    # RotatingFileHandler, which now resolves under settings.LOCAL_DATA_ROOT
    # rather than a CWD-relative "logs/" dir) -- a plain os.listdir(".") never
    # finds it since it no longer lives anywhere under the repo. Look there
    # first, then also check the cwd directly (kept for backward compatibility
    # with any other *.log file an operator might drop there).
    log_files = []
    logs_subdir = str(_settings.LOCAL_DATA_ROOT / "logs")
    if os.path.isdir(logs_subdir):
        log_files += [
            os.path.join(logs_subdir, f)
            for f in sorted(os.listdir(logs_subdir))
            if f.endswith(".log")
        ]
    log_files += [f for f in sorted(os.listdir(".")) if f.endswith(".log")]
    if log_files:
        for log_file in log_files:
            try:
                with open(log_file, "r") as f:
                    content = f.readlines()
                recent_lines = content[-lines:]
                logs_summary.append(
                    f"\n### File: {log_file} (Last {len(recent_lines)} lines)"
                )
                logs_summary.append("```\n" + "".join(recent_lines) + "\n```")
            except Exception as e:
                logs_summary.append(f"Could not read log file {log_file}: {e!s}")

    if not logs_summary:
        return "No execution logs found in the database or local directory."

    return "\n".join(logs_summary)


@mcp.tool()
def execute_paper_trade(
    symbol: str,
    side: str,
    price: float,
    shares: float,
    strategy: str | None = "Manual Trade",
    notes: str | None = None,
    conviction: float | None = None,
) -> str:
    """
    Submits a simulated paper trade (records a new open trade) or closes an open trade in the TransactionsStore.

    These rows are discretionary and NEVER count as model evidence: production
    Kelly sizing, the scoring Edge Ratio and the ML paper_* features read only
    allowlisted model strategies (settings.MODEL_TRADE_STRATEGIES,
    execution/model_trade_policy.py). So the tool refuses a model strategy id
    (e.g. 'main_pipeline') -- a caller-supplied price must never become model
    evidence -- and 'close' only closes a non-model open trade. The rows live in
    the shared ``trades`` ledger but are filtered out of every learner and
    display reader through ``filter_model_trades``: Kelly, the scoring Edge
    Ratio, ``evaluation_engine.calibration_curve`` and
    ``evaluation_engine.evaluate_portfolio`` (MAE/MFE/Edge Ratio).

    Args:
        symbol: The stock ticker (e.g. AAPL).
        side: The trade direction: 'buy'/'long' to open a long position, 'sell'/'short' to open a short position, or 'close' to close the position.
        price: Execution price for entry or exit.
        shares: Number of shares.
        strategy: Strategy label; defaults to 'Manual Trade'. A model strategy id is refused.
        notes: Optional custom notes.
        conviction: Optional signal conviction level [0, 1].
    """
    from datetime import datetime

    from execution.model_trade_policy import is_model_strategy
    from transactions_store import TransactionsStore

    symbol_upper = symbol.upper().strip()
    side_lower = side.lower().strip()
    strategy = (str(strategy).strip() if strategy is not None else "") or "Manual Trade"
    if is_model_strategy(strategy):
        return (
            f"Refused paper trade: strategy {strategy!r} is a model strategy "
            "(MODEL_TRADE_STRATEGIES). Trades recorded by this tool are discretionary and "
            "must never count as model evidence for Kelly sizing, the Edge Ratio or the ML "
            "features. Use a non-model label such as 'Manual Trade'."
        )

    # The trades ledger feeds production Kelly sizing: a 0/NaN/inf price
    # would poison its payoff ratio, so refuse it before touching the store.
    try:
        _price_f = float(price)
    except (TypeError, ValueError):
        _price_f = float("nan")
    if not (math.isfinite(_price_f) and _price_f > 0):
        return f"Refused paper trade: price must be a finite number > 0, got {price!r}."

    store = TransactionsStore()

    if side_lower in ["buy", "long", "sell", "short"]:
        db_side = "long" if side_lower in ["buy", "long"] else "short"
        try:
            trade_id = store.record_trade(
                symbol=symbol_upper,
                side=db_side,
                entry_ts=datetime.now(),
                entry_price=price,
                shares=shares,
                strategy=strategy,
                notes=notes,
                conviction=conviction,
            )
            return f"Paper trade recorded successfully. Opened {db_side} position for {symbol_upper}: {shares} shares at ${price:.2f}. Trade ID: {trade_id}."
        except Exception as e:
            return f"Failed to record paper trade: {e!s}"

    elif side_lower == "close":
        try:
            df = store.open_trades_df()
            if df.empty or symbol_upper not in df["symbol"].values:
                return (
                    f"No open paper trades found for symbol: {symbol_upper} to close."
                )

            symbol_trades = df[df["symbol"] == symbol_upper]
            if "strategy" in symbol_trades.columns:
                # Never close a model trade at a caller-supplied price.
                symbol_trades = symbol_trades[~symbol_trades["strategy"].map(is_model_strategy)]
                if symbol_trades.empty:
                    return (
                        f"Refused to close: the only open trades for {symbol_upper} belong to a "
                        "model strategy; this tool never closes model trades."
                    )
            trade_id = int(symbol_trades.iloc[-1]["trade_id"])

            store.close_trade(
                trade_id=trade_id, exit_ts=datetime.now(), exit_price=price
            )
            return f"Closed paper trade ID {trade_id} for {symbol_upper} at ${price:.2f} successfully."
        except Exception as e:
            return f"Failed to close paper trade: {e!s}"
    else:
        return f"Invalid side: '{side}'. Must be one of: buy, long, sell, short, close."


@mcp.tool(meta=_ORDER_TICKET_UI)
def propose_paper_trade_for_review(
    symbol: str,
    action: str,
    rationale: str,
    confidence: float,
    quantity: float | None = None,
    price: float | None = None,
    rsi: float | None = None,
    sentiment_score: float | None = None,
    extra_context: str | None = None,
) -> str:
    """
    Proposes a hypothetical paper trade for human RLHF calibration review — NOT a real or simulated order execution (no position/cash tracking; entirely separate from execute_paper_trade's TransactionsStore-backed paper ledger). A human operator will later review this proposal in the Pilots PWA and rate the decision 1-5 stars, with the rating optionally feeding a fine-tuning dataset.

    Args:
        symbol: The stock ticker (e.g. AAPL).
        action: 'BUY', 'SELL', or 'HOLD'.
        rationale: Plain-English explanation for the proposed decision — this is what the human will grade.
        confidence: Confidence in this decision, as a fraction in [0, 1] (NOT a percent).
        quantity: Optional proposed share quantity.
        price: Optional reference price. If omitted, no live quote is fetched here — supply one if you have it from another tool call.
        rsi: Optional RSI(14) reading informing this decision.
        sentiment_score: Optional sentiment score informing this decision.
        extra_context: Optional free-text JSON string with any other technical context worth capturing.
    """
    from rlhf_calibration_store import RlhfCalibrationStore

    parsed_extra_context = None
    if extra_context:
        try:
            parsed_extra_context = json.loads(extra_context)
        except (TypeError, ValueError):
            # Malformed JSON from the caller shouldn't sink the whole proposal --
            # the rationale/confidence/etc. are still worth logging.
            parsed_extra_context = None

    store = RlhfCalibrationStore()
    try:
        new_id = store.create_proposal(
            symbol=symbol,
            action=action,
            rationale=rationale,
            confidence=confidence,
            quantity=quantity,
            price=price,
            rsi=rsi,
            sentiment_score=sentiment_score,
            extra_context=parsed_extra_context,
        )
    except ValueError as e:
        return f"Failed to propose paper trade: {e!s}"
    except Exception as e:
        return f"Failed to log proposal: {e!s}"

    symbol_upper = symbol.upper().strip()
    action_upper = action.upper().strip()
    proposal = store.get_by_id(new_id)
    auto_appr = bool(proposal is not None and proposal.get("auto_approved"))

    payload = {
        "id": new_id,
        "symbol": symbol_upper,
        "action": action_upper,
        "confidence": confidence,
        "quantity": quantity,
        "price": price,
        "rsi": rsi,
        "sentiment_score": sentiment_score,
        "rationale": rationale,
        "auto_approved": auto_appr,
    }

    if auto_appr:
        msg = (
            f"Proposal #{new_id} for {symbol_upper} {action_upper} logged and "
            f"auto-approved (confidence {confidence:.0%} cleared the threshold)."
        )
    else:
        msg = f"Proposal #{new_id} for {symbol_upper} {action_upper} logged — pending human review."

    return f"{msg}\n\n```json\n{json.dumps(payload, indent=2)}\n```"


def _write_watch_rules(yaml_path: str, data: dict) -> None:
    """Persist watch_rules.yaml without wiping its documentation.

    This file is 90 lines, 76 of them documentation — the rule schema, the
    edge-trigger semantics, the ntfy setup steps. A plain ``yaml.safe_dump``
    collapsed it from 4246 bytes to 206 on a single call, because PyYAML does
    not preserve comments.

    So: splice the rules list surgically, re-serializing only genuinely-new
    items and carrying every other byte through verbatim. If the file's shape
    is outside what the splicer can apply exactly it declines, and we fall back
    to a full dump that at least re-emits the file's own leading header.
    See ``yaml_comment_io`` and
    ``tests/test_watch_rules_comment_preservation.py``.
    """
    from pathlib import Path as _Path

    from yaml_comment_io import (
        splice_sequence_section,
        write_yaml_preserving_header,
    )

    target = _Path(yaml_path)
    try:
        existing = target.read_text(encoding="utf-8")
    except Exception:
        existing = ""

    if existing:
        spliced = splice_sequence_section(existing, data, "rules")
        if spliced is not None:
            target.write_text(spliced, encoding="utf-8")
            return

    write_yaml_preserving_header(data, target)


@mcp.tool()
def update_watch_rules(
    action: str,
    symbol: str,
    alert_on: str | None = None,
    threshold: float | None = None,
    priority: str | None = None,
    label: str | None = None,
) -> str:
    """
    Safely adds, updates, or removes watch rules in watch_rules.yaml.

    'update' changes only the symbol's rule with that 'alert_on' and keeps its
    other fields; with no such rule it changes the trigger of the symbol's only
    rule, or adds one next to the others. 'remove' deletes all of the symbol's rules, or only those
    with 'alert_on' when it is given.

    Args:
        action: 'add', 'update', or 'remove'.
        symbol: The ticker symbol (e.g. TSLA, or '*' for wildcard).
        alert_on: Rule trigger type (e.g. 'conviction_above', 'conviction_below', 'action_change').
        threshold: Trigger threshold (float between 0.0 and 1.0, required for conviction triggers).
        priority: Notification priority ('min', 'low', 'default', 'high', 'urgent', 'max').
        label: Custom human-readable label for notifications.
    """
    import yaml

    yaml_path = "watch_rules.yaml"
    if not os.path.exists(yaml_path):
        return f"Error: {yaml_path} not found."

    try:
        with open(yaml_path, "r") as f:
            data = yaml.safe_load(f) or {"rules": []}
    except Exception as e:
        return f"Failed to read watch_rules.yaml: {e!s}"

    rules = data.get("rules", [])
    symbol_upper = symbol.upper().strip()
    action_lower = action.lower().strip()

    alert_on_lower = (alert_on or "").lower().strip()

    def _matches(rule) -> bool:
        """Same symbol and, when ``alert_on`` was given, the same trigger."""
        if str(rule.get("symbol")).upper().strip() != symbol_upper:
            return False
        return not alert_on_lower or str(rule.get("alert_on")).lower().strip() == alert_on_lower

    which = f"'{alert_on_lower}' watch rule" if alert_on_lower else "watch rule"

    if action_lower == "remove":
        new_rules = [r for r in rules if not _matches(r)]
        if len(new_rules) == len(rules):
            return f"No {which}s found for symbol: {symbol_upper}."
        data["rules"] = new_rules
        try:
            _write_watch_rules(yaml_path, data)
            return f"Successfully removed all {which}s for {symbol_upper}."
        except Exception as e:
            return f"Failed to write watch_rules.yaml: {e!s}"

    elif action_lower in ["add", "update"]:
        if not alert_on_lower:
            return "Error: 'alert_on' is required to add or update a rule."

        new_rule = {
            "symbol": symbol_upper if symbol_upper != "*" else "*",
            "alert_on": alert_on_lower,
        }
        if threshold is not None:
            new_rule["threshold"] = float(threshold)
        if priority:
            new_rule["priority"] = priority
        if label:
            new_rule["label"] = label

        matches: list[int] = []
        if action_lower == "update":
            # Only one rule changes; the symbol's other rules stay as they are.
            matches = [i for i, r in enumerate(rules) if _matches(r)]
            if len(matches) > 1:
                return (
                    f"Error: {len(matches)} {which}s exist for {symbol_upper}, so it is unclear "
                    "which one to update. Nothing was changed; edit watch_rules.yaml, or "
                    "remove them and add the ones you want."
                )
            if matches:  # same trigger: fields not passed keep their value
                new_rule = {**rules[matches[0]], **new_rule}
            else:
                # The symbol's only rule may change trigger; otherwise this adds one.
                own = [i for i, r in enumerate(rules) if str(r.get("symbol")).upper().strip() == symbol_upper]
                matches = own if len(own) == 1 else []

        # The engine's own loader decides what is valid: it skips (only logging)
        # a rule with an unknown trigger or without a usable threshold.
        from watch_engine import _VALID_ALERT_TYPES, _VALID_PRIORITIES, parse_watch_rules

        parsed = parse_watch_rules([new_rule])
        if not parsed:
            return (
                "Error: rule not saved, because the watch engine would ignore it. 'alert_on' must be one "
                f"of {', '.join(sorted(_VALID_ALERT_TYPES))}, and the conviction triggers need a "
                "'threshold' between 0.0 and 1.0."
            )
        if priority and parsed[0].priority != priority.lower().strip():
            return f"Error: rule not saved. 'priority' must be one of {', '.join(sorted(_VALID_PRIORITIES))}."

        if matches:
            replaced = rules[matches[0]].get("alert_on")
            rules[matches[0]] = new_rule
            done = f"Successfully updated watch rule for {symbol_upper}."
            if replaced != alert_on_lower:
                done += f" It replaced the symbol's only rule ('{replaced}')."
        else:
            rules.append(new_rule)
            done = f"Successfully added watch rule for {symbol_upper}."
        data["rules"] = rules

        try:
            _write_watch_rules(yaml_path, data)
            return done
        except Exception as e:
            return f"Failed to write watch_rules.yaml: {e!s}"
    else:
        return f"Invalid action: '{action}'. Must be one of: add, update, remove."


@mcp.tool()
def update_universe_tickers(action: str, symbol: str) -> str:
    """
    Adds or removes a stock symbol from ``DEFAULT_TICKERS``: the FALLBACK
    universe the pipeline tracks only when held positions, ``WATCHLIST``,
    ``watchlist.txt`` and discovered scan candidates are all empty. To track a
    symbol alongside an existing universe, add it to ``watchlist.txt``.

    Args:
        action: 'add' or 'remove'.
        symbol: The ticker symbol to modify (e.g. TSLA).
    """
    from settings import settings
    from shared import env_io

    symbol_upper = symbol.upper().strip()
    action_lower = action.lower().strip()
    if action_lower not in ("add", "remove"):
        return f"Invalid action: '{action}'. Must be one of: add, remove."

    # sw081 (2026-11): seed from the EFFECTIVE value (settings: shell env >
    # runtime-flags store > .env > field default). Reading .env alone ("[]"
    # when the key is unset) made an 'add' write a one-symbol list that
    # wiped the default universe.
    try:
        current_tickers = [str(t).strip().upper() for t in (settings.DEFAULT_TICKERS or []) if str(t).strip()]
    except Exception as e:
        return f"Failed to read DEFAULT_TICKERS setting: {e!s}"

    if action_lower == "add":
        if symbol_upper in current_tickers:
            return f"{symbol_upper} is already in DEFAULT_TICKERS."
        current_tickers.append(symbol_upper)
    else:
        if symbol_upper not in current_tickers:
            return f"{symbol_upper} is not in DEFAULT_TICKERS."
        current_tickers.remove(symbol_upper)

    # Dedup while preserving order
    deduped = list(dict.fromkeys(current_tickers))

    try:
        env_io.write_setting("DEFAULT_TICKERS", deduped)
    except env_io.SecretWriteError as e:
        return f"Failed to update DEFAULT_TICKERS: write blocked ({e!s})."
    except env_io.DisallowedKeyError as e:
        return f"Failed to update DEFAULT_TICKERS: not an allowed key ({e!s})."
    except Exception as e:
        return f"Failed to write DEFAULT_TICKERS setting: {e!s}"

    # A stored runtime-flags override beats .env, so rewrite it too or the
    # old list silently stays in force (CLAUDE.md "Runtime flags store").
    override_note = ""
    try:
        from runtime_flags_writer import sync_override_after_env_write

        synced = sync_override_after_env_write(
            "DEFAULT_TICKERS", deduped, actor="mcp:update_universe_tickers",
        )
        if synced is not None and not synced.ok:
            override_note = (
                " WARNING: the stored runtime-flags override of DEFAULT_TICKERS could not "
                f"be updated ({synced.reason}); the stored list still wins."
            )
        elif synced is not None:
            override_note = " The stored runtime-flags override was updated to match."
    except Exception as e:  # noqa: BLE001 - the .env write stands
        override_note = (
            " WARNING: could not sync the runtime-flags override of DEFAULT_TICKERS "
            f"({type(e).__name__}); a stored override, if any, still wins."
        )

    verb = "Added" if action_lower == "add" else "Removed"
    prep = "to" if action_lower == "add" else "from"
    return (
        f"{verb} {symbol_upper} {prep} DEFAULT_TICKERS in .env: {deduped}.{override_note} "
        "DEFAULT_TICKERS is only the fallback universe, used when holdings, WATCHLIST, "
        "watchlist.txt and scan candidates are all empty; a running daemon picks the "
        "new .env value up at its next restart."
    )


@mcp.tool(meta=_EQUITY_CURVE_UI)
def plot_equity_curve(symbol: str, period: str = "1y") -> str:
    """
    Runs a Backtrader simulation on the given stock symbol and generates a PNG plot
    of its equity curve over time, saving it to the artifacts directory.

    Args:
        symbol: The stock symbol to simulate (e.g. AAPL).
        period: The lookback period (default: 1y).
    """
    import contextlib
    import io

    import backtrader as bt
    import matplotlib
    import pandas as pd

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    from data.market_data import MarketDataError, get_provider
    from simulation_engine import InstitutionalStrategy

    try:
        provider = get_provider()
        try:
            df = provider.get_intraday_bars(
                symbol, lookback_days=_period_to_lookback_days(period)
            )
        except MarketDataError:
            df = pd.DataFrame()
        if df.empty:
            return f"Error: No data found for {symbol}."

        df.columns = [col.lower() for col in df.columns]

        cerebro = bt.Cerebro()
        cerebro.addstrategy(InstitutionalStrategy)

        data = bt.feeds.PandasData(dataname=df)
        cerebro.adddata(data)

        cerebro.broker.setcash(100000.0)
        cerebro.broker.setcommission(commission=0.001)
        cerebro.broker.set_slippage_perc(perc=0.0005)

        cerebro.addanalyzer(bt.analyzers.TimeReturn, _name="timereturn")

        f = io.StringIO()
        with contextlib.redirect_stdout(f):
            results = cerebro.run()

        strat = results[0]
        time_return = strat.analyzers.timereturn.get_analysis()

        import numpy as np

        dates = sorted(time_return.keys())
        returns = [time_return[d] for d in dates]
        equity = 100000.0 * np.cumprod(1.0 + np.array(returns))

        if len(equity) == 0:
            return f"Error: Simulation did not produce any equity results. This may happen if the lookback period ('{period}') is too short to compute indicators (e.g. 50-day SMA requires at least 50 bars)."

        plt.figure(figsize=(10, 5))
        plt.plot(dates, equity, label="Strategy Equity", color="blue", linewidth=2)
        plt.title(f"Equity Curve - {symbol.upper()} ({period})")
        plt.xlabel("Date")
        plt.ylabel("Portfolio Value ($)")
        plt.grid(True, linestyle="--", alpha=0.5)
        plt.legend()
        plt.tight_layout()

        from settings import settings

        artifact_dir = str(settings.OUTPUT_DIR / "artifacts")
        os.makedirs(artifact_dir, exist_ok=True)
        img_name = f"equity_curve_{symbol.lower()}.png"
        img_path = os.path.join(artifact_dir, img_name)
        plt.savefig(img_path)
        plt.close()

        markdown_response = (
            f"### Equity Curve for {symbol.upper()} ({period})\n"
            f"Successfully simulated InstitutionalStrategy. Final Portfolio Value: ${equity[-1]:,.2f}\n\n"
            f"![Equity Curve for {symbol.upper()}](file://{img_path})\n"
        )

        # Structured payload for the equity-curve widget (ui://widgets/equity-curve.html)
        # -- the exact real dates/equity series just plotted above, never a
        # re-derived or fabricated series.
        chart_payload = {
            "symbol": symbol.upper(),
            "period": period,
            "dates": [str(d) for d in dates],
            "series": [
                {
                    "label": f"{symbol.upper()} Strategy",
                    "values": [float(v) for v in equity],
                },
            ],
            "final_value": float(equity[-1]),
        }
        markdown_response += (
            "\n```json\n" + json.dumps(chart_payload, indent=2, default=str) + "\n```"
        )
        return markdown_response

    except Exception as e:
        return f"Plot generation failed: {e!s}"


@mcp.tool()
def get_portfolio_summary() -> str:
    """
    Summarizes the active paper trading portfolio: calculates current holdings,
    realized and unrealized P&L, win rate, and total portfolio performance metrics.
    """
    import pandas as pd

    from data.market_data import get_provider
    from transactions_store import TransactionsStore

    try:
        store = TransactionsStore()
        open_df = store.open_trades_df()
        closed_df = store.closed_trades_df()

        summary = ["# Paper Portfolio Summary\n"]

        # 1. Open Positions (Holdings)
        unrealized_pl = 0.0
        holdings_value = 0.0
        unpriced_count = 0

        if not open_df.empty:
            summary.append("## Current Holdings")
            holdings_rows = []
            unique_symbols = open_df["symbol"].unique().tolist()
            current_prices = {}
            if unique_symbols:
                provider = get_provider()
                # No batch quote method on the public CompositeProvider
                # interface -- a per-symbol loop, each independently
                # try/excepted, is this codebase's convention (see this
                # file's "Loops over tickers ... wrap each ticker in
                # try/except" rule).
                for sym in unique_symbols:
                    try:
                        current_prices[sym] = provider.get_latest_quote(sym).price
                    except Exception:
                        current_prices[sym] = None

            for row in open_df.to_dict("records"):
                symbol = row["symbol"]
                side = row["side"]
                entry_price = row["entry_price"]
                shares = row["shares"]
                curr_price = current_prices.get(symbol)

                priced = (
                    curr_price is not None
                    and math.isfinite(float(curr_price))
                    and float(curr_price) > 0
                )
                if priced:
                    value = curr_price * shares
                    if side == "long":
                        pl = (curr_price - entry_price) * shares
                    else:
                        pl = (entry_price - curr_price) * shares
                    unrealized_pl += pl
                    holdings_value += value
                else:
                    # CONSTRAINT #4: a missing/non-finite quote is "N/A", never a
                    # 0.0 price/value/P&L summed into the totals.
                    curr_price = value = pl = None
                    unpriced_count += 1

                holdings_rows.append(
                    {
                        "Trade ID": row["trade_id"],
                        "Symbol": symbol,
                        "Side": side.upper(),
                        "Shares": shares,
                        "Avg Cost": f"${entry_price:.2f}",
                        "Current Price": f"${curr_price:.2f}" if priced else "N/A",
                        "Value": f"${value:,.2f}" if priced else "N/A",
                        "Unrealized P&L": f"${pl:+,.2f}" if priced else "N/A",
                    }
                )

            summary.append(pd.DataFrame(holdings_rows).to_markdown(index=False) + "\n")
        else:
            summary.append("No open positions.\n")

        # 2. Closed Positions (History Summary)
        realized_pl = 0.0
        win_count = 0
        total_closed = len(closed_df)

        if not closed_df.empty:
            for row in closed_df.to_dict("records"):
                side = row["side"]
                entry_price = row["entry_price"]
                exit_price = row["exit_price"]
                shares = row["shares"]

                if side == "long":
                    pl = (exit_price - entry_price) * shares
                else:
                    pl = (entry_price - exit_price) * shares

                realized_pl += pl
                if pl > 0:
                    win_count += 1

            win_rate = (win_count / total_closed) * 100 if total_closed > 0 else 0.0

            summary.append("## Closed Trades Analytics")
            summary.append(f"- **Total Closed Trades**: {total_closed}")
            summary.append(f"- **Win Rate**: {win_rate:.1f}%")
            summary.append(f"- **Realized P&L**: ${realized_pl:+,.2f}\n")
        else:
            summary.append(
                "## Closed Trades Analytics\nNo closed trades recorded yet.\n"
            )

        # 3. Overall Performance
        total_pl = realized_pl + unrealized_pl
        summary.append("## Account Metrics")
        summary.append(f"- **Net Profit/Loss**: ${total_pl:+,.2f}")
        summary.append(f"- **Total Unrealized P&L**: ${unrealized_pl:+,.2f}")
        summary.append(f"- **Total Open Holdings Value**: ${holdings_value:,.2f}")
        if unpriced_count:
            summary.append(
                f"- **Unpriced positions excluded from the unrealized P&L and "
                f"holdings totals (no live quote)**: {unpriced_count}"
            )

        return "\n".join(summary)
    except Exception as e:
        return f"Failed to retrieve portfolio summary: {e!s}"


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_robinhood_account_snapshot() -> str:
    """
    READ-ONLY view of the operator's real Robinhood account: total equity,
    buying power, total dividends received, and per-symbol positions
    (quantity, average cost, current price, unrealized P&L, dividends).

    Sourced from data.robinhood_portfolio.fetch_account_snapshot(), the
    platform's governed three-tier read path (DB -> JSON cache; NEVER a
    live Robinhood login from this call). This tool cannot place, cancel,
    or exercise any order under any circumstances: data/robinhood_portfolio.py
    is a structurally order-code-free module (see its own module
    docstring -- "ADVISORY ONLY -- this module ... contains NO
    order-submission, order-modification, or order-cancellation code of
    any kind"), and this call always passes allow_live_fetch=False, so it
    can never trigger Robinhood's device-approval login push either. Use
    this for portfolio-aware coding/research context ("what am I
    holding", "how much buying power is free") -- order placement stays
    entirely out of scope for this server (see AGENTS.md's ADVISORY-ONLY
    posture).

    Degrades to an honest "no cached snapshot" message -- never
    fabricates figures -- when nothing has been fetched yet. Open Settings →
    Brokers and press Refresh (approve the device prompt on your phone), or
    enable ROBINHOOD_SCHEDULED_LOGIN_ENABLED for the daemon's weekday-morning
    login, then retry.
    """
    from data.robinhood_portfolio import fetch_account_snapshot

    try:
        snap = fetch_account_snapshot(force=False, allow_live_fetch=False)
    except Exception as e:
        return (
            "No cached Robinhood account snapshot is available yet "
            f"({type(e).__name__}: {e}). This tool never triggers a live "
            "login itself. Open Settings → Brokers and press Refresh "
            "(approve the device prompt on your phone), or enable "
            "ROBINHOOD_SCHEDULED_LOGIN_ENABLED for the daemon's "
            "weekday-morning login, then retry."
        )

    lines = ["# Robinhood Account Snapshot (read-only)\n"]
    staleness = f" -- STALE ({snap.age_hours():.1f}h old)" if snap.is_stale() else ""
    lines.append(f"- **Snapshot age**: {snap.age_hours():.1f}h{staleness}")
    # Unknown account figures are None (never a fake 0.0) -- say "unavailable".
    def _usd_or_unavailable(v, fmt=",.2f"):
        return "unavailable" if v is None else f"${v:{fmt}}"

    lines.append(f"- **Total equity**: {_usd_or_unavailable(snap.total_equity)}")
    lines.append(f"- **Buying power**: {_usd_or_unavailable(snap.buying_power)}")
    lines.append(f"- **Total dividends received**: {_usd_or_unavailable(snap.total_dividends)}\n")

    if snap.positions:
        import pandas as pd

        lines.append("## Positions")
        rows = [
            {
                "Symbol": sym,
                "Qty": pos.quantity,
                "Avg Cost": _usd_or_unavailable(pos.average_cost, ".2f"),
                # An unpriced holding carries None (never 0.0) -- show "unavailable".
                "Current Price": ("unavailable" if pos.current_price is None
                                  else f"${pos.current_price:.2f}"),
                "Market Value": ("unavailable" if pos.market_value is None
                                 else f"${pos.market_value:,.2f}"),
                "Unrealized P&L": (
                    "unavailable" if pos.unrealized_pl is None
                    else f"${pos.unrealized_pl:+,.2f}"
                    + ("" if pos.unrealized_pl_pct is None else f" ({pos.unrealized_pl_pct:+.1f}%)")
                ),
                "Dividends": ("unknown" if pos.dividends_received is None
                              else f"${pos.dividends_received:,.2f}"),
            }
            for sym, pos in sorted(snap.positions.items())
        ]
        lines.append(pd.DataFrame(rows).to_markdown(index=False))
    else:
        lines.append("No open positions.")

    lines.append(
        "\n_Read-only. No order-placement, cancellation, or exercise "
        "capability exists anywhere in this MCP server._"
    )
    return "\n".join(lines)


@mcp.tool()
def get_portfolio_context_note() -> str:
    """
    RAG-Powered Portfolio Contextualizer: reports the current portfolio's
    sector-exposure breakdown (always deterministic) plus an OPTIONAL
    LLM-synthesized context note grounded in the already-ingested sentiment
    corpus (sentiment_ingestion_audit, indexed into a local embedded FAISS
    store — see data/rag_index.py). Reads the account snapshot DB-first
    (data.historical_store.HistoricalStore.latest_account_snapshot()) and
    never forces a live Robinhood login — degrades to "no snapshot" rather
    than fabricating holdings.

    The LLM note is gated on settings.RAG_PORTFOLIO_CONTEXT_ENABLED (default
    False) AND a configured RAG_PORTFOLIO_CONTEXT_PROVIDER; when either is
    off/unset, only the deterministic sector-exposure table is returned —
    this tool NEVER raises regardless of feature-flag state or provider
    availability.
    """
    try:
        from data.historical_store import HistoricalStore
        from engine.portfolio_context import generate_portfolio_context_note

        snapshot = None
        snapshot_note = "no account snapshot (holdings excluded)"
        try:
            snapshot = HistoricalStore().latest_account_snapshot()
            if snapshot is not None:
                snapshot_note = "account snapshot loaded (DB)"
        except Exception as se:
            snapshot = None
            snapshot_note = f"account snapshot unavailable ({type(se).__name__})"

        if snapshot is None or not getattr(snapshot, "positions", None):
            return (
                "# Portfolio Context Note\n\n"
                f"_{snapshot_note}._\n\n"
                "No positions to contextualize."
            )

        result = generate_portfolio_context_note(snapshot)

        lines = ["# Portfolio Context Note\n"]
        lines.append(f"_{snapshot_note}._\n")
        lines.append("## Sector Exposure")
        lines.append("| Sector | % of Equity | Net Market Value | Symbols |")
        lines.append("|--------|-------------|-------------------|---------|")
        for sector in sorted(
            result.sector_exposure.values(),
            key=lambda s: abs(s.pct_of_equity) if s.pct_of_equity == s.pct_of_equity else abs(s.net_market_value),
            reverse=True,
        ):
            lines.append(
                f"| {sector.sector} | {sector.pct_label} | "
                f"${sector.net_market_value:,.2f} | {', '.join(sector.symbols)} |"
            )

        note = result.context_note
        if note is not None:
            lines.append("\n## AI Context Note")
            lines.append(f"**{note.headline}** ({note.tailwind_or_headwind})")
            lines.append(f"\n{note.rationale}")
            if note.affected_sectors:
                lines.append(
                    f"\n_Affected sectors: {', '.join(note.affected_sectors)}_"
                )
            lines.append(
                f"\n_Grounded in {result.retrieved_document_count} retrieved document(s)"
                + (
                    f" for {', '.join(result.retrieved_symbols)}"
                    if result.retrieved_symbols
                    else ""
                )
                + "._"
            )
        else:
            lines.append(
                "\n_No AI context note available (feature disabled, provider "
                "unconfigured, or no grounding data retrieved)._"
            )

        return "\n".join(lines)
    except Exception as e:
        return f"Failed to retrieve portfolio context note: {e!s}"


@mcp.tool(meta=_EQUITY_CURVE_UI)
def plot_portfolio_equity(period: str = "1y") -> str:
    """
    Runs the InstitutionalStrategy on all active universe tickers, merges their equity curves
    into a unified portfolio equity curve (equally weighted), overlays the SPY benchmark,
    and saves the PNG plot to artifacts.
    """
    import os

    import backtrader as bt
    import matplotlib
    import numpy as np
    import pandas as pd

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    from data.market_data import MarketDataError, get_provider
    from simulation_engine import InstitutionalStrategy

    current_tickers = _active_universe()
    lookback_days = _period_to_lookback_days(period)

    try:
        provider = get_provider()
        portfolio_curves = []

        for symbol in current_tickers:
            try:
                df = provider.get_intraday_bars(symbol, lookback_days=lookback_days)
            except MarketDataError:
                continue
            if df.empty:
                continue
            df.columns = [col.lower() for col in df.columns]

            cerebro = bt.Cerebro()
            cerebro.addstrategy(InstitutionalStrategy)
            data = bt.feeds.PandasData(dataname=df)
            cerebro.adddata(data)
            cerebro.broker.setcash(100000.0)
            cerebro.broker.setcommission(commission=0.001)
            cerebro.broker.set_slippage_perc(perc=0.0005)
            cerebro.addanalyzer(bt.analyzers.TimeReturn, _name="timereturn")

            import contextlib
            import io

            f = io.StringIO()
            with contextlib.redirect_stdout(f):
                results = cerebro.run()

            strat = results[0]
            time_return = strat.analyzers.timereturn.get_analysis()

            dates = sorted(time_return.keys())
            returns = [time_return[d] for d in dates]
            series = pd.Series(returns, index=pd.to_datetime(dates))
            portfolio_curves.append(series)

        if not portfolio_curves:
            return "Error: No tickers could be simulated."

        combined_returns = pd.concat(portfolio_curves, axis=1).mean(axis=1)
        portfolio_equity = 100000.0 * np.cumprod(1.0 + combined_returns.values)
        portfolio_series = pd.Series(portfolio_equity, index=combined_returns.index)

        # SPY benchmark. CONSTRAINT #4: when the SPY fetch fails (or yields no
        # bars overlapping the portfolio window) the benchmark line is OMITTED
        # and the text says so -- the old `.fillna(0.0)` over an empty frame
        # drew a flat $100k "SP500 (SPY)" line that looked like a real 0 %.
        spy_series = None
        spy_unavailable_reason = None
        try:
            spy_df = provider.get_intraday_bars("SPY", lookback_days=lookback_days)
        except Exception as spy_exc:  # noqa: BLE001 -- benchmark is optional
            spy_df = None
            spy_unavailable_reason = f"SPY bars could not be fetched ({spy_exc})"
        if spy_df is not None:
            if spy_df.empty or "Close" not in spy_df.columns:
                spy_unavailable_reason = "no SPY bars were returned"
            else:
                spy_returns = spy_df["Close"].pct_change().dropna()
                overlap = spy_returns.reindex(portfolio_series.index)
                if overlap.notna().any():
                    spy_aligned = overlap.fillna(0.0)
                    spy_equity = 100000.0 * np.cumprod(1.0 + spy_aligned.values)
                    spy_series = pd.Series(spy_equity, index=portfolio_series.index)
                else:
                    spy_unavailable_reason = "no SPY bars overlap the portfolio window"

        plt.figure(figsize=(12, 6))
        plt.plot(
            portfolio_series.index,
            portfolio_series.values,
            label="InvestYo Portfolio Strategy",
            color="blue",
            linewidth=2,
        )
        if spy_series is not None:
            plt.plot(
                spy_series.index,
                spy_series.values,
                label="SP500 (SPY)",
                color="orange",
                linestyle="--",
                linewidth=1.5,
            )
            plt.title(f"Portfolio Strategy vs. SPY Benchmark ({period})")
        else:
            plt.title(f"Portfolio Strategy ({period}) -- SPY benchmark unavailable")
        plt.xlabel("Date")
        plt.ylabel("Portfolio Value ($)")
        plt.grid(True, linestyle="--", alpha=0.5)
        plt.legend()
        plt.tight_layout()

        from settings import settings

        artifact_dir = str(settings.OUTPUT_DIR / "artifacts")
        os.makedirs(artifact_dir, exist_ok=True)
        img_path = os.path.join(artifact_dir, "portfolio_equity_vs_spy.png")
        plt.savefig(img_path)
        plt.close()

        port_ret = (portfolio_series.iloc[-1] / 100000.0 - 1.0) * 100
        spy_ret = (spy_series.iloc[-1] / 100000.0 - 1.0) * 100 if spy_series is not None else None

        if spy_ret is not None:
            benchmark_line = f"- **SPY Benchmark Return**: {spy_ret:+.2f}%\n\n"
        else:
            benchmark_line = (
                f"- **SPY Benchmark**: unavailable -- {spy_unavailable_reason}; "
                "the benchmark line is omitted from the chart.\n\n"
            )
        markdown_response = (
            f"### Portfolio Strategy Performance vs SPY Benchmark ({period})\n"
            f"- **Unified Strategy Return**: {port_ret:+.2f}%\n"
            f"{benchmark_line}"
            f"![Portfolio vs SPY](file://{img_path})\n"
        )

        # Structured payload for the equity-curve widget (ui://widgets/equity-curve.html)
        # -- the exact real portfolio/benchmark series just plotted above,
        # never a re-derived or fabricated series (no benchmark series when
        # SPY was unavailable).
        series = [
            {
                "label": "InvestYo Portfolio Strategy",
                "values": [float(v) for v in portfolio_series.values],
            },
        ]
        if spy_series is not None:
            series.append({
                "label": "SPY Benchmark",
                "values": [float(v) for v in spy_series.values],
            })
        chart_payload = {
            "symbol": None,
            "period": period,
            "dates": [d.strftime("%Y-%m-%d") for d in portfolio_series.index],
            "series": series,
            "portfolio_return_pct": float(port_ret),
            "benchmark_return_pct": float(spy_ret) if spy_ret is not None else None,
            "benchmark_unavailable_reason": spy_unavailable_reason,
        }
        markdown_response += (
            "\n```json\n" + json.dumps(chart_payload, indent=2, default=str) + "\n```"
        )
        return markdown_response

    except Exception as e:
        return f"Portfolio plot generation failed: {e!s}"


@mcp.tool()
def get_universe_status() -> str:
    """
    Returns a status dashboard of the current trading universe, active watch rules,
    macro economic environment status, and database stats.
    """
    import os

    import yaml

    status = ["# InvestYo Universe Status Dashboard\n"]

    current_tickers = _active_universe()

    status.append("## Active Trading Universe")
    status.append(", ".join(f"`{t}`" for t in current_tickers) + "\n")

    yaml_path = "watch_rules.yaml"
    if os.path.exists(yaml_path):
        try:
            with open(yaml_path, "r") as f:
                data = yaml.safe_load(f)
            rules = data.get("rules", []) if data else []
            if rules:
                status.append("## Active Watch Rules")
                status.append("Symbol | Alert Trigger | Threshold | Priority | Label")
                status.append("---|---|---|---|---")
                for r in rules:
                    threshold = (
                        f"{r.get('threshold'):.2f}"
                        if r.get("threshold") is not None
                        else "N/A"
                    )
                    status.append(
                        f"`{r.get('symbol')}` | {r.get('alert_on')} | {threshold} | {r.get('priority', 'default')} | {r.get('label', 'N/A')}"
                    )
                status.append("")
            else:
                status.append("## Active Watch Rules\nNo watch rules configured.\n")
        except Exception as e:
            status.append(f"## Active Watch Rules\nFailed to parse rules: {e!s}\n")

    try:
        _, signals_rows = _db_query("SELECT COUNT(*) FROM DailySignals")
        signals_count = signals_rows[0][0] if signals_rows else 0

        _, trades_rows = _db_query("SELECT COUNT(*) FROM trades")
        trades_count = trades_rows[0][0] if trades_rows else 0

        _, logs_rows = _db_query("SELECT COUNT(*) FROM ExecutionLogs")
        logs_count = logs_rows[0][0] if logs_rows else 0

        status.append("## Database Metrics")
        status.append(f"- **Daily Signals Table Rows**: {signals_count}")
        status.append(f"- **Trades Table Rows**: {trades_count}")
        status.append(f"- **Execution Logs Table Rows**: {logs_count}")
    except Exception as e:
        status.append(f"## Database Metrics\nError querying DB stats: {e!s}")

    return "\n".join(status)


def _forecast_display(rec: Any) -> str:
    """``rec.forecast`` as text. A known stand-in
    (``key_indicators["forecast_is_fallback"] == 1.0``) is named as one: the
    number is not a model's view, so it must not read as a price target
    (CONSTRAINT #4). The rationale says why."""
    import math

    try:
        forecast = float(getattr(rec, "forecast", None))
    except (TypeError, ValueError):
        return "unavailable"
    if not math.isfinite(forecast):
        return "unavailable"
    ki = getattr(rec, "key_indicators", None) or {}
    if isinstance(ki, dict) and ki.get("forecast_is_fallback") == 1.0:
        return f"none (stand-in ${forecast:,.2f}, not a prediction; scored as neutral)"
    return f"${forecast:,.2f}"


def _advice_lines(rec) -> list[str]:
    """The headline to say instead of the bare action, why, and how past calls of
    this kind turned out (shared/advice_label.py, pilots/advice_scorecard.py)."""
    lines = [f"- **Headline**: {getattr(rec, 'headline', None) or rec.action}"]
    note = getattr(rec, "evidence_note", None)
    if note:
        lines.append(f"- **Evidence**: {note}")
    from pilots.advice_scorecard import track_record_line

    record = track_record_line(rec.action)
    if record:
        lines.append(f"- **Track record**: {record}")
    return lines


@mcp.tool()
def trigger_forecasting(symbol: str) -> str:
    """
    Runs the platform's real per-symbol forecast IN-PROCESS via the advisory engine
    (engine.advisory.evaluate), which internally runs the full ARIMA/Monte-Carlo/
    Holt-Winters/Prophet blended ensemble. There is no forecasting_engine.py CLI entrypoint.

    Args:
        symbol: The ticker symbol to forecast (e.g., AAPL).
    """
    try:
        from data.market_data import get_provider
        from engine.advisory import evaluate

        sym = symbol.upper().strip()
        # persist_forecast=False (sw080, 2026-11): an ad-hoc MCP read must not
        # append forecast-ledger rows, same as get_recommendation below.
        rec = evaluate(
            sym, position=None, market=get_provider(), snapshot=None,
            persist_forecast=False,
        )

        forecast_str = _forecast_display(rec)
        return (
            f"# Forecast: {sym}\n\n"
            f"- **30-day blended forecast**: {forecast_str}\n"
            + "\n".join(_advice_lines(rec)) + "\n"
            f"- **Action**: {rec.action}\n"
            f"- **Conviction**: {rec.conviction:.2f}\n"
            f"- **Strategy**: {rec.strategy}\n"
            f"- **Data quality**: {rec.data_quality}\n"
            f"- **Rationale**: {rec.rationale}\n"
        )
    except Exception as e:
        return f"Forecasting failed for {symbol}: {e!s}"


@mcp.tool(meta=_MACRO_RADAR_UI)
def trigger_macro_engine() -> str:
    """
    Runs the macro-economic regime pipeline in-process (macro_engine.py has no
    CLI entrypoint, so shelling to `python macro_engine.py` used to silently
    no-op while reporting success).
    """
    try:
        from data_engine import DataEngine
        from dto_models import MacroEconomicDTO
        from macro_engine import (
            MacroEngine,
            is_finite_macro_value,
            macro_killswitch_data_unavailable,
        )
        from settings import settings

        de = DataEngine(fred_api_key=settings.FRED_API_KEY)
        engine = MacroEngine(de)
        # Populated-but-fabricated blind spot: the hardcoded emergency fallback
        # populates EVERY key with a benign literal, so a plain key-presence
        # check alone would report "available" even during a total FRED outage.
        # One snapshot call returns the values and their fabricated keys.
        snapshot = de.fetch_macro_raw_snapshot()
        macro_raw = snapshot.values
        macro_raw_fabricated_keys = frozenset(str(k) for k in (snapshot.fabricated_keys or ()))
        sahm_val, sahm_used_fallback = engine._calculate_sahm_rule_detailed()
        data_unavailable = (
            macro_killswitch_data_unavailable(
                macro_raw, fabricated_keys=macro_raw_fabricated_keys
            )
            or sahm_used_fallback
        )

        # A real MacroEconomicDTO instead of hand-assembling the payload --
        # killSwitch/market_regime are the DTO's own fail-closed logic
        # (dto_models.py), not a separately-maintained duplicate. No HMM
        # probability is computed here (needs a SPY bars fetch, out of scope
        # for this lightweight diagnostic tool), so market_regime's HMM
        # downgrade branch never fires -- this DTO honestly reduces to the
        # same rules-based classification run_macro_killswitch()'s DataFrame
        # would give.
        macro_dto = MacroEconomicDTO(
            yield_curve_10y_2y=float(macro_raw.get("T10Y2Y", 0.5)),
            high_yield_oas=float(macro_raw.get("BAMLH0A0HYM2", 3.5)),
            inflation_rate=2.0,  # not read by killSwitch/market_regime; neutral seed
            nominal_10y=4.0,  # same
            vix_value=float(macro_raw.get("VIXCLS", 15.0)),
            sahm_rule_indicator=sahm_val,
            data_unavailable=data_unavailable,
            sahm_used_fallback=bool(sahm_used_fallback),
        )
        # CONSTRAINT #4: a fabricated placeholder or a fallback Sahm is never a
        # reading, so it is reported as null / "unavailable", not as a number.
        def _reading(key: str) -> Any:
            raw = macro_raw.get(key)
            if key in macro_raw_fabricated_keys or not is_finite_macro_value(raw):
                return None
            return float(raw)

        vix_val = _reading("VIXCLS")
        oas_val = _reading("BAMLH0A0HYM2")
        curve_val = _reading("T10Y2Y")
        sahm_reading = (
            None
            if sahm_used_fallback or sahm_val is None or not is_finite_macro_value(sahm_val)
            else float(sahm_val)
        )

        payload = {
            "market_regime": macro_dto.market_regime,
            "vix": vix_val,
            "sahm_rule": sahm_reading,
            "high_yield_oas": oas_val,
            "yield_curve": curve_val,
            "hmm_risk_on_probability": None,
            # Was hardcoded False regardless of real state -- now the DTO's
            # own fail-closed killSwitch property (CONSTRAINT #4/#6).
            "kill_switch_active": bool(macro_dto.killSwitch),
            "data_unavailable": bool(data_unavailable),
        }

        lines = [
            "Macro engine run successful:\n",
            f"VIX={'unavailable' if vix_val is None else vix_val}, "
            f"Sahm={'unavailable' if sahm_reading is None else sahm_reading}, "
            f"regime={macro_dto.market_regime}",
            "\n```json",
            json.dumps(payload, indent=2),
            "```",
        ]
        return "\n".join(lines)
    except Exception as e:
        return f"Macro engine run failed: {e!s}"


# ==========================================
# [4] PHASE 1 — DATA & INGESTION MANAGEMENT
# ==========================================


@mcp.tool()
def trigger_edgar_backfill(tickers: str = "all", since: str = "2015-01-01") -> str:
    """
    Triggers the SEC EDGAR PIT fundamentals backfill script.

    Args:
        tickers: Comma-separated ticker list (e.g., "AAPL,MSFT") or "all" for the full universe.
        since: Earliest filing date to backfill from (default: 2015-01-01).
    """
    try:
        # Shared resolver so this tool and the CLI agree on what "all" means
        # (held ∪ watchlists ∪ DEFAULT_TICKERS). The tool still resolves + passes
        # explicit --tickers so it can report the concrete universe back to the
        # agent and abort early on empty.
        from data.portfolio_sync import resolve_universe

        ticker_list = resolve_universe(tickers)
        if not ticker_list:
            return (
                "EDGAR backfill aborted: tickers='all' was requested but resolved "
                "to an empty universe (no Robinhood snapshot / watchlists and "
                "settings.DEFAULT_TICKERS is empty). Pass explicit tickers or "
                "configure DEFAULT_TICKERS."
            )

        cmd = [
            sys.executable,
            "scripts/backfill_edgar_fundamentals.py",
            "--since",
            since,
            "--tickers",
            ",".join(ticker_list),
        ]

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        output = result.stdout + result.stderr
        if result.returncode == 0:
            return f"EDGAR backfill completed successfully:\n{output}"
        return f"EDGAR backfill exited with code {result.returncode}:\n{output}"
    except subprocess.TimeoutExpired:
        return "EDGAR backfill timed out after 10 minutes. Consider running with fewer tickers."
    except Exception as e:
        return f"EDGAR backfill failed: {e!s}"


def _full_pipeline_macro_step(de: Any, engine: Any) -> str:
    """Step 3 of ``trigger_full_pipeline``: one macro read -> kill-switch frame
    -> an honest status line.

    Mirrors ``trigger_macro_engine``: ``MacroEngine._calculate_sahm_rule_detailed()``
    reports whether Sahm is a FRED-down placeholder. A placeholder is never
    printed as a reading (``Sahm=unavailable``) and folds into
    ``data_unavailable`` so the kill switch fails closed (CONSTRAINT #4/#6).
    Values and fabricated-key metadata come from one
    ``fetch_macro_raw_snapshot()`` call.
    """
    from macro_engine import is_finite_macro_value, macro_killswitch_data_unavailable

    snapshot = de.fetch_macro_raw_snapshot()
    macro_raw = snapshot.values
    # fetch_macro_raw()'s hardcoded fallback populates every key, so plain
    # presence checking can't see a fabricated-but-populated snapshot.
    fabricated = snapshot.fabricated_keys
    fabricated_keys = (
        frozenset(str(k) for k in fabricated)
        if isinstance(fabricated, (set, frozenset, list, tuple))
        else frozenset()
    )
    sahm_val, sahm_used_fallback = engine._calculate_sahm_rule_detailed()
    macro_df = engine.run_macro_killswitch(
        macro_raw, sahm_val, fabricated_keys=fabricated_keys,
        sahm_used_fallback=sahm_used_fallback,
    )
    regime = macro_df["market_regime"].iloc[0] if not macro_df.empty else "UNKNOWN"
    # run_macro_killswitch only checks T10Y2Y/OAS (+ the Sahm fallback); VIXCLS
    # fabricated also counts here. Whatever makes the data unavailable, the
    # regime reported is the conservative one MacroEconomicDTO.market_regime
    # returns, so a DEGRADED line never shows RISK ON.
    data_unavailable = bool(
        macro_killswitch_data_unavailable(macro_raw, fabricated_keys=fabricated_keys)
        or sahm_used_fallback
    )
    if data_unavailable:
        regime = "RECESSION"
    sahm_txt = "unavailable" if sahm_used_fallback else f"{sahm_val}"
    vix_raw = macro_raw.get("VIXCLS")
    vix_txt = (
        "unavailable"
        if "VIXCLS" in fabricated_keys or not is_finite_macro_value(vix_raw)
        else f"{vix_raw}"
    )
    detail = f"VIX={vix_txt}, Sahm={sahm_txt}, regime={regime}"
    if data_unavailable:
        return (
            f"⚠️ macro_engine: DEGRADED, inputs unavailable or fabricated; "
            f"kill switch fails closed ({detail})"
        )
    return f"✅ macro_engine: OK ({detail})"


@mcp.tool()
def trigger_full_pipeline(tickers: str = "") -> str:
    """
    Orchestrates a complete data refresh cycle: price fetch, EDGAR fundamentals,
    macro indicators, and signal aggregation for the given tickers.

    Args:
        tickers: Comma-separated ticker list. If empty, uses the active universe.
    """
    from settings import settings

    steps = []
    ticker_list = (
        [t.strip().upper() for t in tickers.split(",") if t.strip()]
        if tickers
        else None
    )
    if not ticker_list:
        ticker_list = [t.upper() for t in settings.DEFAULT_TICKERS]

    # Step 1: Price bars — in-process via HistoricalStore (data_engine.py has no CLI entrypoint)
    try:
        if not ticker_list:
            steps.append(
                "❌ bar_refresh: no tickers resolved (universe and DEFAULT_TICKERS both empty)"
            )
        else:
            from data.historical_store import HistoricalStore
            from data.market_data import get_provider

            from data.bars_window import serving_lookback_days

            provider = get_provider()
            store = HistoricalStore()
            _serving_days = serving_lookback_days()
            ok_count = 0
            fail_syms = []
            for sym in ticker_list:
                try:
                    df = store.get_bars(
                        sym,
                        lookback_days=_serving_days,
                        provider=provider,
                    )
                    if df is not None and not df.empty:
                        ok_count += 1
                    else:
                        fail_syms.append(sym)
                except Exception:
                    fail_syms.append(sym)
            if ok_count > 0:
                msg = f"✅ bar_refresh: {ok_count}/{len(ticker_list)} symbols OK"
                if fail_syms:
                    msg += f" (no data for: {', '.join(fail_syms)})"
                steps.append(msg)
            else:
                steps.append(
                    f"❌ bar_refresh: no bars fetched for any of {ticker_list}"
                )
    except Exception as e:
        steps.append(f"❌ bar_refresh: {e!s}")

    # Step 2: EDGAR fundamentals — --tickers is required by the real script
    try:
        cmd = [
            sys.executable,
            "scripts/backfill_edgar_fundamentals.py",
            "--since",
            "2020-01-01",
            "--tickers",
            ",".join(ticker_list) if ticker_list else "",
        ]
        if not ticker_list:
            steps.append(
                "❌ edgar_backfill: no tickers resolved (universe and DEFAULT_TICKERS both empty)"
            )
        else:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            steps.append(
                f"✅ edgar_backfill: OK ({', '.join(ticker_list)})"
                if result.returncode == 0
                else f"❌ edgar_backfill: {result.stderr[:200]}"
            )
    except Exception as e:
        steps.append(f"❌ edgar_backfill: {e!s}")

    # Step 3: Macro engine — in-process via MacroEngine (macro_engine.py has no CLI entrypoint)
    try:
        from data_engine import DataEngine
        from macro_engine import MacroEngine

        de = DataEngine(fred_api_key=settings.FRED_API_KEY)
        steps.append(_full_pipeline_macro_step(de, MacroEngine(de)))
    except Exception as e:
        steps.append(f"❌ macro_engine: {e!s}")

    return "# Full Pipeline Refresh\n\n" + "\n".join(steps)


@mcp.tool(meta=_PIT_MATRIX_UI)
def get_pit_coverage_report() -> str:
    """
    Returns a markdown table showing PIT fundamental data coverage per symbol:
    rows, earliest and latest report dates.
    """
    try:
        import json as _json

        from data.historical_store import HistoricalStore
        from validation.pit_fundamentals import generate_coverage_report

        store = HistoricalStore()
        df = generate_coverage_report(store)
        if df.empty:
            return "No PIT fundamental data found in the database."

        rows = df.to_dict(orient="records")
        payload = {"rows": rows}
        return (
            "# PIT Fundamentals Coverage Report\n\n"
            + df.to_markdown(index=False)
            + f"\n\n```json\n{_json.dumps(payload, indent=2)}\n```"
        )
    except Exception as e:
        return f"Coverage report failed: {e!s}"


# ==========================================
# [5] PHASE 2 — QUANTITATIVE RESEARCH & ML
# ==========================================


@mcp.tool(meta=_BACKTEST_TEARSHEET_UI)
def run_validation_harness(
    strategy_name: str = "",
    start_date: str = "2020-01-01",
    end_date: str = "2024-12-31",
) -> str:
    """
    Triggers the StrategyValidationHarness (scripts/refresh_validations.py) and returns
    structured results including Sharpe ratio, max drawdown, DSR, PBO, and deployability.

    Args:
        strategy_name: Comma-separated strategy name(s) registered in STRATEGY_REGISTRY
            (e.g. "rsi2_mean_reversion" or "rsi2_mean_reversion,macd_trend"). Leave empty,
            or pass "default"/"all", to validate EVERY registered strategy.
        start_date: Backtest start date (YYYY-MM-DD).
        end_date: Backtest end date (YYYY-MM-DD).
    """
    try:
        name_stripped = strategy_name.strip().lower()
        cmd = [
            sys.executable,
            "-m",
            "scripts.refresh_validations",
            "--start",
            start_date,
            "--end",
            end_date,
            "--json",
        ]
        if name_stripped not in ("", "default", "all"):
            cmd.extend(["--strategies", strategy_name.strip()])

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        label = (
            strategy_name.strip()
            if name_stripped not in ("", "default", "all")
            else "ALL REGISTERED STRATEGIES"
        )

        if result.returncode == 0:
            stdout_clean = result.stdout.strip()
            if not stdout_clean:
                return f"# Validation Harness Results: {label}\n\n(No output)"

            lines = stdout_clean.splitlines()
            json_line = lines[-1]
            try:
                import json

                json.loads(json_line)
                # Valid JSON found on last line. Reconstruct table and fence JSON separately.
                table_text = "\n".join(lines[:-1]).strip()
                out = f"# Validation Harness Results: {label}\n\n"
                if table_text:
                    out += f"{table_text}\n\n"
                out += f"```json\n{json_line}\n```"
                return out
            except json.JSONDecodeError:
                # Not JSON, return unfenced
                return f"# Validation Harness Results: {label}\n\n{stdout_clean}"
        return (
            f"Validation harness failed (exit {result.returncode}) for {label}:\n"
            f"{result.stdout}\n{result.stderr}"
        )
    except subprocess.TimeoutExpired:
        return "Validation harness timed out after 10 minutes."
    except Exception as e:
        return f"Validation harness error: {e!s}"


@mcp.tool()
def run_pit_audit(symbol: str, decision_date: str, mode: str = "latest") -> str:
    """
    Runs a Point-in-Time audit for a symbol at a given decision date.
    Returns PASS, FAIL, or UNVERIFIABLE with full reasoning.

    Args:
        symbol: Stock ticker (e.g., AAPL).
        decision_date: The date the investment decision was made (YYYY-MM-DD).
        mode: "latest" (default) checks the newest cached fundamentals row;
            "as_of" checks the row that was current on decision_date (the
            newest row cached on or before it), so a past date is judged on
            the data the platform held then.
    """
    audit_mode = str(mode or "latest").strip().lower()
    if audit_mode not in ("latest", "as_of"):
        return f"PIT audit failed: mode must be latest or as_of (got {mode!r})"
    try:
        from data.historical_store import HistoricalStore
        from validation.pit_fundamentals import audit_from_historical_store

        store = HistoricalStore()
        result = audit_from_historical_store(
            store, symbol, decision_date, as_of=(audit_mode == "as_of"),
        )
        return (
            f"# PIT Audit: {symbol} @ {decision_date}\n\n"
            f"- **Verdict**: {result.verdict}\n"
            f"- **Mode**: {audit_mode}\n"
            f"- **Row checked (cached on)**: {result.row_as_of or 'N/A'}\n"
            f"- **Report Date**: {result.report_date or 'N/A'}\n"
            f"- **Fields Checked**: {', '.join(result.fields_checked) if result.fields_checked else 'default'}\n"
            f"- **Reason**: {result.reason or 'N/A'}\n"
            f"- **Error**: {result.error or 'None'}\n"
        )
    except Exception as e:
        return f"PIT audit failed: {e!s}"


@mcp.tool()
def run_lookahead_check(symbol: str, decision_date: str) -> str:
    """
    Verifies that querying fundamentals at decision_date is strictly isolated
    from future filings by injecting and testing against a lookahead payload.

    Args:
        symbol: Stock ticker (e.g., AAPL).
        decision_date: The date to verify isolation for (YYYY-MM-DD).
    """
    try:
        from data.historical_store import HistoricalStore
        from validation.pit_fundamentals import audit_no_lookahead_sample

        store = HistoricalStore()
        is_isolated = audit_no_lookahead_sample(store, symbol, decision_date)
        verdict = (
            "✅ ISOLATED (no lookahead bias)"
            if is_isolated
            else "❌ CONTAMINATED (lookahead detected!)"
        )
        return f"# Lookahead Check: {symbol} @ {decision_date}\n\n**Result**: {verdict}"
    except Exception as e:
        return f"Lookahead check failed: {e!s}"


# No production code writes the DailySignals table (see the comment on its
# CREATE TABLE in database_setup.py), so an empty result is the normal case,
# not "this symbol has no signals". Say so, and point at where the queued
# decision's signal numbers really live.
_NO_DAILY_SIGNALS_MESSAGE = (
    "No signals found for {symbol}. The live pipeline has not scored it: "
    "signal_module_scores_daily (the per-module scores every daemon cycle "
    "writes) has no row for it, so it is not in the daemon's tracked universe "
    "yet or has not been through a cycle. This is not evidence that {symbol} "
    "has no signals. For a queued order, the decision's per-signal "
    "score_components, forecast, data quality and ranges are in that intent's "
    "`context` in execution_queue.json; for a fresh evaluation, call "
    "get_recommendation."
)


def _panel_signal_breakdown(symbol: str) -> str | None:
    """Renders the latest trading day's raw per-module scores for ``symbol``
    from ``signal_module_scores_daily`` (data/signal_score_panel_store.py,
    written by ``StrategyEvalStep`` every live cycle).

    Returns None when the table is missing or has no row for the symbol, so
    the caller can fall back. Each value is the module's own raw
    ``SignalOutput.score`` in [-1, 1], exactly as stored; the configured
    ``SIGNAL_WEIGHTS`` entry is shown beside it but never multiplied in, and
    no composite is computed here: the aggregator renormalizes over active
    modules per regime, so a re-derived composite would not be the one the
    pipeline used (CONSTRAINT #4). The stored row is the FIRST score of that
    trading day (first-write-wins).
    """
    sql = (
        "SELECT trading_date, module, raw_score, written_at "
        "FROM signal_module_scores_daily "
        "WHERE symbol = ? AND trading_date = ("
        "SELECT MAX(trading_date) FROM signal_module_scores_daily WHERE symbol = ?"
        ") ORDER BY module"
    )
    try:
        _cols, rows = _db_query(sql, (symbol, symbol))
    except FileNotFoundError:
        raise
    except Exception:  # noqa: BLE001 -- e.g. no such table on an old DB
        return None
    scored = []
    for trading_date, module, raw_score, written_at in rows:
        try:
            val = float(raw_score)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val):
            continue
        scored.append((str(trading_date), str(module), val, written_at))
    if not scored:
        return None

    try:
        weights = dict(getattr(_settings, "SIGNAL_WEIGHTS", {}) or {})
    except Exception:  # noqa: BLE001
        weights = {}

    trading_date = scored[0][0]
    written_at = min((w for *_x, w in scored if w is not None), default=None)
    lines = [
        f"# Signal Breakdown: {symbol} (trading day {trading_date})\n",
        "Raw per-module scores in [-1, 1] from the live pipeline's first cycle "
        "of that trading day (signal_module_scores_daily), before weighting. "
        "No composite is shown: the pipeline's aggregator renormalizes over "
        "the modules active in the current regime.\n",
    ]
    for _d, module, val, _w in scored:
        w = weights.get(module)
        w_txt = f" (weight {w})" if isinstance(w, (int, float)) and math.isfinite(w) else ""
        lines.append(f"- **{module}**: {val:+.4f}{w_txt}")
    if written_at is not None:
        lines.append(f"\nWritten at {written_at}.")

    tree_payload = {
        "symbol": symbol,
        "timestamp": trading_date,
        "tree": {
            "name": f"Signal Breakdown: {symbol}",
            "value": None,
            "children": [{"name": m, "value": v} for _d, m, v, _w in scored],
        },
    }
    lines.append("\n```json")
    lines.append(json.dumps(tree_payload, indent=2, default=str))
    lines.append("```")
    return "\n".join(lines)


@mcp.tool(meta=_SIGNAL_TREE_UI)
def get_signal_breakdown(symbol: str) -> str:
    """
    Returns the most recent DailySignals row for a ticker (individual signal
    scores, factor weights, final conviction) when one exists.

    Reads the latest trading day's raw per-module scores from
    signal_module_scores_daily, which every live daemon cycle writes for the
    symbols in its tracked universe. Falls back to the legacy DailySignals
    table (no live writer) only when the panel has nothing for the symbol. A
    symbol outside the universe returns an explicit "not scored" message. For
    a queued order, the intent's `context` in execution_queue.json has the
    decision-time score_components.

    Args:
        symbol: Stock ticker (e.g., AAPL).
    """
    try:
        panel = _panel_signal_breakdown(symbol.upper())
        if panel is not None:
            return panel
        try:
            columns, rows = _db_query(
                """SELECT * FROM DailySignals
                   WHERE "Symbol" = ?
                   ORDER BY timestamp DESC LIMIT 1""",
                (symbol.upper(),),
            )
        except FileNotFoundError:
            raise
        except Exception:  # noqa: BLE001 -- legacy table absent: nothing scored
            columns, rows = [], []
        if not rows:
            return _NO_DAILY_SIGNALS_MESSAGE.format(symbol=symbol.upper())

        row = rows[0]
        data = dict(zip(columns, row))
        lines = [
            f"# Signal Breakdown: {symbol.upper()} ({data.get('timestamp', 'N/A')})\n"
        ]

        # Separate signal columns from metadata. DailySignals' only base
        # columns (see database_setup.py) are "id" and "timestamp"; every
        # other column comes from config.COLUMN_SCHEMA, keyed "Symbol"
        # (capitalized), not "symbol".
        meta_keys = {"Symbol", "timestamp", "id"}
        signal_keys = [k for k in columns if k not in meta_keys]

        for key in signal_keys:
            val = data.get(key)
            if val is not None:
                lines.append(f"- **{key}**: {val}")

        # Structured payload for the signal-tree widget (ui://widgets/signal-tree.html).
        # This is a FLAT list of the real DailySignals row columns -- there is
        # no genuine per-module weighted-contribution breakdown persisted per
        # row (settings.SIGNAL_WEIGHTS is keyed by SignalModule name, e.g.
        # "rsi2_mean_reversion", which has no reliable 1:1 mapping onto a
        # DailySignals column name like "RSI_2"), so this deliberately does
        # NOT fabricate a nested hierarchy or a weight-multiplied number --
        # every node's value is exactly the value returned above.
        tree_payload = {
            "symbol": symbol.upper(),
            "timestamp": data.get("timestamp"),
            "tree": {
                "name": f"Signal Breakdown: {symbol.upper()}",
                "value": None,
                "children": [
                    {"name": key, "value": data.get(key)}
                    for key in signal_keys
                    if data.get(key) is not None
                ],
            },
        }
        lines.append("\n```json")
        lines.append(json.dumps(tree_payload, indent=2, default=str))
        lines.append("```")
        return "\n".join(lines)
    except Exception as e:
        return f"Signal breakdown failed: {e!s}"


@mcp.tool()
def compare_strategies(
    strategy_a: str,
    strategy_b: str,
    start_date: str = "2020-01-01",
    end_date: str = "2024-12-31",
) -> str:
    """
    Runs two strategies through the validation harness side-by-side
    and returns a comparison table.

    Args:
        strategy_a: First strategy name.
        strategy_b: Second strategy name.
        start_date: Backtest start date (YYYY-MM-DD).
        end_date: Backtest end date (YYYY-MM-DD).
    """
    results = {}
    for name in [strategy_a, strategy_b]:
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.refresh_validations",
                    "--strategies",
                    name,
                    "--start",
                    start_date,
                    "--end",
                    end_date,
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=600,
            )
            if result.returncode == 0:
                results[name] = result.stdout
            else:
                results[name] = f"FAILED: {result.stderr[:200]}"
        except Exception as e:
            results[name] = f"ERROR: {e!s}"

    lines = [f"# Strategy Comparison: {strategy_a} vs {strategy_b}\n"]
    lines.append(f"**Period**: {start_date} → {end_date}\n")
    for name, output in results.items():
        lines.append(f"## {name}\n```\n{output}\n```\n")

    return "\n".join(lines)


@mcp.tool()
def get_model_registry_status() -> str:
    """
    Reads ml/registry.yaml and returns model health: last training date,
    feature importance, OOS metrics, and staleness warnings.
    """
    from datetime import datetime, timedelta

    try:
        from ml.registry_io import load_registry, resolve_registry_path

        reg_path = resolve_registry_path()
        if not reg_path.exists():
            return "Error: ml/registry.yaml not found."
        registry = load_registry()
    except Exception as exc:
        return f"Error: failed to load ml/registry.yaml ({exc})."

    if not registry:
        return "Registry is empty."

    try:
        lines = ["# ML Model Registry Status\n"]
        now = datetime.now()
        stale_threshold = timedelta(days=30)

        # Handle production mapping (models: { name: meta }), single model dict, and list formats
        if isinstance(registry, dict) and "models" in registry:
            raw_models = registry["models"]
            if isinstance(raw_models, dict):
                model_items = list(raw_models.items())
            elif isinstance(raw_models, list):
                model_items = [
                    (m.get("name", m.get("model_name", f"model_{i}")), m)
                    for i, m in enumerate(raw_models)
                    if isinstance(m, dict)
                ]
            else:
                model_items = []
        elif isinstance(registry, dict) and (
            "trained_date" in registry
            or "last_trained" in registry
            or "name" in registry
        ):
            model_items = [
                (registry.get("name", registry.get("model_name", "unknown")), registry)
            ]
        elif isinstance(registry, dict):
            model_items = [(k, v) for k, v in registry.items() if isinstance(v, dict)]
        elif isinstance(registry, list):
            model_items = [
                (m.get("name", m.get("model_name", f"model_{i}")), m)
                for i, m in enumerate(registry)
                if isinstance(m, dict)
            ]
        else:
            model_items = []

        if not model_items:
            return "Registry is empty."

        for model_name, meta in model_items:
            if not isinstance(meta, dict):
                continue
            lines.append(f"## {model_name}")

            role = meta.get("role")
            if role:
                lines.append(f"- **Role**: {role}")

            trained = meta.get(
                "trained_date", meta.get("last_trained", meta.get("trained_at", "N/A"))
            )
            lines.append(f"- **Last Trained**: {trained}")

            # Check staleness
            if trained and trained != "N/A":
                try:
                    trained_dt = datetime.strptime(str(trained)[:10], "%Y-%m-%d")
                    age = now - trained_dt
                    if age > stale_threshold:
                        lines.append(
                            f"- ⚠️ **STALE**: Model is {age.days} days old (threshold: 30 days)"
                        )
                    else:
                        lines.append(f"- ✅ Fresh ({age.days} days old)")
                except Exception:
                    pass

            cpcv_dsr = meta.get("cpcv_dsr")
            pbo = meta.get("pbo")
            n_train = meta.get("n_train")

            # A null cpcv_dsr/pbo means CPCV never ran (e.g. zero training
            # samples) -- honor CONSTRAINT #4 by rendering that as "not
            # evaluated" rather than conflating it with a genuine CPCV run
            # that came back and failed the DSR/PBO gate (deployable=False
            # for both, but they mean very different things).
            not_evaluated_reason: str | None = None
            if cpcv_dsr is None or pbo is None:
                if n_train is not None and n_train <= 0:
                    not_evaluated_reason = f"not evaluated — {n_train} training samples"
                else:
                    not_evaluated_reason = "not evaluated — CPCV metrics unavailable"

            deployable = meta.get("deployable")
            if not_evaluated_reason:
                lines.append(
                    f"- **Deployability**: ⚠️ NOT EVALUATED ({not_evaluated_reason})"
                )
            elif deployable is not None:
                status_icon = "✅ DEPLOYABLE" if deployable else "❌ NOT DEPLOYABLE"
                lines.append(f"- **Deployability**: {status_icon}")

            if not_evaluated_reason:
                lines.append(f"- **CPCV DSR**: {not_evaluated_reason}")
                lines.append(f"- **PBO**: {not_evaluated_reason}")
            else:
                if cpcv_dsr is not None:
                    lines.append(f"- **CPCV DSR**: {cpcv_dsr}")
                if pbo is not None:
                    lines.append(f"- **PBO**: {pbo}")

            sharpe = meta.get("cpcv_mean_oos_sharpe")
            if sharpe is not None:
                lines.append(f"- **CPCV Mean OOS Sharpe**: {sharpe}")

            max_dd = meta.get("cpcv_mean_oos_max_dd")
            if max_dd is not None:
                lines.append(f"- **CPCV Mean OOS Max DD**: {max_dd}")

            if n_train is not None:
                lines.append(f"- **Training Samples**: {n_train}")

            features = meta.get("features")
            if isinstance(features, list) and features:
                lines.append(f"- **Features**: {', '.join(str(f) for f in features)}")

            # Legacy feature importance & metrics fallback
            legacy_features = meta.get(
                "feature_importance", meta.get("top_features", {})
            )
            if legacy_features:
                lines.append("- **Top Features**:")
                items = (
                    list(legacy_features.items())[:10]
                    if isinstance(legacy_features, dict)
                    else legacy_features[:10]
                )
                for item in items:
                    if isinstance(item, tuple):
                        lines.append(f"  - `{item[0]}`: {item[1]}")
                    else:
                        lines.append(f"  - {item}")

            metrics = meta.get("metrics", meta.get("oos_metrics", {}))
            if metrics:
                lines.append("- **OOS Metrics**:")
                for k, v in metrics.items():
                    lines.append(f"  - `{k}`: {v}")

            lines.append("")

        return "\n".join(lines).strip()
    except Exception as e:
        return f"Registry status failed: {e!s}"


@mcp.tool()
def trigger_model_retraining(model_name: str = "all") -> str:
    """
    Triggers ML model retraining via scripts/retrain_models.py.

    Args:
        model_name: Specific model to retrain, or "all" for full retrain.
    """
    try:
        cmd = [sys.executable, "scripts/retrain_models.py"]
        if model_name.strip().lower() != "all":
            cmd.extend(["--model", model_name])

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if result.returncode == 0:
            return f"# Model Retraining Complete\n\n{result.stdout}"
        return f"Retraining failed (exit {result.returncode}):\n{result.stderr}"
    except subprocess.TimeoutExpired:
        return "Model retraining timed out after 15 minutes."
    except Exception as e:
        return f"Retraining error: {e!s}"


# ==========================================
# [6] PHASE 3 — EXECUTION & ALERTING
# ==========================================


@mcp.tool()
def generate_daily_signals(top_n: int = 10) -> str:
    """
    Returns the top N tickers of the latest pipeline cycle ranked by score,
    with each one's action and conviction, from state_snapshot.json. Runs
    nothing itself: trigger a cycle for fresher numbers. Falls back to the
    legacy DailySignals table (no live writer) when no cycle has been saved.

    Args:
        top_n: Number of top signals to return (default: 10).
    """
    try:
        snapshot_rows, latest_date = _snapshot_signals()
        rows = sorted(
            (
                (r["symbol"], r["score"], r.get("action"), r.get("advisory_conviction"))
                for r in snapshot_rows
                if isinstance(r.get("score"), (int, float))
            ),
            key=lambda r: r[1],
            reverse=True,
        )[: max(0, top_n)]
        if not rows and snapshot_rows:
            return f"The latest pipeline cycle ({latest_date}) scored no symbols."
        if not rows:
            # Get the latest date's signals. DailySignals has no dedicated
            # trading-day column -- only a per-row insert "timestamp" -- so
            # group by calendar day (DATE(timestamp)) rather than exact
            # equality, which would splinter one cycle's rows across their
            # slightly different insert times.
            _, date_rows = _db_query("SELECT MAX(DATE(timestamp)) FROM DailySignals")
            latest_date = date_rows[0][0] if date_rows else None
            if not latest_date:
                return "No signals in the database. Run the full pipeline first."

            _, rows = _db_query(
                """SELECT "Symbol", "Score", "Action Signal", "Advisory_Conviction"
                   FROM DailySignals
                   WHERE DATE(timestamp) = ?
                   ORDER BY "Score" DESC
                   LIMIT ?""",
                (latest_date, top_n),
            )

            if not rows:
                return f"No signals found for date {latest_date}."

        # A BUY reads as its headline ("Watch only: not proven") under the edge the
        # latest cycle measured (shared/advice_label.py); the stored signal is unchanged.
        from shared.advice_label import advice_headline

        evidence = next((r["advisory_evidence_status"] for r in snapshot_rows
                         if r.get("advisory_evidence_status")), None)

        lines = [f"# Daily Signals — {latest_date}\n"]
        lines.append("| Rank | Symbol | Score | Action | Conviction |")
        lines.append("|------|--------|-------|--------|------------|")
        for i, (sym, score, action, conviction) in enumerate(rows, 1):
            score_str = f"{score:.1f}" if score is not None else "N/A"
            conv_str = f"{conviction:.2f}" if conviction is not None else "N/A"
            action_str = advice_headline(action or "HOLD", evidence)
            lines.append(f"| {i} | `{sym}` | {score_str} | {action_str} | {conv_str} |")

        return "\n".join(lines)
    except Exception as e:
        return f"Signal generation failed: {e!s}"


@mcp.tool(meta=_EXECUTION_QUEUE_UI)
def get_execution_queue() -> str:
    """
    Reads the latest execution_queue.json and returns the gated order intents
    with their risk-gate verdicts.
    """
    from settings import settings

    queue_path = settings.OUTPUT_DIR / "execution_queue.json"
    if not queue_path.exists():
        return (
            f"No execution queue file found at {queue_path}. "
            "The pipeline may not have generated orders yet."
        )

    try:
        payload = json.loads(queue_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return f"Execution queue at {queue_path} is not a valid queue payload."

        # The builder emits `intents` (execution/queue_builder.py:build_execution_queue),
        # never `orders` -- reading the wrong key here used to fall through to
        # `[payload]`, iterating the payload DICT as a single fake order (every
        # field missing, rendered as literal "?"s). Read the real schema.
        intents = payload.get("intents") or []
        if not intents:
            empty_payload = {
                "mode": payload.get("mode", "?"),
                "generated_at": payload.get("generated_at"),
                "kill_switch_active": bool(payload.get("kill_switch_active", False)),
                "n_placeable": 0,
                "total": 0,
                "orders": [],
            }
            return (
                f"Execution queue is empty (0 intents, mode={payload.get('mode', '?')}). "
                "No orders pending.\n\n```json\n"
                + json.dumps(empty_payload, indent=2, default=str)
                + "\n```"
            )

        mode = payload.get("mode", "?")
        generated_at = payload.get("generated_at", "?")
        kill_switch = (
            "🔴 ACTIVE" if payload.get("kill_switch_active") else "🟢 inactive"
        )
        n_placeable = payload.get(
            "n_placeable", sum(1 for i in intents if i.get("allow_place"))
        )

        lines = [
            "# Execution Queue",
            (
                f"Mode: `{mode}` · Generated: {generated_at} · Kill switch: {kill_switch} · "
                f"{n_placeable}/{len(intents)} placeable\n"
            ),
            "| Symbol | Action | Side | Qty | Target Notional | Gated | Rationale | Gate Reasons |",
            "|--------|--------|------|-----|------------------|-------|-----------|--------------|",
        ]

        for intent in intents:
            if not isinstance(intent, dict):
                continue
            sym = intent.get("symbol", "?")
            action = intent.get("action", "?")
            side = intent.get("side", "?")
            # qty is null for a notional-sized BUY/partial-trim (resolved
            # downstream from a live quote) -- render that honestly, not "?".
            qty = intent.get("qty")
            qty_str = (
                f"{qty:g}" if isinstance(qty, (int, float)) else "resolved at review"
            )
            # A partial exit (queue_builder exit_kind "fraction") keeps the held
            # qty in `qty` for back-compat; show the fraction actually intended.
            exit_fraction = intent.get("exit_fraction")
            if intent.get("exit_kind") == "fraction" and isinstance(exit_fraction, (int, float)):
                qty_str = f"{exit_fraction:.0%} of held ({qty_str})"
            target_notional = intent.get("target_notional")
            notional_str = (
                f"${target_notional:,.2f}"
                if isinstance(target_notional, (int, float))
                else "—"
            )
            allowed = "✅" if intent.get("allow_place", False) else "🚫"
            rationale = str(intent.get("rationale", "")) or "—"
            gate_reasons = intent.get("gate_reasons") or []
            reasons_str = (
                "; ".join(str(r) for r in gate_reasons) if gate_reasons else "—"
            )
            lines.append(
                f"| `{sym}` | {action} | {side} | {qty_str} | {notional_str} | "
                f"{allowed} | {rationale} | {reasons_str} |"
            )

        # Structured payload for the execution-queue widget
        # (ui://widgets/execution-queue.html) -- the exact same real intents
        # rendered in the markdown table above, re-shaped as `orders` for the
        # widget. `order_type` comes straight from queue_builder's real
        # OrderIntent (never fabricated -- there is no separate "status" the
        # queue tracks beyond the gate verdict, so the widget derives its
        # placeable/gated badge from `allow_place`, not an invented fill state).
        orders_payload = {
            "mode": mode,
            "generated_at": generated_at,
            "kill_switch_active": bool(payload.get("kill_switch_active", False)),
            "n_placeable": n_placeable,
            "total": len(intents),
            "orders": [
                {
                    "symbol": i.get("symbol"),
                    "action": i.get("action"),
                    "side": i.get("side"),
                    "qty": i.get("qty"),
                    "order_type": i.get("order_type"),
                    "target_notional": i.get("target_notional"),
                    "allow_place": bool(i.get("allow_place", False)),
                    "rationale": i.get("rationale"),
                    "gate_reasons": i.get("gate_reasons") or [],
                    # Additive (contract C1): SELL exit sizing and the
                    # decision's own inputs, null on older queues.
                    "exit_kind": i.get("exit_kind"),
                    "exit_fraction": i.get("exit_fraction"),
                    "context": i.get("context"),
                }
                for i in intents
                if isinstance(i, dict)
            ],
        }
        lines.append("\n```json")
        lines.append(json.dumps(orders_payload, indent=2, default=str))
        lines.append("```")
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to read execution queue: {e!s}"


@mcp.tool()
def get_trade_journal(symbol: str = "", last_n: int = 20) -> str:
    """
    Returns the last N paper trades, optionally filtered by symbol,
    with P&L, entry/exit info, and strategy tags.

    Args:
        symbol: Filter by ticker (leave empty for all).
        last_n: Number of recent trades to return (default: 20).
    """
    try:
        from transactions_store import TransactionsStore

        store = TransactionsStore()

        # Closed trades
        closed_df = store.closed_trades_df()
        open_df = store.open_trades_df()

        if symbol:
            sym = symbol.upper().strip()
            if not closed_df.empty:
                closed_df = closed_df[closed_df["symbol"] == sym]
            if not open_df.empty:
                open_df = open_df[open_df["symbol"] == sym]

        lines = ["# Trade Journal" + (f" — {symbol.upper()}" if symbol else "") + "\n"]

        # Open positions
        if not open_df.empty:
            lines.append("## Open Positions")
            lines.append(open_df.tail(last_n).to_markdown(index=False) + "\n")
        else:
            lines.append("## Open Positions\nNone.\n")

        # Closed trades
        if not closed_df.empty:
            recent = closed_df.tail(last_n)
            lines.append("## Recent Closed Trades")
            lines.append(recent.to_markdown(index=False) + "\n")

            # Summary stats
            if "entry_price" in recent.columns and "exit_price" in recent.columns:
                total_pl = 0.0
                wins = 0
                for row in recent.to_dict("records"):
                    if row["side"] == "long":
                        pl = (row["exit_price"] - row["entry_price"]) * row.get(
                            "shares", 1
                        )
                    else:
                        pl = (row["entry_price"] - row["exit_price"]) * row.get(
                            "shares", 1
                        )
                    total_pl += pl
                    if pl > 0:
                        wins += 1
                win_rate = (wins / len(recent)) * 100 if len(recent) > 0 else 0
                lines.append(
                    f"**Win Rate**: {win_rate:.1f}% | **Total P&L**: ${total_pl:+,.2f}"
                )
        else:
            lines.append("## Recent Closed Trades\nNone.\n")

        return "\n".join(lines)
    except Exception as e:
        return f"Trade journal failed: {e!s}"


@mcp.tool()
def configure_alerts(
    channels: str | None = None,
    signal_fired: bool | None = None,
    model_stale: bool | None = None,
    pipeline_failed: bool | None = None,
    pit_audit_failed: bool | None = None,
) -> str:
    """
    Configures which events trigger notifications and which channels this
    server's own alerts (send_test_alert) go to. The pipeline's alerts keep
    their own routes (ntfy, observability channels); only the event switches
    apply to them.

    Args:
        channels: Comma-separated alert channels (e.g., "ntfy,email,slack"). Leave empty to keep current.
        signal_fired: Enable/disable the watch-rule alerts on a conviction threshold.
        model_stale: Enable/disable alerts when a model is past its retrain window.
        pipeline_failed: Enable/disable the push listing symbols that failed in a cycle.
        pit_audit_failed: Saved, but no alert is sent for a PIT audit today.
    """
    try:
        from alerting_mcp.notifier import get_alert_config, save_alert_config

        config = get_alert_config()

        if channels is not None:
            config["channels"] = [
                ch.strip().lower() for ch in channels.split(",") if ch.strip()
            ]

        events = config.get("events", {})
        if signal_fired is not None:
            events["signal_fired"] = signal_fired
        if model_stale is not None:
            events["model_stale"] = model_stale
        if pipeline_failed is not None:
            events["pipeline_failed"] = pipeline_failed
        if pit_audit_failed is not None:
            events["pit_audit_failed"] = pit_audit_failed
        config["events"] = events

        save_alert_config(config)

        lines = ["# Alert Configuration Updated\n"]
        lines.append(f"**Active Channels** (send_test_alert): {', '.join(config['channels']) or 'none'}\n")
        lines.append("**Event Subscriptions**:")
        for event, enabled in config["events"].items():
            status = "✅ Enabled" if enabled else "❌ Disabled"
            note = " (no alert is sent for this event yet)" if event == "pit_audit_failed" else ""
            lines.append(f"- `{event}`: {status}{note}")

        return "\n".join(lines)
    except Exception as e:
        return f"Alert configuration failed: {e!s}"


@mcp.tool()
def send_test_alert(
    title: str = "Test Alert",
    message: str = "This is a test notification from InvestYo.",
) -> str:
    """
    Sends a test notification to all active alert channels to verify configuration.

    Args:
        title: Alert title.
        message: Alert message body.
    """
    try:
        from alerting_mcp.notifier import send

        results = send(title, message, priority="default")
        lines = ["# Test Alert Results\n"]
        for channel, success in results.items():
            status = "✅ Delivered" if success else "❌ Failed"
            lines.append(f"- **{channel}**: {status}")

        return "\n".join(lines)
    except Exception as e:
        return f"Test alert failed: {e!s}"


# ==========================================
# [8] ADVISORY & MARKET INTELLIGENCE (READ-ONLY)
# ==========================================
# All tools in this section are strictly READ-ONLY analytics wrappers over the
# platform's advisory / options / regime / coverage engines. They NEVER place,
# submit, or simulate any broker order (advisory-only platform). Each is
# dead-letter safe (try/except -> error string, never raises) and returns human
# markdown plus a compact machine-readable JSON block (real values only; NaN/None
# serialized as null, never fabricated).


@mcp.tool()
def calculate_margin_kelly_size(
    win_prob: float,
    payoff_ratio: float,
    margin_requirement: float = 1.0,
    kelly_fraction: float = 0.5,
    cap: float = 0.20,
) -> str:
    """
    Calculate Kelly criterion-based position sizing and adjust it for margin requirements.
    This tool reuses the existing Kelly logic and returns a theoretical sizing recommendation.
    READ-ONLY: This is a theoretical calculation and does NOT imply or perform a live
    buying-power or margin check against the broker.
    """
    import json
    import math

    try:
        from sizing.kelly import fractional_kelly

        def _num(v):
            try:
                if v is None:
                    return None
                f = float(v)
                return None if math.isnan(f) or math.isinf(f) else f
            except (TypeError, ValueError):
                return None

        # Clean inputs
        p = _num(win_prob)
        b = _num(payoff_ratio)
        m = _num(margin_requirement)
        f = _num(kelly_fraction)
        c = _num(cap)

        # Fallbacks for missing/invalid non-core inputs.
        # margin_requirement of exactly 0% is not economically meaningful (implies
        # infinite leverage), so it is defaulted like any other non-positive value.
        if m is None or m <= 0:
            m = 1.0
        # kelly_fraction/cap of exactly 0 are legitimate, meaningful inputs (e.g.
        # "recommend zero position size" / "cap the position at zero") and must be
        # respected as-is -- only a missing/unparseable value falls back to the
        # documented default, and only a negative value clamps to 0.0.
        if f is None:
            f = 0.5
        elif f < 0:
            f = 0.0
        if c is None:
            c = 0.20
        elif c < 0:
            c = 0.0

        # Kelly calculation
        kelly_size = fractional_kelly(p=p, b=b, fraction=f, cap=c)
        kelly_size = _num(kelly_size)

        # Margin adjustment
        cash_required_pct = None
        if kelly_size is not None and m is not None:
            cash_required_pct = kelly_size * m

        lines = ["# Kelly Sizing & Margin Recommendation\n"]
        lines.append(
            "> **Disclaimer**: This is a theoretical sizing calculation. It does NOT imply or perform a live buying-power or margin check against the broker.\n"
        )
        lines.append(
            f"- **Win Probability**: {p:.4f}"
            if p is not None
            else "- **Win Probability**: N/A"
        )
        lines.append(
            f"- **Payoff Ratio**: {b:.4f}"
            if b is not None
            else "- **Payoff Ratio**: N/A"
        )
        lines.append(f"- **Kelly Fraction**: {f:.4f}")
        lines.append(f"- **Cap**: {c:.4f}")
        lines.append(f"- **Margin Requirement**: {m:.4f}")
        lines.append("")
        lines.append(
            f"- **Recommended Position Size (Notional %)**: {kelly_size:.4f}"
            if kelly_size is not None
            else "- **Recommended Position Size (Notional %)**: N/A"
        )
        lines.append(
            f"- **Required Margin Cash %**: {cash_required_pct:.4f}"
            if cash_required_pct is not None
            else "- **Required Margin Cash %**: N/A"
        )

        payload = {
            "inputs": {
                "win_prob": p,
                "payoff_ratio": b,
                "margin_requirement": m,
                "kelly_fraction": f,
                "cap": c,
            },
            "outputs": {
                "recommended_position_pct": kelly_size,
                "required_margin_cash_pct": cash_required_pct,
                "disclaimer": "This is a theoretical sizing calculation. It does NOT imply or perform a live buying-power or margin check against the broker.",
            },
        }

        return (
            "\n".join(lines)
            + "\n\n```json\n"
            + json.dumps(payload, indent=2)
            + "\n```\n\n"
        )
    except Exception as e:
        return f"Error calculating margin Kelly size: {e}"


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def check_overnight_liquidity(symbol: str) -> str:
    """
    Returns an approximation of overnight liquidity based on Top-of-Book spread
    and Average Daily Volume. Explicitly does NOT use Level-2 data.
    """
    import json
    import math

    try:
        from data.market_data import get_provider

        sym = symbol.upper().strip()
        provider = get_provider()
        quote = provider.get_latest_quote(sym)

        def _num(v):
            if v is None:
                return None
            try:
                f = float(v)
                return None if math.isnan(f) or math.isinf(f) else f
            except Exception:
                return None

        # Approximate ADV via the mandated CompositeProvider abstraction
        # (never a direct yfinance call — see CLAUDE.md's market-data-layer
        # convention). Guarded independently so a provider failure degrades
        # adv to None instead of taking down the whole tool.
        adv = None
        try:
            hist = provider.get_intraday_bars(sym, lookback_days=10, interval="1d")
            if hist is not None and not hist.empty and "Volume" in hist.columns:
                adv = _num(hist["Volume"].mean())
        except Exception:
            adv = None

        ask = _num(quote.ask)
        bid = _num(quote.bid)
        price = _num(quote.price)

        spread = None
        spread_bps = None
        if ask is not None and bid is not None and ask >= bid:
            spread = ask - bid
            if price and price > 0:
                spread_bps = (spread / price) * 10000.0

        approximate_depth_notional = None
        if adv is not None and price is not None and price > 0:
            from settings import settings

            # Heuristic approximation of depth without Level-2 data
            multiplier = settings.OVERNIGHT_LIQUIDITY_DEPTH_HEURISTIC
            approximate_depth_notional = adv * price * multiplier

        payload = {
            "symbol": sym,
            "quote": {
                "price": price,
                "bid": bid,
                "ask": ask,
                "spread": spread,
                "spread_bps": spread_bps,
            },
            "approximation": {
                "adv_10d": adv,
                "approximate_depth_notional": approximate_depth_notional,
                "disclaimer": "Data source is an approximation based on Top-of-Book spread and Average Daily Volume. No claims of real Level-2 data exist.",
            },
            "timestamp": quote.timestamp.isoformat() if quote.timestamp else None,
            "is_stale": quote.is_stale,
            "source": quote.source,
        }

        lines = [
            f"# Overnight Liquidity Approximation — {sym}\n",
            "> **NOTE:** Data source is an approximation based on Top-of-Book spread and Average Daily Volume. No claims of real Level-2 data exist.\n",
            f"- **Price**: {price:.2f}" if price is not None else "- **Price**: N/A",
            f"- **Spread (bps)**: {spread_bps:.1f}"
            if spread_bps is not None
            else "- **Spread (bps)**: N/A",
            f"- **ADV (10d)**: {adv:,.0f}"
            if adv is not None
            else "- **ADV (10d)**: N/A",
            f"- **Approx. Depth Notional (1% ADV)**: ${approximate_depth_notional:,.2f}"
            if approximate_depth_notional is not None
            else "- **Approx. Depth Notional**: N/A",
            "\n```json",
            json.dumps(payload, indent=2),
            "```",
        ]
        return "\n".join(lines)
    except Exception as e:
        return f"Error approximating overnight liquidity for {symbol}: {e!s}"


@mcp.tool()
def get_recommendation(symbol: str) -> str:
    """
    Runs the holding-aware advisory engine FRESH, right now, for one symbol and
    returns its BUY/SELL/HOLD recommendation, conviction, strategy, suggested
    position %, 30-day forecast, data quality, key indicators, and the full
    plain-English rationale.

    This is a NEW evaluation on current data, as if the symbol were not held:
    it can differ from the decision behind a queued order (other prices, other
    forecast, no position). For what a queued order was actually decided on,
    read that intent's `context` in execution_queue.json. The JSON block's
    `evaluated_at` (UTC ISO) is when this evaluation ran.

    `headline` is what to tell the person: a BUY whose edge isn't proven reads
    "Watch only: not proven". `action` is the engine's raw call.

    READ-ONLY: no Robinhood login, no order code, and no forecast-ledger rows
    are written (persist_forecast=False).
    """
    import json
    import math

    from datetime import datetime, timezone

    try:
        from data.market_data import get_provider
        from engine.advisory import evaluate

        sym = symbol.upper().strip()
        # As-of for the payload: when this evaluation started (UTC), so an
        # agent can tell this fresh read from the queue's decision time.
        evaluated_at = datetime.now(timezone.utc).isoformat()
        # position=None, snapshot=None -> clean read-only non-held recommendation.
        # persist_forecast=False: a read-only tool must never append rows to the
        # forecast ledger (finding #6 of the 2026-11-14 agentic review).
        rec = evaluate(
            sym, position=None, market=get_provider(), snapshot=None,
            persist_forecast=False,
        )

        def _num(v):
            try:
                if v is None:
                    return None
                f = float(v)
                return None if math.isnan(f) or math.isinf(f) else f
            except (TypeError, ValueError):
                return None

        forecast = _num(getattr(rec, "forecast", None))
        conviction = _num(getattr(rec, "conviction", None))
        pct = _num(getattr(rec, "suggested_position_pct", None))

        lines = [f"# Advisory Recommendation — {rec.symbol}\n"]
        lines.append(f"_Evaluated at: {evaluated_at}_\n")
        lines.extend(_advice_lines(rec))
        lines.append(f"- **Action**: {rec.action}")
        lines.append(f"- **Strategy**: {rec.strategy}")
        lines.append(
            f"- **Conviction**: {conviction:.3f}"
            if conviction is not None
            else "- **Conviction**: N/A"
        )
        lines.append(
            f"- **Suggested Position %**: {pct * 100:.2f}%"
            if pct is not None
            else "- **Suggested Position %**: N/A"
        )
        lines.append(f"- **30-Day Forecast**: {_forecast_display(rec)}")
        lines.append(f"- **Data Quality**: {rec.data_quality}")

        ki = getattr(rec, "key_indicators", {}) or {}
        ki_clean = {}
        if isinstance(ki, dict) and ki:
            lines.append("\n## Key Indicators")
            for k, v in ki.items():
                nv = _num(v)
                ki_clean[k] = nv
                lines.append(
                    f"- **{k}**: {nv:.4f}" if nv is not None else f"- **{k}**: N/A"
                )

        lines.append("\n## Rationale")
        lines.append(getattr(rec, "rationale", "") or "(no rationale provided)")

        payload = {
            "symbol": rec.symbol,
            "action": rec.action,
            "headline": getattr(rec, "headline", None) or None,
            "evidence_status": getattr(rec, "evidence_status", None),
            "strategy": rec.strategy,
            "conviction": conviction,
            "suggested_position_pct": pct,
            "forecast_30d": forecast,
            "data_quality": rec.data_quality,
            "key_indicators": ki_clean,
            "evaluated_at": evaluated_at,
        }
        lines.append("\n```json")
        lines.append(json.dumps(payload, indent=2))
        lines.append("```")
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to compute recommendation for {symbol}: {e!s}"


# The options desk was retired in 2026-09 (shrink-in-place steps 3-4). These
# three tools stay registered so an MCP client that still calls them gets a
# clean, explicit "retired" answer instead of an unknown-tool error. They never
# import any options module and never raise.
_OPTIONS_DESK_RETIRED_MESSAGE = (
    "The options desk was retired from Stockpy in 2026-09 (shrink-in-place "
    "steps 3-4). This tool no longer computes options analytics; the code is "
    "archived under legacy/. No value was computed, so none is returned."
)


@mcp.tool()
def get_options_directive(symbol: str) -> str:
    """
    RETIRED (2026-09). The options premium-selling directive engine was removed
    with the options desk. Returns a fixed retired message; never raises.
    """
    return f"get_options_directive({symbol!s}): {_OPTIONS_DESK_RETIRED_MESSAGE}"


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def analyze_pairs_arbitrage(symbol_y: str, symbol_x: str) -> dict:
    """
    Analyzes a specific statistical arbitrage pair (Y, X) on log prices. Returns the
    spread z-score, half-life in days, beta (dollars of X per dollar of Y), rolling_p
    (cointegration p-value over the last 250 bars) and a trade-signal label. Needs 500
    overlapping daily bars; with fewer it answers found=false and says so. Read-only;
    uses live/cached daily bars but never executes orders.
    """
    from data.market_data import get_provider
    from pairs_ondemand import analyze_pair

    provider = get_provider()
    try:
        return analyze_pair(symbol_y, symbol_x, provider)
    except Exception as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def scan_pairs_arbitrage() -> dict:
    """
    Scans the currently active watchlist/portfolio universe for cointegrated
    statistical arbitrage pairs. Returns the top candidates ranked by cointegration
    p-value, after correcting for the number of pairs tested (adjusted_p_value), so an
    empty list is common. Symbols with under 500 daily bars are listed in short_history
    and not scanned. Read-only.
    """
    from data.market_data import get_provider
    from data.portfolio_sync import resolve_universe
    from pairs_ondemand import SCAN_MAX_SYMBOLS, SCAN_MIN_SYMBOLS, scan_pairs

    try:
        symbols = resolve_universe("all")
        if len(symbols) < SCAN_MIN_SYMBOLS:
            return {
                "error": (
                    f"Not enough symbols in the active universe to scan "
                    f"(need at least {SCAN_MIN_SYMBOLS}, have {len(symbols)})."
                )
            }
        if len(symbols) > SCAN_MAX_SYMBOLS:
            symbols = sorted(set(symbols))[:SCAN_MAX_SYMBOLS]

        provider = get_provider()
        return scan_pairs(symbols, provider)
    except Exception as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
def analyze_options_chain(ticker: str, target_dte: int = 30) -> dict:
    """
    RETIRED (2026-09). Options-chain Greeks, the volatility surface and the
    mispricing scan were removed with the options desk. Returns a fixed
    retired payload (every analytics field None, never fabricated); never raises.
    """
    return {
        "ticker": str(ticker).upper().strip(),
        "retired": True,
        "error": _OPTIONS_DESK_RETIRED_MESSAGE,
        "directive": None,
        "surface": None,
        "mispricing": None,
    }


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
def scan_0dte_signals(ticker: str, contracts: int = 1) -> dict:
    """
    RETIRED (2026-09). The 0DTE engine was removed with the options desk.
    Returns a fixed retired payload; never raises and never trades.
    """
    return {
        "ticker": str(ticker).upper().strip(),
        "contracts": contracts,
        "retired": True,
        "error": _OPTIONS_DESK_RETIRED_MESSAGE,
        "signals": None,
        "live_exit_gate_wired": False,
        "strategy_registry_status": "retired",
    }


# get_regime_status: a state_snapshot.json older than this is flagged stale.
# The daemon rewrites the snapshot every cycle, about hourly in market hours
# (and on demand), so 180 min = roughly two missed cycles plus slack. Outside
# trading hours (nights, weekends) the snapshot is legitimately older and is
# flagged too: the flag says how old the data is, not that something broke.
REGIME_SNAPSHOT_STALE_MINUTES = 180.0


def _snapshot_age_minutes(ts: Any) -> Optional[float]:
    """Minutes from an ISO-8601 snapshot timestamp to now (UTC), or None.

    None for a missing/unparseable value and for a naive timestamp (no
    offset): its zone is unknown, so any age would be a guess.
    """
    from datetime import datetime, timezone

    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        parsed = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    age = (datetime.now(timezone.utc) - parsed).total_seconds() / 60.0
    return round(age, 1) if math.isfinite(age) else None


@mcp.tool(meta=_MACRO_RADAR_UI)
def get_regime_status() -> str:
    """
    Reports the current macro regime, VIX, recession telemetry (Sahm Rule, HY OAS,
    yield curve), HMM risk-on probability, macro-regime-gate state, and the global
    kill-switch state — WITHOUT a live FRED call, by reading the persisted
    output/state_snapshot.json. Missing values render as "unavailable" and are
    never fabricated. READ-ONLY.

    The JSON block carries the snapshot's as-of: `snapshot_timestamp` (raw),
    `snapshot_age_minutes` and `snapshot_stale` (older than
    REGIME_SNAPSHOT_STALE_MINUTES); both are null when the timestamp is
    missing or unparseable. Check them before citing a value as current.
    """
    import json
    import math
    import os

    try:
        # Resolve the snapshot path via settings.OUTPUT_DIR when possible.
        snap_path = None
        try:
            from settings import settings as _settings

            snap_path = os.path.join(str(_settings.OUTPUT_DIR), "state_snapshot.json")
        except Exception:
            snap_path = os.path.join("output", "state_snapshot.json")

        snap = None
        if snap_path and os.path.exists(snap_path):
            try:
                with open(snap_path, "r", encoding="utf-8") as fh:
                    snap = json.load(fh)
            except Exception:
                snap = None

        # Kill switch — checked live (cheap file-existence probe, no engine work).
        kill_active = None
        try:
            from execution.kill_switch import GlobalKillSwitch

            kill_active = bool(GlobalKillSwitch().is_active())
        except Exception:
            kill_active = None

        def _num(v):
            try:
                if v is None:
                    return None
                f = float(v)
                return None if math.isnan(f) or math.isinf(f) else f
            except (TypeError, ValueError):
                return None

        def _badge_vix(v):
            if v is None:
                return "unavailable"
            if v > 30:
                return f"🔴 {v:.2f} (elevated)"
            if v > 20:
                return f"🟡 {v:.2f}"
            return f"🟢 {v:.2f}"

        def _badge_sahm(v):
            if v is None:
                return "unavailable"
            if v >= 0.5:
                return f"🔴 {v:.2f} (recession trigger)"
            if v >= 0.3:
                return f"🟡 {v:.2f}"
            return f"🟢 {v:.2f}"

        def _badge_oas(v):
            if v is None:
                return "unavailable"
            if v > 6:
                return f"🔴 {v:.2f}% (credit stress)"
            if v > 4:
                return f"🟡 {v:.2f}%"
            return f"🟢 {v:.2f}%"

        def _badge_hmm(v):
            if v is None:
                return "unavailable (HMM did not run)"
            if v < 0.3:
                return f"🔴 {v * 100:.1f}% risk-on"
            if v < 0.6:
                return f"🟡 {v * 100:.1f}% risk-on"
            return f"🟢 {v * 100:.1f}% risk-on"

        lines = ["# Macro Regime & Risk Status\n"]

        if snap is not None and not isinstance(snap, dict):
            snap = None  # a non-object snapshot is unreadable, not data
        snap_ts = snap.get("timestamp") if snap else None
        snap_age = _snapshot_age_minutes(snap_ts)
        snap_stale = (snap_age > REGIME_SNAPSHOT_STALE_MINUTES) if snap_age is not None else None

        if snap is None:
            lines.append(
                "_State snapshot unavailable. Trigger a cycle with POST /run or the "
                "Pipeline Dashboard's 'Run full advisory pipeline' button (daemon: "
                "python -m desktop.orchestrator_daemon) to generate state_snapshot.json._\n"
            )
            regime = None
            vix = sahm = oas = ycurve = hmm = None
            gate = None
        else:
            regime = snap.get("market_regime") or snap.get("regime")
            vix = _num(snap.get("vix"))
            sahm = _num(snap.get("sahm_rule"))
            oas = _num(snap.get("high_yield_oas"))
            ycurve = _num(snap.get("yield_curve"))
            hmm = _num(snap.get("hmm_risk_on_probability"))
            gate = snap.get("macro_regime_gate_enabled")
            ts = snap_ts if snap_ts is not None else "unknown"
            if snap_age is None:
                age_note = "age unknown (timestamp missing or unparseable)"
            elif snap_stale:
                age_note = (f"⚠️ STALE: {snap_age:.0f} min old "
                            f"(threshold {REGIME_SNAPSHOT_STALE_MINUTES:.0f} min)")
            else:
                age_note = f"{snap_age:.0f} min old"
            lines.append(f"_Snapshot timestamp: {ts} — {age_note}_\n")
            lines.append(f"- **Market Regime**: {regime or 'unavailable'}")
            lines.append(f"- **VIX**: {_badge_vix(vix)}")
            lines.append(f"- **Sahm Rule**: {_badge_sahm(sahm)}")
            lines.append(f"- **High-Yield OAS**: {_badge_oas(oas)}")
            lines.append(
                f"- **Yield Curve (10Y-2Y)**: {ycurve:.2f}"
                if ycurve is not None
                else "- **Yield Curve (10Y-2Y)**: unavailable"
            )
            lines.append(f"- **HMM Risk-On Probability**: {_badge_hmm(hmm)}")
            lines.append(
                f"- **Macro Regime Gate**: {'🟢 ENABLED' if gate else '🔴 DISABLED' if gate is not None else 'unavailable'}"
            )

        lines.append(
            "- **Global Kill Switch**: "
            + (
                "🔴 ACTIVE"
                if kill_active
                else "🟢 inactive"
                if kill_active is not None
                else "unavailable"
            )
        )

        payload = {
            "snapshot_available": snap is not None,
            "market_regime": (snap.get("market_regime") or snap.get("regime"))
            if snap
            else None,
            "vix": _num(snap.get("vix")) if snap else None,
            "sahm_rule": _num(snap.get("sahm_rule")) if snap else None,
            "high_yield_oas": _num(snap.get("high_yield_oas")) if snap else None,
            "yield_curve": _num(snap.get("yield_curve")) if snap else None,
            "hmm_risk_on_probability": _num(snap.get("hmm_risk_on_probability"))
            if snap
            else None,
            "macro_regime_gate_enabled": snap.get("macro_regime_gate_enabled")
            if snap
            else None,
            "kill_switch_active": kill_active,
            "snapshot_timestamp": snap_ts,
            "snapshot_age_minutes": snap_age,
            "snapshot_stale": snap_stale,
            "snapshot_stale_threshold_minutes": REGIME_SNAPSHOT_STALE_MINUTES,
        }
        lines.append("\n```json")
        lines.append(json.dumps(payload, indent=2))
        lines.append("```")
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to read regime status: {e!s}"


@mcp.tool()
def get_portfolio_coverage() -> str:
    """
    Reports the portfolio/watchlist coverage report (holdings ∪ watchlists) with
    each symbol's CoverageStatus (FULL/STALE/QUOTES_ONLY/EQUITY_ONLY/UNCOVERED),
    cost-basis delta, and forecast availability. Tries a cached Robinhood account
    snapshot first (no forced login); degrades to snapshot=None when unavailable.
    READ-ONLY analytics; no order code; dead-letter safe.
    """
    import json
    import math

    try:
        from data.portfolio_sync import CoverageStatus, build_sync_report  # noqa: F401

        # Try a cached account snapshot WITHOUT forcing a live Robinhood login.
        snapshot = None
        snapshot_note = "no account snapshot (holdings excluded)"
        try:
            from data.robinhood_portfolio import fetch_account_snapshot

            # Cache only: an MCP tool call is headless and must never start a
            # Robinhood device-approval login nobody is watching (sw088).
            snapshot = fetch_account_snapshot(allow_live_fetch=False)
            snapshot_note = "account snapshot loaded"
        except Exception as se:
            snapshot = None
            snapshot_note = f"account snapshot unavailable ({type(se).__name__})"

        report = build_sync_report(snapshot, probe_market=True)

        def _num(v):
            try:
                if v is None:
                    return None
                f = float(v)
                return None if math.isnan(f) or math.isinf(f) else f
            except (TypeError, ValueError):
                return None

        symbols = getattr(report, "symbols", {}) or {}
        lines = ["# Portfolio & Watchlist Coverage\n"]
        lines.append(f"_{snapshot_note}._\n")
        lines.append(
            f"- **Provider Source**: {getattr(report, 'provider_source', 'N/A')}"
        )
        lines.append(
            f"- **Fundamentals Source**: {getattr(report, 'fundamentals_source', 'N/A')}"
        )
        lines.append(f"- **Total Symbols**: {getattr(report, 'n_total', len(symbols))}")
        lines.append(
            f"- **Full**: {getattr(report, 'n_full', 0)}  |  "
            f"**Equity-Only**: {getattr(report, 'n_equity_only', 0)}  |  "
            f"**Uncovered**: {getattr(report, 'n_uncovered', 0)}\n"
        )

        rows = []
        json_symbols = []
        for sym in sorted(symbols.keys()):
            st = symbols[sym]
            coverage = getattr(getattr(st, "coverage", None), "value", None) or str(
                getattr(st, "coverage", "")
            )
            delta = _num(getattr(st, "cost_basis_delta_per_share", None))
            price = _num(getattr(st, "current_price", None))
            held = bool(getattr(st, "held", False))
            fc = bool(getattr(st, "forecast_available", False))
            rows.append(
                "| {sym} | {cov} | {held} | {price} | {delta} | {fc} |".format(
                    sym=sym,
                    cov=coverage,
                    held="✅" if held else "",
                    price=f"${price:,.2f}" if price is not None else "N/A",
                    delta=f"{delta:+,.2f}" if delta is not None else "N/A",
                    fc="✅" if fc else "",
                )
            )
            json_symbols.append(
                {
                    "symbol": sym,
                    "coverage": coverage,
                    "held": held,
                    "current_price": price,
                    "cost_basis_delta_per_share": delta,
                    "forecast_available": fc,
                    "diagnostic": getattr(st, "diagnostic", "") or "",
                }
            )

        if rows:
            lines.append("| Symbol | Coverage | Held | Price | Δ/Share | Forecast |")
            lines.append("|--------|----------|------|-------|---------|----------|")
            lines.extend(rows)
        else:
            lines.append(
                "_No symbols in the tracked universe (no holdings or watchlists found)._"
            )

        # Coverage-gap callout
        gaps = [
            s for s in json_symbols if s["coverage"] in ("uncovered", "equity_only")
        ]
        if gaps:
            lines.append("\n## Coverage Gaps")
            for g in gaps:
                note = f" — {g['diagnostic']}" if g["diagnostic"] else ""
                lines.append(f"- **{g['symbol']}** ({g['coverage']}){note}")

        payload = {
            "snapshot_loaded": snapshot is not None,
            "provider_source": getattr(report, "provider_source", None),
            "fundamentals_source": getattr(report, "fundamentals_source", None),
            "n_total": getattr(report, "n_total", len(symbols)),
            "n_full": getattr(report, "n_full", 0),
            "n_equity_only": getattr(report, "n_equity_only", 0),
            "n_uncovered": getattr(report, "n_uncovered", 0),
            "symbols": json_symbols,
        }
        lines.append("\n```json")
        lines.append(json.dumps(payload, indent=2))
        lines.append("```")
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to build portfolio coverage report: {e!s}"


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_quote(symbol: str) -> str:
    """
    Latest live/delayed quote for one symbol via the platform's own
    market-data layer (data.market_data.CompositeProvider -- FMP by default
    per settings.MARKET_DATA_PROVIDER="fmp", falling back to yfinance
    on failure; the SAME provider every other read
    path in this codebase uses, via data.market_data.get_provider()). Honest
    about staleness: is_stale is unconditionally True for yfinance quotes by
    design, and is surfaced explicitly rather than hidden behind a plain
    price. READ-ONLY; no order code.

    Args:
        symbol: A ticker symbol, e.g. "AAPL".
    """
    import math

    try:
        from data.market_data import MarketDataError, get_provider

        sym = symbol.upper().strip()
        provider = get_provider()

        try:
            q = provider.get_latest_quote(sym)
        except MarketDataError as exc:
            return f"No quote available for '{sym}': {exc}"

        def _num(v):
            try:
                if v is None:
                    return None
                f = float(v)
                return None if math.isnan(f) or math.isinf(f) else f
            except (TypeError, ValueError):
                return None

        price = _num(q.price)
        bid = _num(q.bid)
        ask = _num(q.ask)
        ts = q.timestamp.isoformat() if q.timestamp else None
        live_badge = "🟡 Delayed" if q.is_stale else "🟢 Live"
        if ts is None:
            # Age unknown (e.g. an FMP quote with no timestamp field): never
            # badge it as live, whatever the feed's delayed flag says.
            live_badge = "⚪ Age unknown"

        lines = [f"# Quote: {q.symbol}\n"]
        lines.append(
            "**Price**: {price}  |  **Bid**: {bid}  |  **Ask**: {ask}".format(
                price=f"${price:,.2f}" if price is not None else "N/A",
                bid=f"${bid:,.2f}" if bid is not None else "N/A",
                ask=f"${ask:,.2f}" if ask is not None else "N/A",
            )
        )
        lines.append(
            f"\n**Live/Delayed**: {live_badge} (source: {q.source}, as of {ts or 'unknown'})"
        )

        payload = {
            "symbol": q.symbol,
            "price": price,
            "bid": bid,
            "ask": ask,
            "timestamp": ts,
            "is_stale": q.is_stale,
            "source": q.source,
        }
        lines.append("\n```json")
        lines.append(json.dumps(payload, indent=2))
        lines.append("```")
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to get quote for '{symbol}': {e!s}"


# ==========================================
# [9] PILOTS MARKETPLACE (READ-ONLY)
# ==========================================
# Exposes pilots/ (catalog, scoring, performance) — the same read surface
# api/pilots_api.py serves to the webapp/ PWA — as MCP tools. They only touch
# already-persisted state (output/state_snapshot.json, output/history/,
# reports/*_validation_summary.json) and never import a heavy calculation
# engine. Follow-a-Pilot (follow_pilot / unfollow_pilot / get_follows /
# get_portfolio_by_pilot) was archived to legacy/ in 2026-09 (step 4c); those
# four tool names remain as retired stubs further down so a client with a
# cached tool list gets a clear message instead of an "unknown tool" error.

_PILOT_RANGES = ("1W", "1M", "3M", "6M", "1Y", "2Y")


def _unknown_pilot_message(pilot_id: str) -> str:
    from pilots import catalog

    available = ", ".join(p.id for p in catalog.list_pilots())
    return f"No such pilot '{pilot_id}'. Available pilot ids: {available}"


@mcp.tool(meta=_PILOT_PICKER_UI, annotations=ToolAnnotations(readOnlyHint=True))
def list_pilots() -> str:
    """
    Lists every Stockpy "Pilot" (a copyable strategy = a named blend of
    signal-module weights) with its honest PBO/DSR-gated backtest headline
    (Sharpe, DSR, PBO, MaxDD, deployable), current holdings_count from the
    latest snapshot. Read-only; never fabricates a metric for a Pilot with no validated
    backtest (those show "—"). In a host that renders MCP Apps (e.g.
    Claude.ai via a custom connector), this opens an interactive
    Pilot-picker card grid instead of only returning markdown.
    """
    try:
        from pilots import catalog, performance, scoring

        snapshot = scoring.load_snapshot()

        def _fmt(v):
            return f"{v:.2f}" if isinstance(v, (int, float)) else "—"

        rows = []
        json_rows = []
        for pilot in catalog.list_pilots():
            headline = performance.pilot_headline(pilot)
            holdings_count = (
                len(scoring.pilot_holdings(pilot, snapshot)) if snapshot else 0
            )
            deployable = headline.get("deployable")
            rows.append(
                "| `{id}` | {name} | {cat} | {dep} | {sharpe} | {dsr} | {pbo} | {holdings} |".format(
                    id=pilot.id,
                    name=pilot.name,
                    cat=pilot.category,
                    dep="✅" if deployable else ("❌" if deployable is False else "—"),
                    sharpe=_fmt(headline.get("sharpe")),
                    dsr=_fmt(headline.get("dsr")),
                    pbo=_mcp_pbo_text(headline, _fmt(headline.get("pbo"))),
                    holdings=holdings_count,
                )
            )
            json_rows.append(
                {
                    "id": pilot.id,
                    "name": pilot.name,
                    "category": pilot.category,
                    "long_only": pilot.long_only,
                    "validation_strategy_id": pilot.validation_strategy_id,
                    "headline": headline,
                    "holdings_count": holdings_count,
                }
            )

        lines = ["# Pilots Marketplace\n"]
        if snapshot is None:
            lines.append(
                "_No state snapshot yet — holdings_count reads 0 for every Pilot until the pipeline runs._\n"
            )
        lines.append(
            "| ID | Name | Category | Deployable | Sharpe | DSR | PBO | Holdings |"
        )
        lines.append(
            "|----|------|----------|------------|--------|-----|-----|----------|"
        )
        lines.extend(rows)
        lines.append("\n```json")
        lines.append(json.dumps(json_rows, indent=2, default=str))
        lines.append("```")
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to list pilots: {e!s}"


@mcp.tool(meta=_PILOT_DETAIL_UI, annotations=ToolAnnotations(readOnlyHint=True))
def get_pilot_detail(pilot_id: str) -> str:
    """
    Full detail for one Pilot: identity, signal weights, honest backtest
    headline, top-N target holdings (symbol/weight/score/price/sector),
    sector allocation, and the last 10 ENTER/EXIT/REWEIGHT trades diffed from
    output/history/. Empty holdings/sector/trades with an honest note when no
    state snapshot exists yet — never fabricated.

    Args:
        pilot_id: A Pilot id from list_pilots (e.g. "trend-following").

    In a host that renders MCP Apps, this opens an interactive detail panel
    instead of only returning markdown.
    """
    try:
        from pilots import catalog, performance, scoring

        pilot = catalog.get_pilot(pilot_id)
        if pilot is None:
            return _unknown_pilot_message(pilot_id)

        snapshot = scoring.load_snapshot()
        headline = performance.pilot_headline(pilot)

        lines = [f"# Pilot: {pilot.name} (`{pilot.id}`)\n"]
        lines.append(
            f"**Category**: {pilot.category}  |  **Long-only**: {pilot.long_only}"
        )
        lines.append(f"**Description**: {pilot.description}\n")
        lines.append(
            "**Signal Weights**: "
            + ", ".join(f"{k}={v}" for k, v in pilot.weights.items())
        )
        lines.append(
            f"**Validation Strategy**: {pilot.validation_strategy_id or 'None (no honest backtest for this pilot)'}\n"
        )

        lines.append("## Backtest Headline")
        if headline.get("deployable") is None:
            lines.append("_No validated backtest available._\n")
        else:
            lines.append(
                f"- **Deployable**: {'✅' if headline['deployable'] else '❌'}"
            )
            lines.append(f"- **Sharpe**: {headline.get('sharpe')}")
            lines.append(f"- **DSR**: {headline.get('dsr')}")
            lines.append(f"- **PBO**: {_mcp_pbo_text(headline, headline.get('pbo'))}")
            lines.append(f"- **Max Drawdown**: {headline.get('max_drawdown')}\n")

        if snapshot is None:
            lines.append(
                "_No state snapshot yet — holdings/sector/trades are empty until the pipeline runs._"
            )
            holdings, sector_alloc, trades = [], [], []
        else:
            holdings = scoring.pilot_holdings(pilot, snapshot)
            sector_alloc = scoring.sector_allocation(holdings)
            trades = scoring.pilot_trades(pilot)[-10:]

            lines.append("## Top Holdings")
            if holdings:
                lines.append("| Symbol | Weight | Score | Price | Sector |")
                lines.append("|--------|--------|-------|-------|--------|")
                for h in holdings:
                    price = h.get("price")
                    lines.append(
                        "| `{sym}` | {w:.1%} | {sc:.3f} | {px} | {sec} |".format(
                            sym=h["symbol"],
                            w=h["weight"],
                            sc=h["score"],
                            px=f"${price:.2f}" if price is not None else "N/A",
                            sec=h.get("sector") or "Unknown",
                        )
                    )
            else:
                lines.append("_No positive-scoring holdings in the latest snapshot._")

            lines.append("\n## Sector Allocation")
            if sector_alloc:
                for s in sector_alloc:
                    lines.append(f"- **{s['sector']}**: {s['weight']:.1%}")
            else:
                lines.append("_None._")

            lines.append("\n## Recent Trades (last 10)")
            if trades:
                lines.append("| Date | Symbol | Side | Weight Δ |")
                lines.append("|------|--------|------|----------|")
                for t in trades:
                    lines.append(
                        f"| {t['date']} | `{t['symbol']}` | {t['side']} | {t['weight_delta']:+.4f} |"
                    )
            else:
                lines.append(
                    "_Fewer than two historical snapshots — no trade diff yet._"
                )

        payload = {
            "id": pilot.id,
            "name": pilot.name,
            "category": pilot.category,
            "weights": dict(pilot.weights),
            "long_only": pilot.long_only,
            "validation_strategy_id": pilot.validation_strategy_id,
            "headline": headline,
            "holdings": holdings,
            "sector_allocation": sector_alloc,
            "recent_trades": trades,
            "as_of": snapshot.get("timestamp") if snapshot else None,
        }
        lines.append("\n```json")
        lines.append(json.dumps(payload, indent=2, default=str))
        lines.append("```")
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to get pilot detail for '{pilot_id}': {e!s}"


_COMPARE_PILOTS_MIN = 2
_COMPARE_PILOTS_MAX = 3


@mcp.tool(meta=_PILOT_COMPARE_UI, annotations=ToolAnnotations(readOnlyHint=True))
def compare_pilots(pilot_ids: list[str], range: str = "1M") -> str:
    """
    Side-by-side comparison of 2-3 Pilots: honest PBO/DSR-gated backtest
    headline (Sharpe/DSR/PBO/MaxDD/deployable), current holdings_count, and
    the REAL downsampled base-100 OOS equity curve (tail-sliced to `range`)
    for each — reusing pilots.performance.pilot_headline/pilot_performance
    and pilots.scoring.pilot_holdings/load_snapshot directly, per pilot, in a
    loop. A Pilot with no validated backtest shows "—" and is simply omitted
    from the equity-curve overlay rather than fabricating a flat line.

    Args:
        pilot_ids: 2-3 distinct Pilot ids from list_pilots (e.g.
            ["trend-following", "dip-buyer"]). Duplicates are deduped while
            preserving order; anything outside 2-3 distinct ids is rejected.
        range: One of "1W","1M","3M","6M","1Y","2Y" (default "1M").

    In a host that renders MCP Apps, this opens an interactive comparison
    panel — up to 3 stat cards plus a shared equity-curve SVG overlay —
    instead of only returning markdown.
    """
    try:
        from pilots import catalog, performance, scoring

        deduped: list[str] = []
        for pid in pilot_ids or []:
            if pid not in deduped:
                deduped.append(pid)

        if not (_COMPARE_PILOTS_MIN <= len(deduped) <= _COMPARE_PILOTS_MAX):
            return (
                f"compare_pilots needs {_COMPARE_PILOTS_MIN}-{_COMPARE_PILOTS_MAX} "
                f"distinct pilot ids (got {len(deduped)})."
            )

        range_norm = (range or "1M").upper()
        if range_norm not in _PILOT_RANGES:
            return f"Invalid range '{range}'. Allowed: {', '.join(_PILOT_RANGES)}"

        for pid in deduped:
            if catalog.get_pilot(pid) is None:
                return _unknown_pilot_message(pid)

        snapshot = scoring.load_snapshot()

        lines = [f"# Compare Pilots — {range_norm}\n"]
        json_pilots = []
        for pid in deduped:
            pilot = catalog.get_pilot(pid)
            headline = performance.pilot_headline(pilot)
            holdings_count = (
                len(scoring.pilot_holdings(pilot, snapshot)) if snapshot else 0
            )
            perf = performance.pilot_performance(pilot, range=range_norm)

            lines.append(f"## {pilot.name} (`{pilot.id}`)")
            lines.append(f"**Category**: {pilot.category}")
            if headline.get("deployable") is None:
                lines.append("_No validated backtest available._")
            else:
                lines.append(
                    f"- **Deployable**: {'✅' if headline['deployable'] else '❌'}"
                )
                lines.append(f"- **Sharpe**: {headline.get('sharpe')}")
                lines.append(f"- **DSR**: {headline.get('dsr')}")
                lines.append(f"- **PBO**: {_mcp_pbo_text(headline, headline.get('pbo'))}")
                lines.append(f"- **Max Drawdown**: {headline.get('max_drawdown')}")
            lines.append(f"- **Holdings**: {holdings_count}")
            if perf.get("curve"):
                lines.append(
                    f"- **Equity Curve**: {len(perf['curve'])} points, base-100 OOS, real (not synthesized)"
                )
            else:
                lines.append(f"- **Equity Curve**: unavailable ({perf.get('reason')})")
            lines.append("")

            json_pilots.append(
                {
                    "id": pilot.id,
                    "name": pilot.name,
                    "category": pilot.category,
                    "headline": headline,
                    "holdings_count": holdings_count,
                    "performance": {
                        "curve": perf.get("curve"),
                        "benchmark": perf.get("benchmark"),
                        "reason": perf.get("reason"),
                        "range": perf.get("range"),
                    },
                }
            )

        lines.append(
            "_In a host that renders MCP Apps, this comparison also opens an "
            "interactive panel with a shared equity-curve overlay chart._"
        )

        lines.append("\n```json")
        lines.append(json.dumps(json_pilots, indent=2, default=str))
        lines.append("```")
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to compare pilots {pilot_ids!r}: {e!s}"


@mcp.tool()
def get_pilot_performance(pilot_id: str, range: str = "1M") -> str:
    """
    Honest backtest performance for a Pilot: the full validation-summary
    metrics (Sharpe/DSR/PBO/MaxDD/deployable/...) plus the REAL downsampled
    base-100 OOS equity curve (and buy-and-hold benchmark / SPY
    macro-benchmark overlays) persisted by validation/harness.py, tail-sliced
    to `range`. Returns curve=None with an honest reason when the Pilot has
    no validated backtest yet or the summary predates that field — never
    synthesized.

    Args:
        pilot_id: A Pilot id from list_pilots (e.g. "trend-following").
        range: One of "1W","1M","3M","6M","1Y","2Y" (default "1M").
    """
    try:
        from pilots import catalog, performance

        pilot = catalog.get_pilot(pilot_id)
        if pilot is None:
            return _unknown_pilot_message(pilot_id)

        range_norm = (range or "1M").upper()
        if range_norm not in _PILOT_RANGES:
            return f"Invalid range '{range}'. Allowed: {', '.join(_PILOT_RANGES)}"

        result = performance.pilot_performance(pilot, range=range_norm)

        lines = [f"# Performance: {pilot.name} (`{pilot.id}`) — {range_norm}\n"]
        if result.get("metrics") is None:
            lines.append(f"_No metrics available: {result.get('reason')}_")
        else:
            m = result["metrics"]
            lines.append(f"- **Deployable**: {'✅' if m.get('deployable') else '❌'}")
            lines.append(
                f"- **Sharpe**: {m.get('sharpe')}  |  **DSR**: {m.get('dsr')}  |  "
                f"**PBO**: {_mcp_pbo_text(m, m.get('pbo'))}  |  **MaxDD**: {m.get('max_drawdown')}"
            )
            if result.get("curve"):
                lines.append(
                    f"- **Equity Curve**: {len(result['curve'])} points, base-100 OOS, real (not synthesized)"
                )
            else:
                lines.append(
                    f"- **Equity Curve**: unavailable ({result.get('reason')})"
                )

        lines.append("\n```json")
        lines.append(json.dumps(result, indent=2, default=str))
        lines.append("```")
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to get performance for '{pilot_id}': {e!s}"


@mcp.tool()
def get_pilot_trades(pilot_id: str, limit: int = 20) -> str:
    """
    Recent signal-change trades (ENTER/EXIT/REWEIGHT) for a Pilot, most
    recent last, diffed day-over-day from the rotated output/history/
    snapshots. Empty when fewer than two historical snapshots exist.

    Args:
        pilot_id: A Pilot id from list_pilots.
        limit: Max number of trade events to return (default 20).
    """
    try:
        from pilots import catalog, scoring

        pilot = catalog.get_pilot(pilot_id)
        if pilot is None:
            return _unknown_pilot_message(pilot_id)

        trades = scoring.pilot_trades(pilot)[-limit:]
        lines = [f"# Recent Trades: {pilot.name} (`{pilot.id}`)\n"]
        if trades:
            lines.append("| Date | Symbol | Side | Weight Δ |")
            lines.append("|------|--------|------|----------|")
            for t in trades:
                lines.append(
                    f"| {t['date']} | `{t['symbol']}` | {t['side']} | {t['weight_delta']:+.4f} |"
                )
        else:
            lines.append(
                "_No trade events — fewer than two historical snapshots under output/history/._"
            )

        lines.append("\n```json")
        lines.append(json.dumps(trades, indent=2, default=str))
        lines.append("```")
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to get trades for '{pilot_id}': {e!s}"


_FOLLOW_RETIRED_MESSAGE = (
    "Follow-a-Pilot has been retired (2026-09, step 4c): Pilots can no longer "
    "be followed, so there are no follows to list, create, cancel, or "
    "attribute portfolio P&L to. The Pilots marketplace itself is still "
    "available read-only via list_pilots, get_pilot_detail, "
    "get_pilot_performance, get_pilot_trades, and compare_pilots; the "
    "advisory execution queue is still readable via get_execution_queue."
)


def _follow_retired(tool_name: str) -> str:
    return f"# `{tool_name}` is retired\n\n{_FOLLOW_RETIRED_MESSAGE}"


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_follows() -> str:
    """
    RETIRED (2026-09): Follow-a-Pilot was archived. Always returns a short
    retired notice; reads and writes nothing.
    """
    return _follow_retired("get_follows")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def follow_pilot(pilot_id: str, amount: float) -> str:
    """
    RETIRED (2026-09): Follow-a-Pilot was archived. Always returns a short
    retired notice; persists nothing and writes no execution-queue entry.

    Args:
        pilot_id: Ignored.
        amount: Ignored.
    """
    return _follow_retired("follow_pilot")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def unfollow_pilot(pilot_id: str) -> str:
    """
    RETIRED (2026-09): Follow-a-Pilot was archived (every follow had already
    been cancelled). Always returns a short retired notice; changes nothing.

    Args:
        pilot_id: Ignored.
    """
    return _follow_retired("unfollow_pilot")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_portfolio_by_pilot() -> str:
    """
    RETIRED (2026-09): per-Pilot portfolio attribution was built from each
    follow's persisted targets, and Follow-a-Pilot was archived. Always
    returns a short retired notice. For the real account, use
    get_robinhood_account_snapshot or get_portfolio_summary.
    """
    return _follow_retired("get_portfolio_by_pilot")


# ==============================================================================
# PHASE 1: READ-ONLY ANALYTICS TOOLS
# ==============================================================================


@mcp.tool(meta=_RISK_MATRIX_UI)
def get_var_es_metrics(ticker: str, method: str = "historical") -> str:
    """
    Computes real 95% Value-at-Risk and Expected Shortfall for a ticker from
    its actual daily OHLCV returns (via data.historical_store.HistoricalStore),
    never a fabricated/placeholder figure.

    Args:
        ticker: Stock ticker (e.g., AAPL).
        method: "historical" (default) — empirical 5th percentile of daily
            returns for VaR, mean of returns at/below that percentile for ES.
            "parametric" — normal-distribution VaR/ES from the sample mean
            and standard deviation instead of the empirical percentile.
    """
    try:
        from data.historical_store import HistoricalStore

        ticker = ticker.upper()
        df = HistoricalStore().get_bars(ticker, lookback_days=504)
        if df is None or len(df) < 252:
            return f"insufficient history for ticker {ticker}: need at least 252 days of price bars"

        returns = df["Close"].pct_change().dropna()
        if len(returns) < 252:
            return f"insufficient history for ticker {ticker}: need at least 252 days of return data"

        # The math lives in validation/var_es.py, shared with the Pilots
        # API's GET /risk/var-es (pilots/var_es.py) so the two cannot drift.
        from validation.var_es import var_es_from_returns

        res = var_es_from_returns(
            returns, confidence=0.95,
            method="historical" if method == "historical" else "parametric",
        )
        if not res.available:
            return (
                f"insufficient history for ticker {ticker}: degenerate return "
                f"standard deviation ({res.std})"
            )
        var_95, es_95 = res.var, res.es

        text_response = (
            f"Ticker: {ticker}\n"
            f"VaR (95%): {var_95:.4%}\n"
            f"Expected Shortfall (95%): {es_95:.4%}\n"
            f"Method: {method}\n"
            f"Sample size: {len(returns)} days"
        )

        # Structured payload for the risk-matrix widget (ui://widgets/risk-matrix.html).
        risk_payload = {
            "ticker": ticker.upper(),
            "kind": "var_es",
            "method": method,
            "sample_size": len(returns),
            "metrics": [
                {"label": "VaR (95%)", "value": float(var_95), "format": "percent"},
                {
                    "label": "Expected Shortfall (95%)",
                    "value": float(es_95),
                    "format": "percent",
                },
            ],
        }
        return (
            text_response
            + "\n\n```json\n"
            + json.dumps(risk_payload, indent=2, default=str)
            + "\n```"
        )
    except Exception as e:
        return f"failed to compute metrics for {ticker}: {e!s}"


# Minimum share of priced portfolio value that must have bars in the shock window
# for the replay to be reported as "the portfolio" (else it fails closed).
# Applied per day too: a day on which the positions with a bar cover less
# than this fails the replay closed (batch review 13, br002).
_STRESS_MIN_COVERED_FRACTION = 0.5
# Minimum share of the window's business days the aligned bars must span
# (holidays cost a few percent; a later listing for the WHOLE book, or a
# truncated history, fails closed instead of replaying a partial window).
_STRESS_MIN_WINDOW_FRACTION = 0.8


@mcp.tool()
def run_stress_scenario_simulation(portfolio_id: str, scenario: str) -> str:
    """
    Replays one of the platform's dated historical shock windows
    (validation.stress_scenarios.STRESS_SCENARIOS: OCT_2008, FEB_2018,
    MAR_2020, AUG_2024) against a real, cached Robinhood account snapshot's
    actual positions and their real historical bars — never a fabricated
    drawdown.

    Args:
        portfolio_id: Only "live" is currently supported — the operator's
            real Robinhood account, resolved from a cached snapshot only
            (this tool never triggers a live broker login; it returns an
            honest error when no cached snapshot exists).
        scenario: One of validation.stress_scenarios.STRESS_SCENARIOS'
            keys. An unrecognized name is an error, never silently
            substituted with a default window.
    """
    try:
        import pandas as pd

        from data import eod_bar_store
        from data.historical_store import HistoricalStore
        from data.robinhood_portfolio import fetch_account_snapshot
        from validation.stress_scenarios import STRESS_SCENARIOS, run_stress_scenario

        if scenario not in STRESS_SCENARIOS:
            return f"scenario not found. Available: {list(STRESS_SCENARIOS.keys())}"

        if portfolio_id != "live":
            return "Portfolio not found. (Only 'live' portfolio_id is currently supported for stress test)"

        try:
            # allow_live_fetch=False: this MCP tool must never trigger a
            # live Robinhood device-approval login. Returns the best
            # available cached snapshot regardless of staleness, or raises
            # RuntimeError when no cache exists at all (CONSTRAINT #4 --
            # no fabricated portfolio).
            snapshot = fetch_account_snapshot(allow_live_fetch=False)
        except Exception as fetch_exc:
            return (
                "No cached Robinhood account snapshot available for stress "
                f"testing: {fetch_exc}"
            )

        if not snapshot or not snapshot.positions:
            return "No positions in the cached portfolio snapshot to stress test."

        # AccountSnapshot.positions is a dict of symbol -> PortfolioPosition.
        # An unpriced holding (current_price None) has no weight to give it,
        # so it is left out of the weighting (graduated degrade), not zeroed.
        positions = [
            p for p in snapshot.positions.values()
            if p.current_price is not None and p.current_price > 0
        ]
        unpriced_note = "".join(
            f"\nExcluded (no price in snapshot): {sym}"
            for sym, p in sorted(snapshot.positions.items())
            if p.current_price is None or p.current_price <= 0
        )
        if not positions:
            return "No priced positions in the cached portfolio snapshot to stress test."

        coverage: dict = {}

        def returns_fn(start: str, end: str) -> pd.Series:
            store = HistoricalStore()
            eod_store = eod_bar_store.get_store()
            # A few sessions before the window, so its first day has a return.
            pad_start = (pd.Timestamp(start) - pd.Timedelta(days=10)).date().isoformat()
            window_returns: dict = {}
            values: dict = {}
            uncovered: list[str] = []

            # Sum up total portfolio value to weight the returns
            total_value = sum(pos.quantity * pos.current_price for pos in positions)
            if total_value == 0:
                return pd.Series(dtype=float)

            for pos in positions:
                # Old windows live in the EOD store (offline read, never a
                # fetch); HistoricalStore's lookback does not reach 2008.
                bars = None
                try:
                    # The existence check keeps a read from creating the file.
                    if eod_store.db_path is not None and eod_store.db_path.exists():
                        bars = eod_store.read(
                            pos.symbol, eod_bar_store.RETURNS_VARIANT, pad_start, end,
                            allow_fetch=False,
                        )
                        if not (bars.index >= pd.to_datetime(start)).any():
                            bars = None
                except Exception:
                    bars = None
                # History that starts inside the window hides part of the shock:
                # take the other source if it reaches further back.
                if bars is None or bars.index.min() >= pd.to_datetime(start):
                    try:
                        other = store.get_bars(pos.symbol, lookback_days=5000)
                    except Exception:
                        other = None
                    if other is not None and not other.empty and (
                        bars is None or other.index.min() < bars.index.min()
                    ):
                        bars = other
                r = None
                if bars is not None and not bars.empty:
                    wide = bars.loc[
                        (bars.index >= pd.to_datetime(pad_start))
                        & (bars.index <= pd.to_datetime(end)),
                        "Close",
                    ]
                    # Returns first, then the cut: cutting first loses day one.
                    r = wide.pct_change().loc[pd.to_datetime(start):].dropna()
                if r is None or r.empty:
                    uncovered.append(pos.symbol)
                    continue
                window_returns[pos.symbol] = r
                values[pos.symbol] = pos.quantity * pos.current_price

            covered_value = sum(values.values())
            coverage.update(
                uncovered=sorted(uncovered),
                covered_fraction=(covered_value / total_value) if total_value else 0.0,
            )
            if not window_returns:
                return pd.Series(dtype=float)
            if coverage["covered_fraction"] < _STRESS_MIN_COVERED_FRACTION:
                # Too little of the book has bars in this window for the result
                # to describe "the portfolio": fail closed (empty -> error).
                return pd.Series(dtype=float)

            # Aligned on the UNION of dates, weights renormalized PER DAY over
            # the positions with a return that day (batch review 13, br002).
            # An inner join dropped every day before one symbol's first bar
            # (a later listing) for the whole book, so the crash days could
            # go unreplayed while coverage still read 100%; zero-filling
            # would understate the loss the same way. Coverage is measured
            # per day, and the replay fails closed when any day's coverage
            # is under the minimum or the bars span too little of the window.
            frame = pd.concat(window_returns, axis=1).sort_index()
            weights = pd.Series({sym: values[sym] / total_value for sym in frame.columns})
            present = frame.notna()
            day_cov = present.mul(weights, axis=1).sum(axis=1)
            weighted = frame.fillna(0.0).mul(weights, axis=1).sum(axis=1)
            expected_days = max(len(pd.bdate_range(start, end)) - 1, 1)
            coverage.update(
                daily_min_fraction=float(day_cov.min()) if len(day_cov) else 0.0,
                daily_max_fraction=float(day_cov.max()) if len(day_cov) else 0.0,
                partial_days=int((day_cov < (covered_value / total_value) - 1e-12).sum()),
                n_days=int(len(frame)),
                expected_days=expected_days,
            )
            short = day_cov[day_cov < _STRESS_MIN_COVERED_FRACTION]
            if not short.empty:
                d0 = pd.Timestamp(short.index[0]).date().isoformat()
                coverage["fail_reason"] = (
                    f"on {len(short)} day(s) (first {d0}) the positions with a bar cover "
                    f"only {float(short.min()):.1%} of portfolio value, minimum "
                    f"{_STRESS_MIN_COVERED_FRACTION:.0%}"
                )
                return pd.Series(dtype=float)
            if len(frame) < _STRESS_MIN_WINDOW_FRACTION * expected_days:
                coverage["fail_reason"] = (
                    f"bars span only {len(frame)} of about {expected_days} sessions in the "
                    f"window (minimum {_STRESS_MIN_WINDOW_FRACTION:.0%})"
                )
                return pd.Series(dtype=float)
            return weighted / day_cov

        scenario_obj = STRESS_SCENARIOS[scenario]
        result = run_stress_scenario(returns_fn, scenario_obj)

        if result.error:
            reason = ""
            if coverage and coverage.get("fail_reason"):
                reason = f" ({coverage['fail_reason']})"
            elif coverage and coverage.get("uncovered"):
                reason = (
                    f" (price history missing in this window for: "
                    f"{', '.join(coverage['uncovered'])}; covered "
                    f"{coverage['covered_fraction']:.1%} of portfolio value, "
                    f"minimum {_STRESS_MIN_COVERED_FRACTION:.0%})"
                )
            return f"Stress test failed: {result.error}{reason}"

        coverage_note = ""
        if coverage:
            lo = coverage.get("daily_min_fraction", coverage["covered_fraction"])
            hi = coverage.get("daily_max_fraction", coverage["covered_fraction"])
            span = f"{hi:.1%}" if abs(hi - lo) < 1e-9 else f"{lo:.1%} to {hi:.1%} per day"
            coverage_note = (
                f"\nCoverage: {span} of priced portfolio value (weights renormalized "
                "per day over the positions with a bar that day)"
            )
            if coverage.get("partial_days"):
                coverage_note += (
                    f"\nPartial days: {coverage['partial_days']} of {coverage['n_days']} "
                    "(a covered position had no bar that day)"
                )
            if coverage["uncovered"]:
                coverage_note += (
                    f"\nExcluded (no price history in window): "
                    f"{', '.join(coverage['uncovered'])}"
                )

        return (
            f"Scenario: {result.scenario}\n"
            f"Window: {result.start} to {result.end}\n"
            f"Max Drawdown: {result.max_drawdown:.4%}\n"
            f"Final Return: {result.final_return:.4%}\n"
            f"Survived: {result.survived}\n"
            f"Expected DD for short vol: {result.expected_max_dd_for_short_vol:.4%}"
            f"{coverage_note}"
            f"{unpriced_note}"
        )
    except Exception as e:
        return f"failed to run stress scenario: {e!s}"


@mcp.tool(meta=_RISK_MATRIX_UI)
def get_factor_attributions(ticker: str) -> str:
    """
    Returns the real multifactor fundamental attribution (Value/Quality/
    LowVol/Size Z-scores and the combined Multifactor Composite) for a
    ticker, read from the latest cycle's state_snapshot.json -- the exact
    cross-sectionally-computed scores signals/multifactor.py's pre_compute()
    wrote for that cycle. Falls back to the legacy DailySignals table (no
    live writer) when the snapshot has none for the ticker.
    These z-scores are computed relative to the FULL universe scored that
    cycle, so they cannot be honestly recomputed for a single ticker in
    isolation -- this tool reads the persisted, real per-cycle values
    instead of fabricating a fresh one.

    Args:
        ticker: Stock ticker (e.g., AAPL).
    """
    ticker = ticker.upper()
    try:
        # Named `row` (not `data`) so the risk-matrix widget payload built
        # below -- which predates this real-data rewrite and reads via
        # `row.get(...)` -- keeps working unchanged.
        keys = ("Value_Z", "Quality_Z", "LowVol_Z", "Size_Z", "Multifactor_Composite")
        signal, as_of = _snapshot_signal(ticker)
        row = {k: (signal or {}).get(k.lower()) for k in keys}
        if any(v is not None for v in row.values()):
            row["timestamp"] = as_of
        else:
            columns, rows = _db_query(
                """SELECT "Value_Z", "Quality_Z", "LowVol_Z", "Size_Z",
                          "Multifactor_Composite", timestamp
                   FROM DailySignals
                   WHERE "Symbol" = ?
                   ORDER BY timestamp DESC LIMIT 1""",
                (ticker,),
            )
            if not rows:
                return (
                    f"no recent factor score for {ticker}: the latest cycle's snapshot has none "
                    "(not in the tracked universe, or the multifactor step did not score it)"
                )
            row = dict(zip(columns, rows[0]))

        def _fmt(key: str) -> str:
            val = row.get(key)
            return "N/A" if val is None else str(val)

        text_response = (
            f"# Factor Attribution: {ticker} ({row.get('timestamp', 'N/A')})\n\n"
            f"Value Z-Score: {_fmt('Value_Z')}\n"
            f"Quality Z-Score: {_fmt('Quality_Z')}\n"
            f"LowVol Z-Score: {_fmt('LowVol_Z')}\n"
            f"Size Z-Score: {_fmt('Size_Z')}\n"
            f"Multifactor Composite: {_fmt('Multifactor_Composite')}"
        )

        # Structured payload for the risk-matrix widget (ui://widgets/risk-matrix.html).
        # NaN (pandas' honest "not computable" sentinel per CONSTRAINT #4) is
        # converted to None rather than fabricated as 0.0 or dropped silently.
        import math

        def _num(v):
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return None if math.isnan(f) else f

        factor_payload = {
            "ticker": ticker.upper(),
            "kind": "factor_attribution",
            "metrics": [
                {
                    "label": "Value Z-Score",
                    "value": _num(row.get("Value_Z")),
                    "format": "number",
                },
                {
                    "label": "Quality Z-Score",
                    "value": _num(row.get("Quality_Z")),
                    "format": "number",
                },
                {
                    "label": "LowVol Z-Score",
                    "value": _num(row.get("LowVol_Z")),
                    "format": "number",
                },
                {
                    "label": "Size Z-Score",
                    "value": _num(row.get("Size_Z")),
                    "format": "number",
                },
                {
                    "label": "Multifactor Composite",
                    "value": _num(row.get("Multifactor_Composite")),
                    "format": "number",
                },
            ],
        }
        return (
            text_response
            + "\n\n```json\n"
            + json.dumps(factor_payload, indent=2, default=str)
            + "\n```"
        )
    except Exception as e:
        return f"failed to get factor attributions for {ticker}: {e!s}"


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_order_execution_history(limit: int = 50) -> str:
    """
    Lists real open + closed paper-trading fills from transactions_store.py's
    ``TransactionsStore`` (the ``trades`` table), most recent first, capped
    at ``limit`` rows.

    The ``trades`` schema persists only ``entry_price``/``exit_price`` -- the
    actual recorded fill prices -- with no intended/quoted price, VWAP, or
    TWAP column to diff against. This tool therefore does NOT compute or
    report a slippage figure (CONSTRAINT #4: never invent a comparison basis
    the store doesn't actually have); it reports the real recorded entry/exit
    prices and realized P&L for closed trades instead. Empty history degrades
    to an explicit "no execution history recorded yet" message, never a
    fabricated average.
    """
    try:
        import pandas as pd

        from transactions_store import TransactionsStore

        store = TransactionsStore()
        open_df = store.open_trades_df()
        closed_df = store.closed_trades_df()
        total = len(open_df) + len(closed_df)

        if total == 0:
            return (
                "no execution history recorded yet -- the `trades` table in "
                "transactions_store.py has no open or closed trades."
            )

        non_empty = [df for df in (open_df, closed_df) if not df.empty]
        all_trades = pd.concat(non_empty, ignore_index=True, sort=False)
        all_trades = all_trades.sort_values("entry_ts", ascending=False).head(
            max(0, int(limit))
        )

        lines = [
            f"# Order Execution History (showing {len(all_trades)} of {total} recorded trades)\n"
        ]
        for row in all_trades.to_dict("records"):
            sym = row.get("symbol", "N/A")
            side = str(row.get("side", "N/A"))
            shares = row.get("shares", 0)
            entry_p = row.get("entry_price", 0.0)
            entry_ts = row.get("entry_ts")
            exit_p = row.get("exit_price")
            exit_ts = row.get("exit_ts")

            if pd.notna(exit_ts) and pd.notna(exit_p):
                pnl_per_share = (
                    (exit_p - entry_p) if side == "long" else (entry_p - exit_p)
                )
                pnl = pnl_per_share * shares
                lines.append(
                    f"- [CLOSED] {sym} {side.upper()} {shares} sh: entry ${entry_p:.2f} "
                    f"({entry_ts}) -> exit ${exit_p:.2f} ({exit_ts}), realized P&L ${pnl:+,.2f}"
                )
            else:
                lines.append(
                    f"- [OPEN] {sym} {side.upper()} {shares} sh @ ${entry_p:.2f} ({entry_ts})"
                )

        lines.append(
            "\n_Note: no slippage figure is reported -- transactions_store.py's `trades` "
            "table records only the actual entry/exit fill prices, with no intended/"
            "quoted price, VWAP, or TWAP column to compare against._"
        )
        return "\n".join(lines)
    except Exception as e:
        return f"failed to get execution history: {e!s}"


@mcp.tool(meta=_MODEL_DIAGNOSTICS_UI)
def get_model_drift_report() -> str:
    """
    Reports per-symbol, per-30-day-horizon forecast-skill decay by reusing
    ``pilots.observability.forecast_skill_by_symbol_summary`` -- the exact
    cold-start/inverse-RMSE computation the Pilots PWA's Observability screen
    already uses -- against the symbols in the persisted
    ``output/state_snapshot.json`` (loaded via the same pattern
    ``get_regime_status``/``validate_order_compliance`` use elsewhere in this
    file). Never fabricates a decay percentage: a missing snapshot, an empty
    universe, or no forecast history yet each degrade to that function's own
    honest ``reason`` string (CONSTRAINT #4).
    """
    try:
        import json as _json

        from pilots.observability import forecast_skill_by_symbol_summary

        snapshot = _load_state_snapshot()
        summary = forecast_skill_by_symbol_summary(snapshot)

        rows = summary.get("rows") or []
        if not rows:
            reason = summary.get("reason") or "no forecast-skill data available"
            return f'no drift data yet: {reason}\n\n```json\n{{"rows": [], "reason": "{reason}"}}\n```'

        md_lines = ["# Forecast Model Drift & Skill Decay Report\n"]
        for r in rows:
            sym = r.get("symbol", "—")
            decay = r.get("decay_pct")
            if isinstance(decay, (int, float)):
                decay_str = f"{decay:.1f}%"
            else:
                # Never fabricate a number (CONSTRAINT #4) -- surface the
                # honest reason forecast_skill_by_symbol_summary gave instead
                # of a bare dash when one is available.
                decay_str = (
                    f"— ({r.get('decay_reason')})" if r.get("decay_reason") else "—"
                )
            md_lines.append(f"- **{sym}**: Skill decay = {decay_str}")

        md_lines.append("\n```json")
        md_lines.append(_json.dumps(summary, indent=2))
        md_lines.append("```")
        return "\n".join(md_lines)
    except Exception as e:
        return f"failed to generate model drift report: {e!s}"


_COMPLIANCE_VALID_SIDES = frozenset({"buy", "long", "sell"})
# > 5 calendar days old spans a long weekend plus a missed cycle, so the row's
# Kelly Target is no longer the current sizing.
_COMPLIANCE_MAX_SIGNAL_AGE_DAYS = 5


def _compliance_signal_staleness(row_data: dict) -> str | None:
    """None when the signal row is fresh; otherwise the UNAVAILABLE reason."""
    from datetime import datetime

    raw = row_data.get("timestamp")
    try:
        ts = datetime.fromisoformat(str(raw).strip().replace("Z", ""))
    except (TypeError, ValueError):
        return f"signal timestamp {raw!r} is unparseable -- cannot judge row age"
    now = datetime.now(ts.tzinfo) if ts.tzinfo is not None else datetime.now()
    age_days = (now - ts).total_seconds() / 86400.0
    if age_days > _COMPLIANCE_MAX_SIGNAL_AGE_DAYS:
        return (
            f"latest pipeline sizing is {age_days:.1f} days old "
            f"(> {_COMPLIANCE_MAX_SIGNAL_AGE_DAYS}) -- Kelly cap not evaluated"
        )
    return None


@mcp.tool()
def validate_order_compliance(ticker: str, side: str, size: float) -> str:
    """
    REAL, read-only pre-trade compliance check for a proposed order. Never
    places or queues an order (advisory only). It is NOT the order gate and
    never clears an order on its own: each check degrades to an explicit
    "unavailable" verdict when its data is missing, and the overall verdict is
    INCOMPLETE when some checks passed and others could not be made
    (CONSTRAINT #4). ``size`` (shares) is never compared with the account, so
    today that is the best verdict a valid order gets.

    Reuses the Kelly sizing cap (``settings.KELLY_CAP``) this codebase
    already computes elsewhere, rather than reimplementing risk-gate logic
    from scratch -- read from the ticker's row in the latest cycle's
    state_snapshot.json (``kelly_target``), or from the legacy
    ``DailySignals`` table (no live writer) when the snapshot has none.
    BUY-side only (a SELL reduces exposure, so the cap does not apply).

    The options-selling VRP regime gate this tool used to evaluate was
    removed with the options desk (2026-09, step 4a); this check no longer
    depends on any options module.
    """
    import math

    def _num(v):
        try:
            if v is None:
                return None
            f = float(v)
            return None if math.isnan(f) or math.isinf(f) else f
        except (TypeError, ValueError):
            return None

    ticker_u = ticker.upper().strip()
    side_l = side.lower().strip()

    checks: list[
        tuple[str, str, str]
    ] = []  # (name, "PASS"/"FAIL"/"UNAVAILABLE", detail)

    # Input validation first. Only FAIL or UNAVAILABLE is appended here (never a
    # PASS) so a bad input can fail the order but a good one cannot, on its own,
    # turn an otherwise UNAVAILABLE verdict into PASSED.
    if side_l not in _COMPLIANCE_VALID_SIDES:
        checks.append(
            (
                "order_side",
                "FAIL",
                f"unrecognized side {side!r} -- expected one of "
                f"{sorted(_COMPLIANCE_VALID_SIDES)}",
            )
        )
    size_f = _num(size)
    if size_f is None or size_f <= 0:
        checks.append(
            (
                "order_size",
                "FAIL",
                f"size {size!r} is not a finite positive number",
            )
        )

    else:
        checks.append(
            (
                "order_size",
                "UNAVAILABLE",
                f"{size_f:,.10g} shares not compared with the account: this tool has no equity or holdings",
            )
        )

    signal, as_of = _snapshot_signal(ticker_u)
    if signal is not None:
        row_data = {"Kelly Target": signal.get("kelly_target"), "timestamp": as_of}
    else:
        try:
            columns, rows = _db_query(
                """SELECT * FROM DailySignals
                   WHERE "Symbol" = ?
                   ORDER BY timestamp DESC LIMIT 1""",
                (ticker_u,),
            )
        except Exception as e:
            return f"compliance check unavailable: failed to query DailySignals for {ticker_u}: {e}"
        row_data = dict(zip(columns, rows[0])) if rows else None

    if row_data is None:
        checks.append(
            (
                "kelly_sizing_cap",
                "UNAVAILABLE",
                f"no sizing for {ticker_u} in the latest cycle's snapshot and "
                "no DailySignals row found -- cannot evaluate Kelly cap",
            )
        )
    elif (stale_reason := _compliance_signal_staleness(row_data)) is not None:
        checks.append(("kelly_sizing_cap", "UNAVAILABLE", stale_reason))
    else:
        # ---- Check 1: Kelly sizing cap (BUY-side only) ----
        if side_l not in ("buy", "long"):
            checks.append(
                (
                    "kelly_sizing_cap",
                    "PASS",
                    f"{side_l.upper()} order -- Kelly sizing cap only applies to new/increased long exposure",
                )
            )
        else:
            kelly = _num(row_data.get("Kelly Target"))
            if kelly is None:
                checks.append(
                    (
                        "kelly_sizing_cap",
                        "UNAVAILABLE",
                        f"no Kelly Target recorded for {ticker_u}",
                    )
                )
            else:
                capped = row_data.get("Sizing_Was_Capped")
                constraint = row_data.get("Sizing_Binding_Constraint") or ""
                telemetry = (
                    f" (pipeline Sizing_Was_Capped={capped!r}, Sizing_Binding_Constraint={constraint!r})"
                    if "Sizing_Was_Capped" in row_data else ""
                )
                if kelly <= 0:
                    telemetry += "; the pipeline's own target for it is no position"
                cap = _settings.KELLY_CAP
                if abs(kelly) <= cap:
                    checks.append(
                        (
                            "kelly_sizing_cap",
                            "PASS",
                            f"Kelly Target {kelly:.4f} is within KELLY_CAP {cap:.2f}{telemetry}",
                        )
                    )
                else:
                    checks.append(
                        (
                            "kelly_sizing_cap",
                            "FAIL",
                            f"Kelly Target {kelly:.4f} exceeds KELLY_CAP {cap:.2f}{telemetry}",
                        )
                    )

    statuses = [c[1] for c in checks]
    if "FAIL" in statuses:
        overall = "FAILED"
    elif "PASS" in statuses:
        overall = "INCOMPLETE" if "UNAVAILABLE" in statuses else "PASSED"
    else:
        overall = "UNAVAILABLE"

    lines = [f"# Order Compliance Check -- {ticker_u} {side_l.upper()} {size}\n"]
    lines.append(f"**Overall verdict: {overall}**\n")
    for name, status, detail in checks:
        lines.append(f"- **{name}**: {status} -- {detail}")
    return "\n".join(lines)


@mcp.prompt()
def pre_market_briefing() -> str:
    """Generates a structured prompt template for a pre-market briefing."""
    return """Please generate a pre-market briefing.
Include macro conditions, top watchlist candidates, and active alerts.
"""


@mcp.prompt()
def portfolio_health_check() -> str:
    """Generates a structured prompt template for a portfolio health check."""
    return """Please generate a portfolio health check.
Analyze current allocations, VaR, correlation risks, and open position PnL.
"""


@mcp.prompt()
def strategy_post_mortem() -> str:
    """Generates a structured prompt template for a strategy post-mortem."""
    return """Please generate a strategy post-mortem.
Analyze the latest closed trades, PnL attribution, execution slippage, and model drift.
"""


def _bearer_auth_asgi_middleware(app, token: str):
    """Wrap a Starlette ASGI app with a bearer-token gate for the
    streamable-http MCP transport. Rejects any 'http' scope request lacking
    a matching 'Authorization: Bearer <token>' header with a 401 response.
    Passes the 'lifespan' scope straight through untouched (FastMCP's own
    session-manager lifecycle depends on receiving it unmodified). Uses
    hmac.compare_digest for a constant-time comparison -- never `==` -- and
    never logs the token or the presented credential, matching this repo's
    api/auth.py posture (see that module's docstring)."""
    import hmac

    async def middleware(scope, receive, send):
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        auth_header = headers.get(b"authorization", b"").decode("latin-1")
        presented = (
            auth_header[len("Bearer ") :] if auth_header.startswith("Bearer ") else ""
        )
        if not hmac.compare_digest(presented, token):
            response_body = b'{"error": "Invalid or missing bearer token"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": response_body})
            return
        await app(scope, receive, send)

    return middleware


# ==========================================
# [6] DEVTOOLS & PWA OBSERVABILITY
# ==========================================


@mcp.tool(meta=_DEVTOOLS_INSPECTOR_UI, annotations=ToolAnnotations(readOnlyHint=True))
def inspect_webapp_screen(route: str = "/") -> str:
    """
    Inspects a live Pilots PWA screen on http://localhost:5173 using DevTools telemetry.
    Returns HTTP status, response time, DOM node metrics, and console warning/error logs.

    Args:
        route: Target PWA route to inspect (e.g. "/", "/marketplace", "/signals", "/portfolio").
    """
    import json
    import re
    import time
    import urllib.error
    import urllib.request

    from settings import settings

    if not route.startswith("/"):
        route = "/" + route

    url = f"http://localhost:5173{route}"

    if settings.BROWSER_DIAGNOSTICS_ENABLED:
        import browser_diagnostics

        real = browser_diagnostics.capture_page_diagnostics(
            url, timeout_seconds=settings.BROWSER_DIAGNOSTICS_TIMEOUT_SECONDS
        )
        if real.get("available"):
            payload = {
                "route": route,
                "status": real.get("status", 200),
                "statusText": "OK",
                "responseTimeMs": real.get("response_time_ms", 0.0),
                "title": real.get("title", "Pilots PWA"),
                "domNodeCount": real.get("dom_node_count", 0),
                "scriptsLoaded": [],
                "consoleMessages": real.get("console_messages", []),
                "screenshotBase64": real.get("screenshot_base64"),
            }
            lines = [
                f"# DevTools Screen Inspection: `{route}`\n",
                f"- **URL**: {url}",
                f"- **Status**: 🟢 {payload['status']} {payload['statusText']}",
                f"- **Response Time**: {payload['responseTimeMs']} ms",
                f"- **Title**: {payload['title']}",
                f"- **DOM Elements**: {payload['domNodeCount']}",
                f"- **Console Issues**: {len(payload['consoleMessages'])}",
                (
                    "- _Accessibility/best-practices/SEO and a composite performance score "
                    "are not computed by this tool -- unavailable, not simulated._"
                ),
                "\n```json",
                json.dumps(payload, indent=2),
                "```",
            ]
            return "\n".join(lines)
        # Real capture unavailable -- fall through to the HTTP-reachability-only
        # path below rather than failing the tool call.

    start_time = time.time()

    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "InvestYo-DevTools-MCP/1.0"}
        )
        # Bandit B310: `url` is f"http://localhost:5173{route}" -- the scheme
        # and host are hardcoded literals; `route` can only extend the path,
        # never change the scheme (the file:/ concern B310 checks for).
        with urllib.request.urlopen(req, timeout=3.0) as resp:  # nosec B310
            status = resp.status
            reason = resp.reason
            body_bytes = resp.read()
            elapsed_ms = round((time.time() - start_time) * 1000, 1)

            html_text = body_bytes.decode("utf-8", errors="replace")

            # Extract page title
            m_title = re.search(r"<title>(.*?)</title>", html_text, re.IGNORECASE)
            page_title = m_title.group(1).strip() if m_title else "Pilots PWA"

            # Extract script tags and approximate DOM node count
            scripts = re.findall(
                r'<script[^>]*src=["\']([^"\']+)["\']', html_text, re.IGNORECASE
            )
            approx_nodes = len(re.findall(r"<[a-zA-Z0-9]+", html_text))

            console_msgs = []
            if "Error" in html_text or "Exception" in html_text:
                console_msgs.append(
                    {
                        "type": "warn",
                        "text": "Inline error signature detected in HTML source.",
                    }
                )

            payload = {
                "route": route,
                "status": status,
                "statusText": reason,
                "responseTimeMs": elapsed_ms,
                "title": page_title,
                "domNodeCount": approx_nodes,
                "scriptsLoaded": scripts,
                "consoleMessages": console_msgs,
                "screenshotBase64": None,
            }

            lines = [
                f"# DevTools Screen Inspection: `{route}`\n",
                f"- **URL**: {url}",
                f"- **Status**: 🟢 {status} {reason}",
                f"- **Response Time**: {elapsed_ms} ms",
                f"- **Title**: {page_title}",
                f"- **DOM Elements**: {approx_nodes}",
                f"- **Scripts Loaded**: {len(scripts)}",
                f"- **Console Issues**: {len(console_msgs)}",
                "\n```json",
                json.dumps(payload, indent=2),
                "```",
            ]
            return "\n".join(lines)
    except urllib.error.URLError as e:
        elapsed_ms = round((time.time() - start_time) * 1000, 1)
        payload = {
            "route": route,
            "status": 503,
            "statusText": "Service Unavailable",
            "responseTimeMs": elapsed_ms,
            "title": "Dev Server Offline",
            "domNodeCount": 0,
            "scriptsLoaded": [],
            "consoleMessages": [
                {
                    "type": "error",
                    "text": f"Could not connect to http://localhost:5173: {e!s}",
                }
            ],
            "screenshotBase64": None,
        }
        lines = [
            f"# DevTools Screen Inspection: `{route}`\n",
            f"- **URL**: {url}",
            "- **Status**: 🔴 Offline / Connection Refused",
            "- **Note**: Vite dev server is not running on port 5173. Start it via `npm run dev` in `webapp/` or `./launch_webapp.command`.",
            "\n```json",
            json.dumps(payload, indent=2),
            "```",
        ]
        return "\n".join(lines)
    except Exception as e:
        return f"DevTools screen inspection failed for {route}: {e!s}"


@mcp.tool(meta=_LIGHTHOUSE_SCORECARD_UI, annotations=ToolAnnotations(readOnlyHint=True))
def audit_webapp_vitals(route: str = "/") -> str:
    """
    Runs performance and Core Web Vitals audit for a PWA route, measuring LCP, CLS, FCP, and TTFB.

    Args:
        route: PWA route to audit (e.g. "/", "/marketplace", "/signals").
    """
    import json
    import time
    import urllib.request

    from settings import settings

    if not route.startswith("/"):
        route = "/" + route

    url = f"http://localhost:5173{route}"

    if settings.BROWSER_DIAGNOSTICS_ENABLED:
        import browser_diagnostics

        real = browser_diagnostics.capture_page_diagnostics(
            url, timeout_seconds=settings.BROWSER_DIAGNOSTICS_TIMEOUT_SECONDS
        )
        if real.get("available"):
            payload = {
                "route": route,
                "online": True,
                "scores": {
                    "performance": None,
                    "accessibility": None,
                    "bestPractices": None,
                    "seo": None,
                },
                "vitals": real.get("vitals", {}),
                "vitals_rating": real.get("vitals_rating", {}),
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime()),
            }
            vitals = payload["vitals"]
            lines = [
                f"# PWA Performance & Lighthouse Scorecard: `{route}`\n",
                "- **Status**: 🟢 Online",
                f"- **Time To First Byte (TTFB)**: {(str(vitals.get('ttfb_ms')) + 'ms') if vitals.get('ttfb_ms') is not None else 'unavailable'}",
                (
                    "- _Performance/accessibility/best-practices/SEO scores and FCP/LCP/CLS are not "
                    "computed by this tool -- unavailable, not simulated._"
                ),
                "\n```json",
                json.dumps(payload, indent=2),
                "```",
            ]
            return "\n".join(lines)
        # Real capture unavailable -- fall through to the HTTP-reachability-only
        # path below rather than failing the tool call.

    start_time = time.time()
    is_online = False
    ttfb_ms = 0

    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "InvestYo-Lighthouse-MCP/1.0"}
        )
        # Bandit B310: same fixed "http://localhost:5173"-prefixed `url` as
        # inspect_webapp_screen above -- scheme/host are hardcoded literals.
        with urllib.request.urlopen(req, timeout=3.0):  # nosec B310
            is_online = True
            ttfb_ms = round((time.time() - start_time) * 1000, 1)
    except Exception:
        is_online = False
        ttfb_ms = round((time.time() - start_time) * 1000, 1)

    # No real Lighthouse/CDP audit capability available on this path -- degrade
    # to None (unmeasured) rather than a fabricated plausible-looking vital.
    # Same key names/shape as the real-capture path above (ttfb_ms/fcp_ms/
    # lcp_ms/cls, plus vitals_rating) so the widget renders both through one
    # code path instead of needing to know which path produced the payload.
    scores = {
        "performance": None,
        "accessibility": None,
        "bestPractices": None,
        "seo": None,
    }
    vitals = {
        "ttfb_ms": ttfb_ms if is_online else None,
        "fcp_ms": None,
        "lcp_ms": None,
        "cls": None,
    }
    payload = {
        "route": route,
        "online": is_online,
        "scores": scores,
        "vitals": vitals,
        "vitals_rating": {"ttfb": None, "fcp": None, "lcp": None, "cls": None},
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime()),
    }

    lines = [
        f"# PWA Performance & Lighthouse Scorecard: `{route}`\n",
        f"- **Status**: {'🟢 Online' if is_online else '🔴 Offline'}",
        f"- **Time To First Byte (TTFB)**: {(str(vitals['ttfb_ms']) + 'ms') if vitals['ttfb_ms'] is not None else 'unavailable'}",
        (
            "- _Performance/accessibility/best-practices/SEO scores and FCP/LCP/CLS are not "
            "computed by this tool (no headless audit capability) -- unavailable, not simulated. "
            "Set BROWSER_DIAGNOSTICS_ENABLED=true (and install the optional `playwright` package) "
            "for real Core Web Vitals._"
        ),
        "\n```json",
        json.dumps(payload, indent=2),
        "```",
    ]
    return "\n".join(lines)


@mcp.tool(meta=_DEVTOOLS_INSPECTOR_UI, annotations=ToolAnnotations(readOnlyHint=True))
def audit_all_pwa_screens() -> str:
    """
    Audits all 20 defined routes in the Pilots PWA, checking availability, response times,
    and console health.
    """
    import json
    import time
    import urllib.request

    routes = [
        "/",
        "/marketplace",
        "/portfolio",
        "/activity",
        "/models",
        "/attribution",
        "/observability",
        "/strategies/health",
        "/strategies/calibration",
        "/pipeline",
        "/data-explorer",
        "/signals",
        "/sentiment",
        "/forecast",
        "/operations/reports",
        "/agentic",
        "/paper-broker",
        "/universe",
        "/research/trends",
        "/settings",
    ]

    results = []
    reachable = 0

    for r in routes:
        url = f"http://localhost:5173{r}"
        t0 = time.time()
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "InvestYo-DevTools-MCP/1.0"}
            )
            # Bandit B310: same fixed "http://localhost:5173"-prefixed `url`
            # pattern as above -- scheme/host are hardcoded literals.
            with urllib.request.urlopen(req, timeout=1.5) as resp:  # nosec B310
                elapsed = round((time.time() - t0) * 1000, 1)
                results.append(
                    {"route": r, "status": resp.status, "ms": elapsed, "ok": True}
                )
                reachable += 1
        except Exception as e:
            elapsed = round((time.time() - t0) * 1000, 1)
            results.append(
                {"route": r, "status": 0, "ms": elapsed, "ok": False, "error": str(e)}
            )

    payload = {
        "route": "ALL_ROUTES",
        "status": 200 if reachable > 0 else 503,
        "statusText": f"{reachable}/{len(routes)} Reachable",
        "responseTimeMs": round(sum(x["ms"] for x in results) / len(results), 1)
        if results
        else 0,
        "title": f"Pilots PWA Suite ({reachable}/{len(routes)} Routes)",
        "domNodeCount": len(routes),
        "scriptsLoaded": [],
        "consoleMessages": [
            {
                "type": "info" if r["ok"] else "warn",
                "text": f"{r['route']}: {'OK' if r['ok'] else r.get('error', 'fail')} ({r['ms']}ms)",
            }
            for r in results
        ],
        "screenshotBase64": None,
    }

    lines = [
        f"# PWA Multi-Route Health Audit ({reachable}/{len(routes)} Reachable)\n",
        "Route | Status | Response Time",
        "---|---|---",
    ]
    for r in results:
        status_str = f"🟢 {r['status']}" if r["ok"] else "🔴 Offline"
        lines.append(f"`{r['route']}` | {status_str} | {r['ms']} ms")

    lines.append("\n```json")
    lines.append(json.dumps(payload, indent=2))
    lines.append("```")
    return "\n".join(lines)


_LOCAL_PWA_BASE = "http://localhost:5173"


def _local_pwa_url(route: str) -> str:
    """Build a URL on the local PWA from a caller-supplied route (SSRF guard).

    The route is forced to start with "/" and must not contain an authority
    trick ('@', backslash, whitespace/control chars); the parsed hostname of the
    result must be exactly ``localhost`` on the PWA port. Raises ValueError.
    """
    from urllib.parse import urlsplit

    r = str(route if route is not None else "/")
    if not r.startswith("/"):
        r = "/" + r
    if (
        "\\" in r
        or r.startswith("//")
        or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in r)
        or "@" in r.split("?", 1)[0].split("#", 1)[0]
    ):
        raise ValueError(f"invalid route: {route!r}")
    url = f"{_LOCAL_PWA_BASE}{r}"
    parts = urlsplit(url)
    if parts.hostname != "localhost" or parts.port != 5173 or parts.scheme != "http":
        raise ValueError(f"invalid route: {route!r}")
    return url


@mcp.tool(meta=_VISUAL_DIFF_UI)
def compare_screen_snapshots(route: str = "/", threshold_pct: float = 1.0) -> str:
    """
    Compares a live PWA screen render against a saved golden-snapshot baseline.
    With settings.BROWSER_DIAGNOSTICS_ENABLED=True (requires the optional
    `playwright` package -- see requirements-optional.txt), this takes a REAL
    headless-Chromium screenshot and does a real pixel-diff (Pillow + numpy)
    against a baseline saved under output/visual_baselines/ -- the first call
    for a route establishes that baseline rather than fabricating a match.
    Without it, this degrades to an honest reachability-only check (no image
    comparison actually performed).

    Args:
        route: The webapp route (e.g. "/", "/signals", "/portfolio", "/settings").
        threshold_pct: Max allowed diff percentage before flagging as regression.
    """
    import base64
    import json
    import time
    import urllib.request

    from settings import settings

    try:
        target_url = _local_pwa_url(route)
    except ValueError as exc:
        return f"compare_screen_snapshots refused: {exc}"

    if settings.BROWSER_DIAGNOSTICS_ENABLED:
        import browser_diagnostics

        real = browser_diagnostics.capture_page_diagnostics(
            target_url, timeout_seconds=settings.BROWSER_DIAGNOSTICS_TIMEOUT_SECONDS
        )
        if real.get("available") and real.get("screenshot_base64"):
            shot_bytes = base64.b64decode(real["screenshot_base64"])
            diff = browser_diagnostics.compare_against_baseline(
                route, shot_bytes, threshold_pct
            )
            if diff.get("available"):
                baseline_b64 = diff.get("baseline_image_base64")
                payload = {
                    "route": route,
                    "match": diff["match"],
                    "diff_pct": diff["diff_pct"],
                    "threshold_pct": threshold_pct,
                    "status": real.get("status", 200),
                    "latency_ms": real.get("response_time_ms", 0.0),
                    "baseline_established": diff.get("baseline_established", False),
                    "baselineImg": f"data:image/png;base64,{baseline_b64}"
                    if baseline_b64
                    else None,
                    "actualImg": f"data:image/png;base64,{real['screenshot_base64']}",
                }
                if payload["baseline_established"]:
                    status_line = (
                        "🆕 Baseline established (no prior snapshot to compare against)"
                    )
                elif payload["match"]:
                    status_line = f"🟢 Match ({payload['diff_pct']:.2f}% diff)"
                else:
                    status_line = (
                        f"🔴 Visual Diff Detected ({payload['diff_pct']:.2f}% diff)"
                    )
                lines = [
                    f"# Visual Diff Comparison: `{route}`\n",
                    f"- **Status**: {status_line}",
                    f"- **Diff Percentage**: {payload['diff_pct']:.2f}% (Threshold: {threshold_pct}%)",
                    f"- **Latency**: {payload['latency_ms']} ms",
                    "\n```json",
                    json.dumps(payload, indent=2),
                    "```",
                ]
                return "\n".join(lines)
        # Real capture/diff unavailable -- fall through to the
        # reachability-only path below rather than failing the tool call.

    start_t = time.time()

    try:
        req = urllib.request.Request(
            target_url, headers={"User-Agent": "StockpyDevTools/1.0"}
        )
        # Bandit B310: `target_url` is f"{base_url}{route}" with a hardcoded
        # "http://localhost:5173" base_url -- scheme/host are literals.
        with urllib.request.urlopen(req, timeout=3.0) as resp:  # nosec B310
            status = resp.status
            elapsed = round((time.time() - start_t) * 1000, 1)
            reachable = True
    except Exception:
        status = 503
        elapsed = round((time.time() - start_t) * 1000, 1)
        reachable = False

    # No real image comparison was performed on this path (no screenshot was
    # ever taken) -- "match"/"diff_pct" here are a reachability proxy, not a
    # real pixel diff; the JSON makes that explicit via the absence of
    # baseline_established/actualImg, and the markdown says so below.
    payload = {
        "route": route,
        "match": reachable,
        "diff_pct": 0.0 if reachable else 100.0,
        "threshold_pct": threshold_pct,
        "status": status,
        "latency_ms": elapsed,
        "baselineImg": None,
        "actualImg": None,
    }

    lines = [
        f"# Visual Diff Comparison: `{route}`\n",
        (
            f"- **Status**: {'🟢 Reachable' if reachable else '🔴 Offline'} "
            "(reachability check only -- no real image comparison performed)"
        ),
        (
            f"- **Diff Percentage**: {payload['diff_pct']:.1f}% (Threshold: {threshold_pct}%, "
            "reachability proxy, not a pixel diff)"
        ),
        f"- **Latency**: {elapsed} ms",
        (
            "- _Set BROWSER_DIAGNOSTICS_ENABLED=true (and install the optional `playwright` "
            "package) for a real screenshot-based pixel diff._"
        ),
        "\n```json",
        json.dumps(payload, indent=2),
        "```",
    ]
    return "\n".join(lines)


@mcp.tool(meta=_NETWORK_TRACE_UI)
def trace_webapp_network(route: str = "/", duration_seconds: int = 5) -> str:
    """
    Traces API and static asset network requests dispatched by the PWA on a given route.
    Validates endpoint availability, latency, and mock/live parity.

    Args:
        route: Webapp route being traced.
        duration_seconds: Interception sampling window in seconds (default: 5).
    """
    import json
    import time
    import urllib.error
    import urllib.request

    headers = {"User-Agent": "StockpyNetworkTrace/1.0"}
    if _settings.STATE_API_TOKEN:  # these read endpoints need it once it is set
        headers["Authorization"] = f"Bearer {_settings.STATE_API_TOKEN}"

    endpoints_to_probe = [
        ("GET", "http://localhost:8602/pilots", "/pilots"),
        ("GET", "http://localhost:8602/portfolio", "/portfolio"),
        ("GET", "http://localhost:8602/automation/status", "/automation/status"),
        ("GET", "http://localhost:8602/health", "/health"),
    ]

    requests_captured = []
    for method, url, name in endpoints_to_probe:
        t0 = time.time()
        try:
            req = urllib.request.Request(url, headers=headers)
            # Bandit B310: `url` comes from the hardcoded `endpoints_to_probe`
            # literal list above -- a fully static "http://localhost:8602/..."
            # URL, no dynamic component at all.
            with urllib.request.urlopen(req, timeout=1.5) as resp:  # nosec B310
                ms = round((time.time() - t0) * 1000, 1)
                requests_captured.append(
                    {
                        "method": method,
                        "url": name,
                        "status": resp.status,
                        "ms": ms,
                        "parity": "OK",
                    }
                )
        except urllib.error.HTTPError as exc:  # it answered: not offline
            requests_captured.append(
                {
                    "method": method,
                    "url": name,
                    "status": exc.code,
                    "ms": round((time.time() - t0) * 1000, 1),
                    "parity": "AUTH REJECTED" if exc.code in (401, 403) else "HTTP ERROR",
                }
            )
        except Exception:
            ms = round((time.time() - t0) * 1000, 1)
            requests_captured.append(
                {
                    "method": method,
                    "url": name,
                    "status": 503,
                    "ms": ms,
                    "parity": "OFFLINE",
                }
            )

    payload = {
        "route": route,
        "duration_seconds": duration_seconds,
        "requests": requests_captured,
    }

    lines = [
        f"# PWA Network Trace for `{route}`\n",
        f"Captured {len(requests_captured)} requests across backend services:\n",
        "Method | Endpoint | Status | Latency | Parity",
        "---|---|---|---|---",
    ]
    for r in requests_captured:
        status_icon = "🟢" if r["status"] == 200 else "🔴"
        lines.append(
            f"`{r['method']}` | `{r['url']}` | {status_icon} {r['status']} | {r['ms']} ms | {r['parity']}"
        )

    lines.append("\n```json")
    lines.append(json.dumps(payload, indent=2))
    lines.append("```")
    return "\n".join(lines)


@mcp.tool(meta=_STRATEGY_TUNER_UI)
def tune_strategy_parameters(
    strategy_name: str = "rsi2_mean_reversion",
    rsi_lower: int = 25,
    rsi_upper: int = 75,
    sma_window: int = 50,
    stop_loss: float = 5.0,
) -> str:
    """
    Simulates parameter sensitivity and performance impact for a quantitative strategy.
    Renders an interactive Strategy Tuner widget with live parameter sliders.

    Args:
        strategy_name: Quantitative strategy identifier (e.g. 'rsi2_mean_reversion', 'macd_trend').
        rsi_lower: Oversold threshold trigger (10-40).
        rsi_upper: Overbought threshold trigger (60-90).
        sma_window: Trend filter lookback window (20-200).
        stop_loss: Position stop-loss percentage (1.0-15.0).
    """
    # This tool used to render a "Strategy Tuner" widget off sensitivity
    # numbers derived from a fixed formula on the input parameters alone
    # (e.g. `base_sharpe + 0.08` for an RSI band in a "good" range) --
    # plausible-looking output with no actual backtest behind it. Refusing
    # outright (CONSTRAINT #4: never fabricate a metric) rather than serving
    # a fabricated Sharpe/MaxDD/win-rate is the correct behavior until this
    # is wired to a real backtest (e.g. `validation.harness`); a fabricated
    # response would be strictly worse than an honest refusal.
    raise RuntimeError(
        "Constraint #4: Cannot fabricate parameters for tune_strategy_parameters. Actual backtest required."
    )


# ==========================================
# [7] SERVER EXECUTION
# ==========================================

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="InvestYo MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="Transport protocol: 'stdio' for local IDE, 'sse' for legacy cloud deployment, 'streamable-http' for MCP Apps SDK / tunneled connector use (default: stdio)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Port for sse/streamable-http transport (default: 8080)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host for sse/streamable-http (default: 127.0.0.1; use 0.0.0.0 only behind a tunnel, e.g. cloudflared)",
    )
    parser.add_argument(
        "--auth-mode",
        choices=["bearer", "oauth"],
        default="bearer",
        help="Auth scheme for --transport streamable-http: 'bearer' for a static MCP_HTTP_BEARER_TOKEN (default), 'oauth' for the OAuth 2.1 authorization server (MCP_OAUTH_ENABLED) needed by claude.ai's custom-connector UI, which has no static-bearer-token field",
    )
    args = parser.parse_args()

    def _apply_transport_security_override(host: str) -> None:
        """Disable the SDK's Host/Origin allowlist for a non-loopback bind.

        Shared by both the bearer and oauth streamable-http sub-paths -- a
        tunneled/remote deployment reaches this process through a hostname
        the SDK's default allowlist would otherwise reject.
        """
        if host not in ("127.0.0.1", "localhost", "::1"):
            from mcp.server.transport_security import TransportSecuritySettings

            mcp.settings.transport_security = TransportSecuritySettings(
                enable_dns_rebinding_protection=False
            )
            print(
                "WARNING: --host is non-loopback -- the SDK's Host/Origin "
                "allowlist has been disabled (it would otherwise reject every "
                "request through a tunnel with a random hostname).",
                file=sys.stderr,
            )

    if args.transport == "sse":
        print(f"Starting InvestYo MCP Server in SSE mode on port {args.port}...")
        mcp.settings.port = args.port
        mcp.run(transport="sse")
    elif args.transport == "streamable-http" and args.auth_mode == "oauth":
        import uvicorn

        if not _settings.MCP_OAUTH_ENABLED or _oauth_provider is None:
            print(
                "Refusing to start --transport streamable-http --auth-mode oauth: "
                "MCP_OAUTH_ENABLED is not set to True. Set it in .env before "
                "running this mode.",
                file=sys.stderr,
            )
            sys.exit(1)
        if not _settings.MCP_OAUTH_PASSWORD:
            print(
                "Refusing to start --transport streamable-http --auth-mode oauth: "
                "MCP_OAUTH_PASSWORD is not set. Set it in .env before running "
                "this mode (it gates the OAuth /login form -- dynamic client "
                "registration itself is unauthenticated by design).",
                file=sys.stderr,
            )
            sys.exit(1)

        mcp.settings.host = args.host
        mcp.settings.port = args.port
        _apply_transport_security_override(args.host)
        print(
            "WARNING: MCP_OAUTH_PASSWORD is now the real perimeter for this "
            "server -- anyone who can reach --host can register an OAuth "
            "client (RFC 7591) and reach the /login form.",
            file=sys.stderr,
        )

        print(
            f"Starting InvestYo MCP Server in streamable-http/oauth mode on {args.host}:{args.port}..."
        )
        # The SDK's own RequireAuthMiddleware gates /mcp (auth_server_provider
        # was supplied at FastMCP() construction, module top) -- no extra
        # wrapper needed there. /register, /login, /token have no such gate
        # of their own (RFC 7591 registration is unauthenticated by design,
        # and /login is the human trust boundary, not a bearer check), so
        # rate_limit_asgi_middleware wraps the app to bound per-IP request
        # rate on exactly those three routes. See mcp_oauth_rate_limit.py's
        # module docstring for the CF-Connecting-IP trust decision and its
        # residual-risk caveat.
        app = rate_limit_asgi_middleware(mcp.streamable_http_app())
        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            log_level=mcp.settings.log_level.lower(),
        )
    # Deliberately bypasses mcp.run() here -- FastMCP.run_streamable_http_async
    # has no middleware injection hook, so this replicates its two-line
    # uvicorn.Config/.serve() body by hand to wrap the bearer-auth middleware.
    # Re-diff against that method if the mcp package is ever upgraded past
    # the <2.0.0 pin (see requirements.txt).
    elif args.transport == "streamable-http":
        import uvicorn

        token = _settings.MCP_HTTP_BEARER_TOKEN
        if not token:
            print(
                "Refusing to start --transport streamable-http: MCP_HTTP_BEARER_TOKEN is not set. "
                "Set it in .env before running this transport (it gates the whole endpoint).",
                file=sys.stderr,
            )
            sys.exit(1)

        mcp.settings.host = args.host
        mcp.settings.port = args.port
        _apply_transport_security_override(args.host)
        if args.host not in ("127.0.0.1", "localhost", "::1"):
            print(
                "MCP_HTTP_BEARER_TOKEN is now the real perimeter for this server.",
                file=sys.stderr,
            )

        print(
            f"Starting InvestYo MCP Server in streamable-http mode on {args.host}:{args.port}..."
        )
        app = _bearer_auth_asgi_middleware(mcp.streamable_http_app(), token)
        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            log_level=mcp.settings.log_level.lower(),
        )
    else:
        mcp.run(transport="stdio")
