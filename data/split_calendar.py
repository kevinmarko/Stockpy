"""Market-wide split / stock-dividend calendar for the fundamentals price-basis guard.

``data/split_basis.py`` needs to know whether a symbol had an ex-date between the
time a fundamentals copy was priced and today. FMP's ``/splits-calendar`` answers
that for every symbol in one small request (about 5 KB for a week), so this module
fetches it ONCE per ET date for ``[today - W, today]`` and serves every symbol from
memory (and from a disk copy that survives a daemon restart the same day).

The answer is three-valued and never guessed: a list of ex-dates (possibly empty:
the window is known and the symbol is not in it), or ``None`` = unknown (the
fetch was refused or failed, the plan does not include the endpoint, the answer
was not a list or looks truncated, or the asked-for start is before the window).
Callers treat unknown conservatively (``split_basis``).

Second consumer (2026-12-03): the paper-lab ledger's corporate-actions split gate
(``execution/paper_corporate_actions.py``) reads the same day's rows through
``day_rows`` to skip per-symbol ``/splits`` calls that cannot find anything new.
It never applies a split from a calendar row.

Data layer: no ``execution/`` import. Single-flight (one lock), a 15-minute
failure memo so a down endpoint is not retried per symbol, and the plan latch of
``data/fmp_client.py`` (an out-of-plan 403 latches the path for the process).
"""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: Seconds to remember a failed fetch before asking again (a fixed algorithm constant).
_RETRY_SECONDS = 900.0
#: A response with this many rows or more may be a truncated page: unknown, not "no split".
_ROW_CAP_SUSPECT = 4000
#: Path of the calendar endpoint (for the plan latch check).
_PATH = "splits-calendar"

#: Process state, one dict so the test registry can restore it
#: (``tests/_process_global_caches.py``): ``"mem"`` the parsed day entry,
#: ``"fail_until"`` the monotonic instant before which a failed fetch is not retried.
_STATE: Dict[str, Any] = {}
_LOCK = threading.Lock()


def _monotonic() -> float:
    """Clock for the failure memo (patchable in tests)."""
    return time.monotonic()


def window_days() -> int:
    """Calendar days the fetched window reaches back: the longest a fundamentals
    copy can be priced before today (static TTL, last-known-good age) plus 3."""
    from settings import settings

    ttl_days = int(math.ceil(max(0, int(settings.FUNDAMENTALS_STATIC_TTL_SECONDS)) / 86400.0))
    return max(ttl_days, int(settings.FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS)) + 3


def window_start(today: date) -> date:
    """First date the day's calendar covers."""
    return today - timedelta(days=window_days())


def _disk_path() -> Path:
    """``LOCAL_DATA_ROOT/cache/fmp_splits_calendar.json``, resolved at call time as the sibling
    of the fundamentals disk-cache directory (``cache/fundamentals``), so the root conftest's
    per-test redirect of that directory covers this file too."""
    from data.market_data import _fund_disk_dir

    return Path(_fund_disk_dir()).parent / "fmp_splits_calendar.json"


def canonical_symbol(symbol: Any) -> str:
    """Spelling-independent symbol key for calendar matching: upper case, with
    ``.``, ``/`` and spaces turned into ``-`` (BRK.B == BRK-B). The one helper for
    this module and ``execution/paper_corporate_actions.py``."""
    out = str(symbol or "").upper().strip()
    for ch in (".", "/", " "):
        out = out.replace(ch, "-")
    return out


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) and out > 0 else None


def parse_rows(payload: Any) -> Optional[List[Dict[str, Any]]]:
    """Valid rows ``{"symbol", "date" (ISO), "ratio"}`` of a calendar payload, or
    None when the payload is not a list or has ``_ROW_CAP_SUSPECT`` rows or more
    (possibly truncated). A row without a symbol, a parseable date or a positive
    finite numerator/denominator is dropped on its own, never guessed (the shape
    of ``execution/paper_corporate_actions.py::parse_splits``)."""
    if not isinstance(payload, list) or len(payload) >= _ROW_CAP_SUSPECT:
        return None
    out: List[Dict[str, Any]] = []
    dropped = 0
    for row in payload:
        if not isinstance(row, dict):
            dropped += 1
            continue
        sym = str(row.get("symbol") or "").upper().strip()
        try:
            ex = date.fromisoformat(str(row.get("date")).strip()[:10]).isoformat()
        except ValueError:
            dropped += 1
            continue
        num, den = _num(row.get("numerator")), _num(row.get("denominator"))
        if not sym or num is None or den is None:
            dropped += 1
            continue
        out.append({"symbol": sym, "date": ex, "ratio": num / den})
    if dropped:
        logger.warning(
            "splits-calendar: %d row(s) dropped (no symbol / date / positive ratio); "
            "those symbols rely on the weekly full check", dropped)
    return out


def _read_disk(today: date, start: date) -> Optional[List[Dict[str, Any]]]:
    try:
        path = _disk_path()
        if not path.is_file():
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("et_date") != today.isoformat() or doc.get("from") != start.isoformat():
            return None
        rows = doc.get("rows")
        if not isinstance(rows, list):
            return None
        clean: List[Dict[str, Any]] = []
        for r in rows:
            ratio = _num(r.get("ratio")) if isinstance(r, dict) else None
            if ratio is None or not r.get("symbol") or not r.get("date"):
                return None
            clean.append({"symbol": str(r["symbol"]), "date": str(r["date"]), "ratio": ratio})
        return clean
    except Exception as exc:  # noqa: BLE001 - a bad file is a miss
        logger.debug("splits-calendar disk read failed: %s", exc)
        return None


def _write_disk(today: date, start: date, rows: List[Dict[str, Any]]) -> None:
    try:
        path = _disk_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps({
            "et_date": today.isoformat(), "from": start.isoformat(), "to": today.isoformat(),
            "fetched_at": time.time(), "rows": rows,
        })
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception as exc:  # noqa: BLE001 - the disk copy is an optimisation
        logger.debug("splits-calendar disk write failed: %s", exc)


def _mem_rows(today: date, start: date) -> Optional[List[Dict[str, Any]]]:
    mem = _STATE.get("mem")
    if mem and mem.get("et_date") == today.isoformat() and mem.get("from") == start.isoformat():
        return mem["rows"]
    return None


def _day_rows(today: date, start: date, allow_fetch: bool) -> Optional[List[Dict[str, Any]]]:
    rows = _mem_rows(today, start)
    if rows is not None:
        return rows
    if allow_fetch:
        _LOCK.acquire()
    elif not _LOCK.acquire(blocking=False):
        # A live-path thread is fetching (it holds the lock across the HTTP call). A
        # no-fetch reader must not wait on it: unknown, which callers treat strictly.
        return None
    try:
        rows = _mem_rows(today, start)
        if rows is not None:
            return rows
        rows = _read_disk(today, start)
        if rows is not None:
            _STATE["mem"] = {"et_date": today.isoformat(), "from": start.isoformat(), "rows": rows}
            return rows
        if not allow_fetch:
            return None
        if _monotonic() < float(_STATE.get("fail_until", 0.0)):
            return None
        try:
            from data import fmp_client

            if fmp_client.is_endpoint_out_of_plan(_PATH):
                return None
            payload = fmp_client.splits_calendar(start.isoformat(), today.isoformat())
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6: unknown, never a crash
            logger.warning("splits-calendar fetch failed (%s); split check unknown for %d s",
                           exc, int(_RETRY_SECONDS))
            _STATE["fail_until"] = _monotonic() + _RETRY_SECONDS
            return None
        rows = parse_rows(payload)
        if rows is None:
            logger.warning("splits-calendar answer unusable (%s); split check unknown for %d s",
                           type(payload).__name__, int(_RETRY_SECONDS))
            _STATE["fail_until"] = _monotonic() + _RETRY_SECONDS
            return None
        _STATE["mem"] = {"et_date": today.isoformat(), "from": start.isoformat(), "rows": rows}
        _write_disk(today, start, rows)
        return rows
    finally:
        _LOCK.release()


def splits_between(symbol: str, start: date, end: date, *, allow_fetch: bool) -> Optional[List[date]]:
    """Ex-dates (ratio != 1) of ``symbol`` in ``[start, end]``, oldest first, or
    None = unknown. ``end`` is today's ET date (the day's calendar is
    ``[end - window, end]``); a ``start`` before that window is unknown.
    ``allow_fetch=False`` reads only what memory or disk already hold for the
    day and never calls the vendor. Never raises."""
    try:
        window_from = window_start(end)
        if start < window_from:
            return None
        rows = _day_rows(end, window_from, allow_fetch)
        if rows is None:
            return None
        sym = canonical_symbol(symbol)
        out = set()
        for r in rows:
            if canonical_symbol(r["symbol"]) != sym or abs(r["ratio"] - 1.0) < 1e-9:
                continue
            ex = date.fromisoformat(r["date"])
            if start <= ex <= end:
                out.add(ex)
        return sorted(out)
    except Exception as exc:  # noqa: BLE001 - unknown, never a crash
        logger.debug("splits_between(%s) failed: %s", symbol, exc)
        return None


def day_rows(today: date, *, allow_fetch: bool = True) -> Optional[Tuple[date, List[Dict[str, Any]]]]:
    """``(window_start, rows)`` of the day's calendar (rows ``{"symbol", "date"
    (ISO), "ratio"}``), or None = unknown. The same cache, failure memo and
    single fetch as :func:`splits_between` (a second consumer, the paper-lab
    ledger's split gate in ``execution/paper_corporate_actions.py``, never
    causes a second vendor call). ``allow_fetch=False`` reads only memory or
    disk. Never raises."""
    try:
        start = window_start(today)
        rows = _day_rows(today, start, allow_fetch)
        return None if rows is None else (start, rows)
    except Exception as exc:  # noqa: BLE001 - unknown, never a crash
        logger.debug("day_rows(%s) failed: %s", today, exc)
        return None


def reset_cache() -> None:
    """Forget the day's calendar and the failure memo (tests)."""
    with _LOCK:
        _STATE.clear()
