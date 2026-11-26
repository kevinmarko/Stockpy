"""
Per-ET-session tally of the paper broker's stale-quote rejects (and, kind
``participation_cap``, of position-reducing orders the paper participation cap
rejected or cut short).

Logging and telemetry only: nothing here decides whether an order fills.
``FMPPaperBroker`` calls :func:`record` each time it rejects an order because
its FMP quote is too old (or of unknown age) and no fresh fallback price was
found. The tally serves two readers:

* ``OrderManager`` logs a symbol's first stale reject per (symbol, side) in an
  ET session at ERROR and every repeat at INFO with the running count
  (:func:`count`), so a stuck exit retried every cycle produces one ERROR a
  day instead of one per cycle (2026-11-21..25: ``sell CRAC`` alone logged 8).
* ``main_orchestrator._write_state_snapshot`` publishes the SELL rejects of
  still-open ``main_pipeline`` positions as ``paper_stuck_exits``
  (:func:`session_rejects`).

When the broker later fills the same (symbol, side) off a fresh bid/ask
(``FMPPaperBroker._bid_ask_fallback``), it calls :func:`clear`, so a filled
exit stops showing as stuck.

The state is process-local (the daemon process both trades and writes the
snapshot), guarded by one lock, keyed by the ET session date (a new session
drops the previous one's entries) and capped at ``_MAX_ENTRIES`` keys per
session. Every function swallows its own errors (CONSTRAINT #6): a failure
here must never turn into a failed order or a failed snapshot.
"""

from __future__ import annotations

import logging
import math
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# More distinct (symbol, side) keys than a session can produce in practice
# (the tracked universe is a few hundred names); past it, new keys are not
# tracked (counted as "first" each time, so they still log at ERROR).
_MAX_ENTRIES = 1000
# Strategy ids remembered per key (the pipeline plus a few sleeves).
_MAX_STRATEGIES_PER_KEY = 16

_LOCK = threading.Lock()
# {(et_session_date, SYMBOL, side): entry dict}. Entries are replaced, never
# mutated in place, so a shallow copy is a true snapshot (the test suite's
# tests/_process_global_caches.py restores this dict that way).
_REJECTS: Dict[Tuple[Any, str, str], Dict[str, Any]] = {}


def _now_utc() -> datetime:
    """The real current UTC time (tests patch this)."""
    return datetime.now(timezone.utc)


def _session_for(now_utc: datetime):
    from shared.market_hours import et_session_date

    return et_session_date(now_utc)


def _key(symbol: Any, side: Any) -> Tuple[str, str]:
    side_val = getattr(side, "value", side)
    return str(symbol).strip().upper(), str(side_val).strip().lower()


def _roll(session) -> None:
    """Drop every other session's entries (call under _LOCK)."""
    for k in [k for k in _REJECTS if k[0] != session]:
        _REJECTS.pop(k, None)


def _finite(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def record(
    symbol: Any,
    side: Any,
    *,
    quote_age_seconds: Optional[float],
    reason: str,
    strategy_id: Optional[str] = None,
    now_utc: Optional[datetime] = None,
    kind: str = "stale_quote",
) -> int:
    """Count one stale-quote reject; return the session's running count for
    (symbol, side), 1 for the first. ``quote_age_seconds`` is None when the
    age is unknown (no or unparseable timestamp) -- never a made-up age.
    ``kind`` is ``"stale_quote"`` (default) or ``"participation_cap"``: a
    position-reducing order the paper participation cap rejected or cut short
    (``FMPPaperBroker._record_capped_exit``; its quote age is not the reason,
    so it is None). Returns 0 when it could not record (never raises)."""
    try:
        now = now_utc or _now_utc()
        session = _session_for(now)
        key = (session,) + _key(symbol, side)
        with _LOCK:
            _roll(session)
            prev = _REJECTS.get(key)
            if prev is None and len(_REJECTS) >= _MAX_ENTRIES:
                return 0
            strategies = list(prev["strategies"]) if prev else []
            sid = str(strategy_id) if strategy_id else None
            if sid and sid not in strategies and len(strategies) < _MAX_STRATEGIES_PER_KEY:
                strategies.append(sid)
            n = (int(prev["count"]) if prev else 0) + 1
            _REJECTS[key] = {
                "count": n,
                "first_rejected_at": prev["first_rejected_at"] if prev else now.isoformat(),
                "last_rejected_at": now.isoformat(),
                "quote_age_seconds": _finite(quote_age_seconds),
                "reason": str(reason)[:256],
                "kind": str(kind or "stale_quote")[:32],
                "strategies": tuple(strategies),
            }
            return n
    except Exception as exc:  # noqa: BLE001 - telemetry only (CONSTRAINT #6)
        logger.debug("stale-quote reject not recorded for %s: %s", symbol, exc)
        return 0


def count(symbol: Any, side: Any, *, now_utc: Optional[datetime] = None) -> int:
    """This ET session's stale-reject count for (symbol, side); 0 when none
    or on any error."""
    try:
        now = now_utc or _now_utc()
        session = _session_for(now)
        with _LOCK:
            _roll(session)
            entry = _REJECTS.get((session,) + _key(symbol, side))
            return int(entry["count"]) if entry else 0
    except Exception:  # noqa: BLE001
        return 0


def session_rejects(*, now_utc: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Copies of this ET session's entries, sorted by symbol then side, each
    ``{"symbol", "side", "reject_count", "quote_age_seconds", "reason",
    "first_rejected_at", "last_rejected_at", "strategies"}``. Raises on error
    so a caller can report "unavailable" instead of a fabricated empty list."""
    now = now_utc or _now_utc()
    session = _session_for(now)
    with _LOCK:
        _roll(session)
        out = [
            {
                "symbol": sym,
                "side": side,
                "reject_count": int(e["count"]),
                "quote_age_seconds": e.get("quote_age_seconds"),
                "reason": e.get("reason"),
                "kind": e.get("kind") or "stale_quote",
                "first_rejected_at": e.get("first_rejected_at"),
                "last_rejected_at": e.get("last_rejected_at"),
                "strategies": list(e.get("strategies") or []),
            }
            for (_s, sym, side), e in _REJECTS.items()
        ]
    return sorted(out, key=lambda r: (r["symbol"], r["side"]))


def stuck_exits(
    open_symbols: Any,
    *,
    strategy_id: str = "main_pipeline",
    now_utc: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """This session's stale-quote SELL rejects made for ``strategy_id`` whose
    symbol is still in ``open_symbols`` (the strategy's open long positions).
    Raises on error (see :func:`session_rejects`)."""
    held = {str(s).strip().upper() for s in open_symbols}
    return [
        {k: r[k] for k in (
            "symbol", "reject_count", "quote_age_seconds", "reason", "kind",
            "first_rejected_at", "last_rejected_at",
        )}
        for r in session_rejects(now_utc=now_utc)
        if r["side"] == "sell" and r["symbol"] in held and strategy_id in r["strategies"]
    ]


def reset() -> None:
    """Forget everything (tests)."""
    with _LOCK:
        _REJECTS.clear()


def clear(symbol: Any, side: Any, *, now_utc: Optional[datetime] = None) -> bool:
    """Drop this ET session's entry for (symbol, side): the broker filled that
    order after all (a fresh bid/ask fallback), so it is no longer stuck and
    ``paper_stuck_exits`` must stop listing it. A later stale reject starts a
    new count (logged at ERROR again). Returns True when an entry was removed;
    never raises."""
    try:
        now = now_utc or _now_utc()
        session = _session_for(now)
        with _LOCK:
            _roll(session)
            return _REJECTS.pop((session,) + _key(symbol, side), None) is not None
    except Exception as exc:  # noqa: BLE001 - telemetry only (CONSTRAINT #6)
        logger.debug("stale-quote reject entry not cleared for %s: %s", symbol, exc)
        return False
