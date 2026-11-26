"""
pilots/readiness.py
===================
Read helper for the Pilots API's ``GET /readiness``: "how close is the
platform to ending the feature freeze and to the go-live gate?"

Two independent blocks, each degrading on its own (CONSTRAINT #6):

* ``freeze`` -- ``scripts/feature_freeze_status.py::collect_status`` (the
  same entry point the CLI's ``main()`` uses, so the count and the
  ``EXCLUDED_TRADES`` exclusions cannot drift from it). Read-only store,
  stored closes for marks, no network.
* ``track_record`` -- the 90-day paper-trading gate only,
  ``scripts/track_record_status.py::compute_gate_status`` on
  ``PAPER_TRADING_START_DATE``. Deliberately NOT ``build_status()``: its
  calibration section pulls ``evaluation_engine`` and a writable
  ``TransactionsStore`` onto the API process.

Honesty (CONSTRAINT #4): a missing ``paper_closed_trades`` table is reported
as ``{"available": false, "reason": ...}``, never as ``0`` closed trades -- a
read-only store returns ``[]`` for a missing table, which would otherwise read
as a real "0/30". Non-finite floats become ``null``.

Dependency-light: every project import is lazy, inside a function, so
importing this module costs nothing on the API import path
(``tests/test_pilots_strategy_matrix.py``'s allowlist guard). Importing the two
scripts is side-effect free: neither calls ``scripts._bootstrap.bootstrap()``
outside its ``__main__`` block.
"""
from __future__ import annotations

import copy
import logging
import math
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_CLOSED_TRADES_TABLE = "paper_closed_trades"


def _json_safe(value: Any) -> Any:
    """Recursively replace non-finite floats with None (NaN = unmeasured)."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _unavailable(reason: str) -> Dict[str, Any]:
    return {"available": False, "reason": reason}


def freeze_status(store: Any = None) -> Dict[str, Any]:
    """Feature-freeze progress, or ``{"available": False, "reason"}``.

    On success: ``{"available": True, "reason": None, **collect_status()}``.
    Never raises.
    """
    try:
        if store is None:
            from data.paper_account_store import PaperAccountStore

            store = PaperAccountStore(readonly=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("readiness: paper account store unavailable: %s", exc)
        return _unavailable(f"paper account database unavailable ({type(exc).__name__}: {exc})")

    try:
        from sqlalchemy import inspect

        has_table = bool(inspect(store.engine).has_table(_CLOSED_TRADES_TABLE))
    except Exception as exc:  # noqa: BLE001
        logger.warning("readiness: paper account database unreadable: %s", exc)
        return _unavailable(f"paper account database unreadable ({type(exc).__name__}: {exc})")
    if not has_table:
        return _unavailable(
            f"the {_CLOSED_TRADES_TABLE} table does not exist in the paper account database "
            "(no paper trade has been recorded there yet), so the closed-trade count is unknown"
        )

    try:
        from scripts.feature_freeze_status import collect_status

        status = collect_status(store=store)
    except Exception as exc:  # noqa: BLE001
        logger.warning("readiness: freeze status failed: %s", exc)
        return _unavailable(f"freeze status failed ({type(exc).__name__}: {exc})")
    return _json_safe({"available": True, "reason": None, **status})


def track_record_gate() -> Dict[str, Any]:
    """The 90-day paper-trading gate, or ``{"available": False, "reason"}``.

    Unavailable when ``PAPER_TRADING_START_DATE`` is unset or invalid (the
    gate cannot be measured; ``reason`` carries the script's own note).
    On success: ``{"available": True, "reason": None, **compute_gate_status(...)}``.
    Never raises.
    """
    try:
        from scripts.track_record_status import (
            _read_paper_trading_start_date,
            compute_gate_status,
        )

        gate = compute_gate_status(_read_paper_trading_start_date())
    except Exception as exc:  # noqa: BLE001
        logger.warning("readiness: track-record gate failed: %s", exc)
        return _unavailable(f"track-record gate failed ({type(exc).__name__}: {exc})")
    if gate.get("days_elapsed") is None:
        return _unavailable(str(gate.get("note") or "paper-trading start date unavailable"))
    return _json_safe({"available": True, "reason": None, **gate})


def _block(fn: Any) -> Dict[str, Any]:
    """Belt and braces: each block's own helper never raises, but a block
    must never take the other one (or the response) down with it."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"{type(exc).__name__}: {exc}")


def readiness(now: Optional[datetime] = None) -> Dict[str, Any]:
    """``{"generated_at", "freeze", "track_record"}``; each block degrades alone."""
    return {
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(),
        "freeze": _block(freeze_status),
        "track_record": _block(track_record_gate),
    }


# ---------------------------------------------------------------------------
# Route-level TTL cache (C-4)
# ---------------------------------------------------------------------------
# ``readiness()`` runs the 10,000-draw independence bootstrap inside
# ``collect_status``; the Today cockpit, the Experiments hub and the
# Diagnostics bench all read it, so the default (argument-free) call is cached
# for ``CACHE_TTL_SECONDS``. Only a "successful" payload is stored: both blocks
# available and ``freeze.quality`` not carrying an ``error`` key. An
# unavailable or degraded payload is recomputed on the next call, so a card
# never repeats a stale "unavailable" for a minute. Injected ``now`` is a test
# argument and bypasses the cache (call ``readiness()`` directly).
CACHE_TTL_SECONDS = 60.0

_cache_lock = threading.Lock()
# Single-flight: one cold-cache compute at a time (the bootstrap is ~10,000 draws).
# Never held while serving a cached copy.
_compute_lock = threading.Lock()
_cache: Dict[str, Any] = {}  # {"expires": monotonic seconds, "payload": dict}


def clear_cache() -> None:
    """Drop the cached readiness payload (tests; operators never need it)."""
    with _cache_lock:
        _cache.clear()


def _is_successful(payload: Any) -> bool:
    """True when ``payload`` is safe to serve for a minute (see module note)."""
    try:
        freeze = payload["freeze"]
        track = payload["track_record"]
        if not (freeze.get("available") is True and track.get("available") is True):
            return False
        quality = freeze.get("quality")
        return not (isinstance(quality, dict) and "error" in quality)
    except Exception:  # noqa: BLE001 -- anything odd is "not successful"
        return False


def _cache_get() -> Any:
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get("entry")
        if hit is not None:
            if hit["expires"] > now:
                return copy.deepcopy(hit["payload"])
            _cache.pop("entry", None)
    return None


def cached_readiness() -> Dict[str, Any]:
    """:func:`readiness` through the 60 s TTL cache. Same shape, never raises
    beyond what ``readiness()`` itself raises (it contains its own blocks).
    Returns a private deep copy, so a caller may edit it freely."""
    cached = _cache_get()
    if cached is not None:
        return cached
    with _compute_lock:
        cached = _cache_get()  # double-check: another caller may have filled it
        if cached is not None:
            return cached
        payload = readiness()
        if _is_successful(payload):
            with _cache_lock:
                _cache["entry"] = {"expires": time.monotonic() + CACHE_TTL_SECONDS,
                                   "payload": copy.deepcopy(payload)}
        return payload
