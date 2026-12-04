"""Market-wide cash-dividend calendar for the paper-lab ledger's dividend gate.

``execution/paper_corporate_actions.py`` fetches ``/dividends`` once per ET
session for every symbol the paper-lab ledger holds (about 500 names), although
nearly none has a new ex-date. FMP's ``/dividends-calendar`` lists every symbol
with an ex-date in a date range in one request, so this module fetches it ONCE
per ET date for ``[today - 8, today]`` and serves the whole universe from memory
(and from a disk copy that survives a daemon restart the same day). The gate
uses it as a NEGATIVE filter only: a calendar row can cause a per-symbol
``/dividends`` call, never a booking. Amounts, pay dates and the raw-``dividend``
basis keep coming only from the per-symbol payload.

The answer is two-valued and never guessed: ``(window_start, rows)`` or ``None``
= unknown (fetch refused or failed, plan does not include the endpoint, answer
not a list, or ``_ROW_CAP_SUSPECT`` rows or more, which may be a truncated page).
Callers treat unknown as "check every symbol".

Row shape (measured through the FMP connector, one request for 2026-12-03,
~165 rows, ~37 KB/day): ``symbol``, ``date`` (ex-date), ``recordDate``,
``paymentDate``, ``declarationDate``, ``adjDividend``, ``dividend``, ``yield``,
``frequency``. Only ``symbol`` and ``date`` are kept. A row with a symbol and no
parseable date is kept with ``date=None`` so that symbol is fully checked (a
renamed date field fails closed into full calls, never into skips). A row with
no symbol cannot be attributed: one WARNING, left to the weekly full check.

Data layer: no ``execution/`` import. Single-flight (one lock), a 15-minute
failure memo so a down endpoint is not retried per symbol, and the plan latch of
``data/fmp_client.py`` (an out-of-plan 403 latches the path for the process).
Admission: a single daily calendar request is ordinary metered traffic like
``splits-calendar`` (``fmp_usage.admit`` governs bulk bar-history jobs only).
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from data.split_calendar import canonical_symbol  # noqa: F401 -- the one shared spelling helper

logger = logging.getLogger(__name__)

#: Calendar days the fetched window reaches back (a fixed algorithm constant). It must be at least
#: ``_STALE_DAYS + 1``: the gate takes a full per-symbol check whenever a symbol's last full check is
#: older than ``max(window_start, today - _STALE_DAYS)``, so every ex-date after the last full check is
#: inside the window, with one day of slack for a row FMP lists a day late. 8 = 7 + 1.
_WINDOW_DAYS = 8
#: A full check older than this many calendar days is stale (kept here so the window above and the
#: gate's staleness rule stay one rule; ``execution/paper_corporate_actions.py`` imports it).
_STALE_DAYS = 7
#: Seconds to remember a failed fetch before asking again (a fixed algorithm constant).
_RETRY_SECONDS = 900.0
#: A response with this many rows or more may be a truncated page: unknown, not "no dividends".
#: Sized from the one measured day: ~165 rows/day, so an 8-day window is ~1,320 rows (~300 KB).
#: 2,500 is ~1.9x that, which leaves room for heavy ex-date weeks (quarter ends, special-dividend
#: season) yet still fails closed into today's per-symbol calls on an answer that looks capped or
#: runaway. (The split module's 4,000 fits splits, which are ~7 rows/day, not this endpoint.)
_ROW_CAP_SUSPECT = 2500
#: Path of the calendar endpoint (for the plan latch check).
_PATH = "dividends-calendar"

#: Process state, one dict so the test registry can restore it
#: (``tests/_process_global_caches.py``): ``"mem"`` the parsed day entry,
#: ``"fail_until"`` the monotonic instant before which a failed fetch is not retried.
_STATE: Dict[str, Any] = {}
_LOCK = threading.Lock()


def _monotonic() -> float:
    """Clock for the failure memo (patchable in tests)."""
    return time.monotonic()


def window_start(today: date) -> date:
    """First date the day's calendar covers."""
    return today - timedelta(days=_WINDOW_DAYS)


def _disk_path() -> Path:
    """``LOCAL_DATA_ROOT/cache/fmp_dividends_calendar.json``, resolved at call time as the sibling
    of the fundamentals disk-cache directory (``cache/fundamentals``), so the root conftest's
    per-test redirect of that directory covers this file too."""
    from data.market_data import _fund_disk_dir

    return Path(_fund_disk_dir()).parent / "fmp_dividends_calendar.json"


def parse_rows(payload: Any) -> Optional[List[Dict[str, Any]]]:
    """Rows ``{"symbol", "date" (ISO, or None when unparseable)}`` of a calendar
    payload, or None (unknown) when the payload is not a list, is empty, has no
    attributable row (renamed field, error dicts), or has ``_ROW_CAP_SUSPECT``
    rows or more (possibly truncated). An 8-day window is never legitimately
    empty, so an empty answer is never a known empty window. The amount is deliberately not read: a
    zero or blank amount on the calendar is not evidence of no dividend."""
    if not isinstance(payload, list):
        return None
    if len(payload) >= _ROW_CAP_SUSPECT:
        logger.warning("dividends-calendar: %d rows (cap %d) may be truncated; dividend check unknown",
                       len(payload), _ROW_CAP_SUSPECT)
        return None
    if not payload:
        logger.warning("dividends-calendar: empty answer; dividend check unknown")
        return None
    out: List[Dict[str, Any]] = []
    unattributed = 0
    for row in payload:
        sym = str(row.get("symbol") or "").upper().strip() if isinstance(row, dict) else ""
        if not sym:
            unattributed += 1
            continue
        try:
            ex: Optional[str] = date.fromisoformat(str(row.get("date")).strip()[:10]).isoformat()
        except ValueError:
            ex = None
        out.append({"symbol": sym, "date": ex})
    if unattributed:
        logger.warning("dividends-calendar: %d row(s) without a symbol cannot be attributed; "
                       "those symbols rely on the weekly full check", unattributed)
    if not out:
        logger.warning("dividends-calendar: %d row(s), none attributable; dividend check unknown",
                       len(payload))
        return None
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
        if not isinstance(rows, list) or not rows:
            return None  # an empty stored window is unknown, never trusted
        clean: List[Dict[str, Any]] = []
        for r in rows:
            if not isinstance(r, dict) or not r.get("symbol"):
                return None
            ex = r.get("date")
            if ex is not None:
                ex = date.fromisoformat(str(ex)).isoformat()
            clean.append({"symbol": str(r["symbol"]), "date": ex})
        return clean
    except Exception as exc:  # noqa: BLE001 - a bad file is a miss
        logger.debug("dividends-calendar disk read failed: %s", exc)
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
        logger.debug("dividends-calendar disk write failed: %s", exc)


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
            payload = fmp_client.dividends_calendar(start.isoformat(), today.isoformat())
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6: unknown, never a crash
            logger.warning("dividends-calendar fetch failed (%s); dividend check unknown for %d s",
                           exc, int(_RETRY_SECONDS))
            _STATE["fail_until"] = _monotonic() + _RETRY_SECONDS
            return None
        rows = parse_rows(payload)
        if rows is None:
            logger.warning("dividends-calendar answer unusable (%s); dividend check unknown for %d s",
                           type(payload).__name__, int(_RETRY_SECONDS))
            _STATE["fail_until"] = _monotonic() + _RETRY_SECONDS
            return None
        _STATE["mem"] = {"et_date": today.isoformat(), "from": start.isoformat(), "rows": rows}
        _write_disk(today, start, rows)
        return rows
    finally:
        _LOCK.release()


def day_rows(today: date, *, allow_fetch: bool = True) -> Optional[Tuple[date, List[Dict[str, Any]]]]:
    """``(window_start, rows)`` of the day's calendar (rows ``{"symbol", "date"
    (ISO or None)}``), or None = unknown. One vendor request per ET date, however
    many ledgers or callers ask. ``allow_fetch=False`` reads only memory or disk
    and never waits on a fetch in flight. Never raises."""
    try:
        start = window_start(today)
        rows = _day_rows(today, start, allow_fetch)
        return None if rows is None else (start, rows)
    except Exception as exc:  # noqa: BLE001 - unknown, never a crash
        logger.debug("dividend day_rows(%s) failed: %s", today, exc)
        return None


def reset_cache() -> None:
    """Forget the day's calendar and the failure memo (tests)."""
    with _LOCK:
        _STATE.clear()
