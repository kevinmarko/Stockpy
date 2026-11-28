"""
api/state_api.py
=================
STANDALONE, read-only FastAPI service (WS10) proving that this platform's
engine/UI boundary — persisted files (``output/state_snapshot.json``,
``output/heartbeat.txt``, ``output/risk_gate_blocks.jsonl``) plus
``quant_platform.db`` (read via ``transactions_store.TransactionsStore``) —
is real and sufficient to serve a future web/mobile frontend.

Deliberately NOT wired into the desktop shell, GUI, or any orchestrator. It
is an independent addition that only reads already-persisted state:

  - It NEVER imports engine/calculation modules (``processing_engine``,
    ``strategy_engine``, ``forecasting_engine``, ``macro_engine``, etc.).
  - It NEVER imports broker/execution modules (``execution/*``).
  - It only touches the filesystem (``settings.OUTPUT_DIR / "state_snapshot.json"``)
    and ``transactions_store.TransactionsStore`` (SQLite reads).

Run standalone:
    uvicorn api.state_api:app --port 8600

Endpoints:
  GET /health   -> liveness check for this API process (not the trading engine).
                   ALWAYS open (no auth), so a load balancer / watchdog can
                   probe liveness without a token.
  GET /state    -> full parsed output/state_snapshot.json, or 404 if absent.
                   Requires ``Authorization: Bearer <token>`` WHEN
                   ``STATE_API_TOKEN`` is set (fail-open when unset).
  GET /signals  -> just the "signals" list from that same snapshot.
                   Requires a bearer token WHEN ``STATE_API_TOKEN`` is set.
  GET /trades   -> closed trades from TransactionsStore, or [] if none.
                   Requires a bearer token WHEN ``STATE_API_TOKEN`` is set.

Auth is FAIL-OPEN: when ``STATE_API_TOKEN`` is unset/empty, the three data
endpoints are UNAUTHENTICATED (zero-config local use) and a startup warning is
logged. When a token IS configured, the data endpoints require a matching
bearer token (constant-time compare; the token is never logged — CONSTRAINT #3).
CORS is restricted to ``settings.CORS_ALLOWED_ORIGINS`` (GET only).

CONSTRAINT #4 (never fabricate data): a missing snapshot returns a 404 with
a clear error body — it never returns a placeholder/synthetic snapshot.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from dotenv import load_dotenv as _load_dotenv

from settings import ENV_PATH, settings

# Load .env before any subsequent project import. Standalone
# `uvicorn api.state_api:app` has no main()-style entry point to hook this
# into the way main_orchestrator.py does, so it runs
# here, at true module top, anchored to ENV_PATH (settings.py) — a bare
# load_dotenv() walks UP from this file's directory via find_dotenv() and,
# in a git worktree with no .env of its own, silently finds a PARENT
# checkout's .env instead.
_load_dotenv(ENV_PATH, override=False)

from api.auth import require_read_token as require_token
from api.cors import LAN_TAILSCALE_ORIGIN_REGEX
from transactions_store import TransactionsStore

logger = logging.getLogger(__name__)

app = FastAPI(
    title="InvestYo State API (read-only)",
    description=(
        "Standalone, read-only view over the file-backed state this platform's "
        "engine and UI already communicate through. Foundation for a future "
        "web/mobile frontend — not wired into the desktop shell or any "
        "orchestrator."
    ),
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ALLOWED_ORIGINS,
    allow_origin_regex=LAN_TAILSCALE_ORIGIN_REGEX,
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["Authorization", "Content-Type"],
)

if not settings.STATE_API_TOKEN:
    logger.warning(
        "STATE_API_TOKEN not set — /state, /signals, /trades are UNAUTHENTICATED. "
        "Set STATE_API_TOKEN to require a bearer token before exposing this API."
    )

_MISSING_SNAPSHOT_DETAIL = "No state snapshot yet — run the pipeline first."


def _state_snapshot_path() -> Path:
    """Resolve the state-snapshot path from live settings on every call so
    tests can monkeypatch ``settings.OUTPUT_DIR`` per-test without needing a
    module reload."""
    return settings.OUTPUT_DIR / "state_snapshot.json"


def _read_state_snapshot() -> Dict[str, Any] | None:
    """Read + parse output/state_snapshot.json. Returns None (never a
    fabricated placeholder) when the file is absent, unreadable, or invalid
    JSON — dead-letter resilient, matching the rest of this codebase's
    CONSTRAINT #6 (never crash on a missing/degraded file)."""
    path = _state_snapshot_path()
    try:
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - dead-letter: any read/parse failure degrades to None
        logger.warning("state_api: failed to read %s: %s", path, exc)
        return None


@app.get("/health")
def health() -> Dict[str, str]:
    """Liveness check for the API process itself, not the trading engine."""
    return {"status": "ok"}


@app.get("/state", dependencies=[Depends(require_token)])
def get_state() -> Dict[str, Any]:
    """Return the full parsed contents of output/state_snapshot.json.

    404s with a clear JSON error body when the snapshot doesn't exist yet —
    never fabricates a placeholder snapshot (CONSTRAINT #4)."""
    snapshot = _read_state_snapshot()
    if snapshot is None:
        return JSONResponse(
            status_code=404,
            content={"detail": _MISSING_SNAPSHOT_DETAIL},
        )
    return _blind_m1(snapshot)


def _blind_m1(snapshot: Any) -> Any:
    """Hide the dynamic-weights block's per-module paper excess until M1's
    read is frozen (operator answer 5; ``execution.module_sleeve_study``).
    The file on disk is untouched. A failed check drops the block's paper
    evidence (fail closed)."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("dynamic_signal_weights"), dict):
        return snapshot
    block = dict(snapshot["dynamic_signal_weights"])
    try:
        from execution.module_sleeve_study import blind_weight_rows, blinding

        blind = blinding()
        block["modules"] = blind_weight_rows(block.get("modules"), blind)
        block["m1_blinding"] = blind
    except Exception as exc:  # noqa: BLE001
        logger.warning("state_api: M1 blinding unavailable (%s); paper evidence dropped", exc)
        mods = block.get("modules")
        block["modules"] = [{**m, "paper": None, "reasons": []} if isinstance(m, dict) else m
                            for m in mods] if isinstance(mods, list) else mods
    return {**snapshot, "dynamic_signal_weights": block}


@app.get("/signals", dependencies=[Depends(require_token)])
def get_signals() -> List[Any]:
    """Return just the ``signals`` field from output/state_snapshot.json —
    same key/shape already consumed by gui/panels/observability.py via
    ``load_state_snapshot().get("signals", [])``.

    404s with the same error body as /state when the snapshot is missing."""
    snapshot = _read_state_snapshot()
    if snapshot is None:
        return JSONResponse(
            status_code=404,
            content={"detail": _MISSING_SNAPSHOT_DETAIL},
        )
    return snapshot.get("signals", []) if isinstance(snapshot, dict) else []


@app.get("/trades", dependencies=[Depends(require_token)])
def get_trades() -> List[Dict[str, Any]]:
    """Return closed trades from TransactionsStore as a JSON list of records.

    Returns an empty list (not an error) when the DB has no closed trades
    yet, or when the DB read fails outright — dead-letter resilient, never
    a raw 500 traceback."""
    try:
        store = TransactionsStore(readonly=True)
        df = store.closed_trades_df()
        if df is None or df.empty:
            return []
        # Timestamps -> ISO strings so the JSON encoder never chokes on
        # pandas/numpy datetime types.
        df = df.copy()
        for col in df.columns:
            if str(df[col].dtype).startswith("datetime"):
                df[col] = df[col].astype(str)
        return df.to_dict(orient="records")
    except Exception as exc:  # noqa: BLE001 - dead-letter: DB errors degrade to []
        logger.warning("state_api: failed to read closed trades: %s", exc)
        return []
