"""Frozen-quote detector: which symbols has FMP stopped updating?

FMP's ``/quote`` can freeze for ONE symbol and keep serving the old price
(ET froze at 2026-10-16; ``docs/known_issues/fmp_quote_frozen_paper_close_rejected_2026_11_16.md``).
The fill fallback and the paper-marking guard work around a frozen quote but
neither reported WHICH symbols are frozen. This module records them.

Measurement only: it adds no FMP call and changes no price, fill or order. It
is fed the quotes a caller already holds (``pilots/price_provider.py::
get_latest_prices`` passes every batch it fetched, with the same staleness
cutoff it uses to drop a frozen mark: the 09:30 ET open of the last completed
NYSE session less ``PAPER_FILL_MAX_QUOTE_AGE_SECONDS``).

Classification of one FMP quote (CONSTRAINT #4: unmeasurable is "unknown",
never "fresh"):

* ``frozen``  -- the quote's own timestamp is before the cutoff.
* ``unknown`` -- the quote has no usable timestamp.
* ``fresh``   -- the timestamp is at or after the cutoff.

Only quotes whose ``source`` is ``"fmp"`` are classified; a yfinance quote is
stamped with its fetch time and proves nothing either way. Limit (disclosed):
``data/market_data.py::_fmp_quote_timestamp_to_datetime`` stamps an FMP quote
that has NO ``timestamp`` field with the fetch time, so that case reads as
fresh here.

Output: one WARNING per symbol per ET day, and ``OUTPUT_DIR/fmp_frozen_quotes.json``
(atomic: temp + ``os.replace``). A frozen/unknown symbol stays in the report until
a later observation shows it fresh. The file holds real vendor observations, so
a synthetic-data cycle keeps it (like the other real-vendor archives in
``pipeline/synthetic_gate.py``); a writer that runs inside a cycle and wants to
skip it passes ``persist=False``. Never raises (CONSTRAINT #6).
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

REPORT_FILENAME = "fmp_frozen_quotes.json"
STATUS_FROZEN = "frozen"
STATUS_UNKNOWN = "unknown"
STATUS_FRESH = "fresh"
_FMP_SOURCE = "fmp"
#: The report is rewritten when its membership changes, or at most this often
#: for a refreshed ``last_seen`` (the 1 Hz risk stream must not hit the disk).
_REFRESH_WRITE_SECONDS = 3600.0

_LOCK = threading.Lock()
# symbol -> entry dict, loaded lazily from the report file.
_STATE: Optional[Dict[str, Dict[str, Any]]] = None
_LAST_WRITE_MONO: float = 0.0
_ET = None


def _et():
    global _ET
    if _ET is None:
        from zoneinfo import ZoneInfo

        _ET = ZoneInfo("America/New_York")
    return _ET


def report_path() -> Path:
    from settings import settings

    return Path(str(settings.OUTPUT_DIR)) / REPORT_FILENAME


def classify_quote(quote: Any, cutoff: Optional[datetime]) -> Tuple[Optional[str], Optional[datetime]]:
    """``(status, quote_datetime)`` for one quote, or ``(None, None)`` when it
    is not an FMP quote or the check is off (``cutoff is None``)."""
    if cutoff is None:
        return None, None
    if str(getattr(quote, "source", "") or "").strip().lower() != _FMP_SOURCE:
        return None, None
    ts = getattr(quote, "timestamp", None)
    if not isinstance(ts, datetime):
        return STATUS_UNKNOWN, None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (STATUS_FROZEN if ts < cutoff else STATUS_FRESH), ts


def _load_state() -> Dict[str, Dict[str, Any]]:
    global _STATE
    if _STATE is not None:
        return _STATE
    state: Dict[str, Dict[str, Any]] = {}
    try:
        data = json.loads(report_path().read_text(encoding="utf-8"))
        for sym, entry in (data.get("symbols") or {}).items():
            if isinstance(entry, dict) and entry.get("status") in (STATUS_FROZEN, STATUS_UNKNOWN):
                state[str(sym).upper()] = dict(entry)
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001 -- unreadable report: start empty
        logger.debug("frozen_quote_detector: could not read report (%s)", exc)
    _STATE = state
    return state


def reset_for_tests() -> None:
    """Drop the in-memory state (tests)."""
    global _STATE, _LAST_WRITE_MONO
    with _LOCK:
        _STATE = None
        _LAST_WRITE_MONO = 0.0


def _write_report(state: Dict[str, Dict[str, Any]], cutoff: datetime, now: datetime) -> None:
    payload = {
        "generated_at": now.isoformat(),
        "cutoff": cutoff.isoformat(),
        "note": (
            "FMP /quote timestamps older than the last completed NYSE session's open "
            "(minus PAPER_FILL_MAX_QUOTE_AGE_SECONDS). 'unknown' = no usable timestamp. "
            "An FMP quote with no timestamp field is stamped with its fetch time upstream "
            "and reads as fresh."
        ),
        "frozen_count": sum(1 for e in state.values() if e.get("status") == STATUS_FROZEN),
        "unknown_count": sum(1 for e in state.values() if e.get("status") == STATUS_UNKNOWN),
        "symbols": {s: state[s] for s in sorted(state)},
    }
    path = report_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=REPORT_FILENAME + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, allow_nan=False)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _finite_or_none(value: Any) -> Optional[float]:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") else None


def observe_quotes(
    quotes: Optional[Dict[str, Any]],
    cutoff: Optional[datetime],
    *,
    now: Optional[datetime] = None,
    persist: bool = True,
) -> Dict[str, str]:
    """Record the staleness of the FMP quotes in ``quotes`` (symbol -> Quote).

    Returns ``{symbol: status}`` for the quotes classified (non-FMP quotes and
    ``cutoff=None`` yield nothing). Logs one WARNING per symbol per ET day for a
    frozen or unknown quote and, when ``persist``, updates the JSON report.
    Never raises.
    """
    global _LAST_WRITE_MONO
    try:
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        today_et: date = now.astimezone(_et()).date()
        observed: Dict[str, str] = {}
        changed = False
        warnings: list = []
        with _LOCK:
            state = _load_state()
            for sym, quote in (quotes or {}).items():
                status, ts = classify_quote(quote, cutoff)
                if status is None:
                    continue
                key = str(sym).strip().upper()
                observed[key] = status
                entry = state.get(key)
                if status == STATUS_FRESH:
                    if entry is not None:
                        del state[key]
                        changed = True
                    continue
                quote_ts = ts.isoformat() if ts is not None else None
                quote_date = ts.astimezone(_et()).date().isoformat() if ts is not None else None
                new_entry = {
                    "status": status,
                    "quote_timestamp": quote_ts,
                    "quote_date": quote_date,
                    "quote_price": _finite_or_none(getattr(quote, "price", None)),
                    "first_seen": (entry or {}).get("first_seen") or now.isoformat(),
                    "last_seen": now.isoformat(),
                    "last_warned_date": (entry or {}).get("last_warned_date"),
                }
                if entry is None or entry.get("status") != status or entry.get("quote_timestamp") != quote_ts:
                    changed = True
                if new_entry["last_warned_date"] != today_et.isoformat():
                    new_entry["last_warned_date"] = today_et.isoformat()
                    changed = True
                    warnings.append((key, status, quote_date))
                state[key] = new_entry
            if persist and cutoff is not None:
                mono = time.monotonic()
                if changed or (state and mono - _LAST_WRITE_MONO >= _REFRESH_WRITE_SECONDS):
                    try:
                        _write_report(state, cutoff, now)
                        _LAST_WRITE_MONO = mono
                    except Exception as exc:  # noqa: BLE001 -- observability must not break marking
                        logger.warning("frozen_quote_detector: could not write %s: %s", REPORT_FILENAME, exc)
        for key, status, quote_date in warnings:
            if status == STATUS_FROZEN:
                logger.warning(
                    "FMP quote frozen: %s last updated %s (before the last completed NYSE session); "
                    "FMP has stopped updating this symbol.", key, quote_date,
                )
            else:
                logger.warning("FMP quote timestamp unknown for %s: freshness cannot be established.", key)
        return observed
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.debug("frozen_quote_detector.observe_quotes failed: %s", exc)
        return {}


def load_report() -> Optional[Dict[str, Any]]:
    """The persisted report, or ``None`` when absent or unreadable."""
    try:
        return json.loads(report_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
