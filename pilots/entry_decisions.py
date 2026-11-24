"""pilots/entry_decisions.py -- the ``GET /strategy/entry-decisions`` payload.
==========================================================================

The entry-decision log report (skipped vs taken forward excess returns),
exactly what ``python scripts/entry_decision_report.py --study s1
--all-reasons --json`` prints: ``execution.entry_decision_read.build_report(df,
study="s1", all_reasons=True, sessions=<stored SPY bars>)``. Stored bars only,
no network. Plus:

* ``fill_freshness`` -- ``last_filled_at`` (latest ``filled_at``),
  ``pending_rows`` (``fill_status`` NULL or ``pending``), ``no_bars_rows`` and
  ``filled_rows``; all null when the log could not be read.
* ``registered_studies`` -- the read-only S1 floor
  (``execution.entry_decision_stats.REGISTERED_STUDIES``).
* ``generated_at``, ``since``, ``today_et`` and ``error``.

No peeking, same as the CLI: a registered study's own comparison (S1: its
skip reason vs taken, and ``rule_runup``) carries only ``withheld`` until that
study's gate is met, and ``study`` carries no ``pooled`` result before then.
Every other reason comes under ``exploratory_header``.

Honesty: NaN/inf -> null through a JSON sanitizer, nothing coerced to 0
(CONSTRAINT #4). Never raises: a failure returns the same top-level keys with
``error`` set (CONSTRAINT #6). Read-only store. Dependency-light at import
(stdlib only; project imports are lazy). 60 s in-process TTL cache (locked);
:func:`clear_cache` resets it.
"""
from __future__ import annotations

import copy
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from pilots.rule_studies import _jsonable

logger = logging.getLogger(__name__)

__all__ = ["compute_entry_decisions", "clear_cache", "CACHE_TTL_SECONDS"]

CACHE_TTL_SECONDS = 60.0

_cache_lock = threading.Lock()
_cache: Dict[Tuple[Optional[str]], Tuple[float, Dict[str, Any]]] = {}

_NULL_FRESHNESS = {"last_filled_at": None, "pending_rows": None, "no_bars_rows": None, "filled_rows": None}


def clear_cache() -> None:
    """Drop every cached payload (tests; also safe in production)."""
    with _cache_lock:
        _cache.clear()


def _registered_studies() -> Dict[str, Any]:
    from execution.entry_decision_stats import REGISTERED_STUDIES

    keys = ("reason", "rule_column", "horizon", "min_dates", "min_rows", "max_no_bars_share", "doc")
    return {name: {k: cfg.get(k) for k in keys} for name, cfg in REGISTERED_STUDIES.items()}


def _fill_freshness(df: Any) -> Dict[str, Any]:
    import pandas as pd

    if df is None:
        return dict(_NULL_FRESHNESS)
    status = df["fill_status"] if "fill_status" in df.columns else pd.Series(None, index=df.index, dtype=object)
    filled_at = (pd.to_datetime(df["filled_at"], errors="coerce", utc=True)
                 if "filled_at" in df.columns else pd.Series(dtype="datetime64[ns, UTC]"))
    last = filled_at.max() if filled_at.notna().any() else None
    return {
        "last_filled_at": last.isoformat() if last is not None and not pd.isna(last) else None,
        "pending_rows": int((status.isna() | (status == "pending")).sum()),
        "no_bars_rows": int((status == "no_bars").sum()),
        "filled_rows": int((status == "filled").sum()),
    }


def _compute(since: Optional[str]) -> Dict[str, Any]:
    from data.entry_decision_store import EntryDecisionStore
    from execution import entry_decision_read as edr

    store = EntryDecisionStore(readonly=True)
    if store._table_columns() is None:
        raise RuntimeError("entry_decisions table missing or unreadable")
    df = store.read_frame(since_trading_date=since)
    today = edr._today_et()
    sessions = edr._load_sessions(df, today)  # stored SPY bars only; None -> NYSE business days
    rep = edr.build_report(df, study="s1", all_reasons=True, sessions=sessions, today=today)
    rep["fill_freshness"] = _fill_freshness(df)
    rep["today_et"] = today.date().isoformat()
    return rep


def compute_entry_decisions(since: Optional[str] = None) -> Dict[str, Any]:
    """The ``GET /strategy/entry-decisions`` payload (see the module docstring).
    ``since`` is a ``YYYY-MM-DD`` trading-date floor (validated by the route).
    Never raises, never writes."""
    key = (since,)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and hit[0] > now:
            return copy.deepcopy(hit[1])
    generated_at = datetime.now(timezone.utc).isoformat()
    try:
        registered = _registered_studies()
    except Exception as exc:  # noqa: BLE001
        logger.warning("entry decisions: registered studies unreadable: %s", exc)
        registered = None
    try:
        rep = _compute(since)
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("compute_entry_decisions failed: %s", exc)
        return _jsonable({
            "generated_at": generated_at, "since": since, "today_et": None,
            "error": f"entry decisions unavailable: {type(exc).__name__}: {exc}",
            "label": None, "raw_rows": None, "collapsed_rows": None, "groups": [], "study": None,
            "fill_freshness": dict(_NULL_FRESHNESS), "registered_studies": registered,
        })  # a failure is not cached: the next request retries
    rep.update(generated_at=generated_at, since=since, error=None, registered_studies=registered)
    payload = _jsonable(rep)
    with _cache_lock:
        _cache[key] = (now + CACHE_TTL_SECONDS, copy.deepcopy(payload))
    return payload
