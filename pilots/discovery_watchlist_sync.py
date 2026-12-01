"""Keep ``watchlist.txt`` fed from the discovery scan, and trim what it added.

Run once per daemon cycle by ``pipeline/production_steps.py::DiscoveryWatchlistStep``
(``settings.DISCOVERY_AUTO_WATCH_ENABLED``). Rules the operator set on
2026-12-01:

* **Add** every candidate of each new ``scan_candidates.json``, whatever its
  action, once per ``generated_at`` (a name deleted by hand stays deleted).
* **Remove** a name that read SELL on ``DISCOVERY_AUTO_WATCH_SELL_DAYS`` NYSE
  trading days in a row. A measured BUY/HOLD resets the count; a missing or
  no-data reading and a non-trading day change nothing.
* **Limit** the active (not rating-auto-dropped) watchlist to
  ``DISCOVERY_AUTO_WATCH_MAX_ACTIVE`` names. An import that would pass it evicts
  SELL names first (longest streak first), then unscored, HOLD and BUY, oldest
  first.

Only names this module added can ever be removed ("managed" names), and only
while the file still lists them exactly once, under this module's own header. A
second line, a move under another header, or the webapp's Watch action
(:func:`release`) hands the name back to the operator for good. Held names and
names with an open paper position are never removed; when the caller cannot tell
what is held (``protected=None``), nothing is removed at all.

Stdlib, ``settings``, ``shared.market_hours`` and ``pilots.*`` only: the caller
gathers recommendations, holdings and rating drops.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from pilots.discovery import _load_candidates_file
from pilots.watchlist_writer import (
    DEFAULT_WATCHLIST_PATH,
    append_symbols,
    is_valid_symbol,
    remove_symbols,
)
from settings import settings
from shared.market_hours import et_session_date, is_nyse_trading_day, nyse_session_after

logger = logging.getLogger(__name__)

__all__ = ["SOURCE_LABEL", "SyncReport", "sync", "release", "default_state_path"]

#: Header label of every block this module writes; ownership is read from it.
SOURCE_LABEL = "discovery auto-watch"
_HEADER_PREFIX = f"# added via {SOURCE_LABEL} on "
_STATE_FILENAME = "discovery_watchlist_state.json"
#: An older candidates file is never imported (covers a weekend plus a holiday).
_MAX_FILE_AGE = timedelta(days=4)
#: A name removed for SELL is not re-added for this many sessions unless a new
#: scan rates it BUY.
_COOLDOWN_SESSIONS = 5
_REMOVAL_LOG_CAP = 500
_ACTIONS = ("BUY", "SELL", "HOLD")
_EVICTION_RANK = {"SELL": 0, None: 1, "HOLD": 2, "BUY": 3}
_ADD_RANK = {"BUY": 0, None: 1, "HOLD": 2, "SELL": 3}

# The daemon runs this on a step thread while the Pilots API (same process) may
# call release().
_LOCK = threading.RLock()


@dataclass
class SyncReport:
    """What one run did. ``reason`` is set when it stopped early."""

    reason: Optional[str] = None
    added: List[str] = field(default_factory=list)
    removed_sell: List[str] = field(default_factory=list)
    removed_cap: List[str] = field(default_factory=list)
    released: List[str] = field(default_factory=list)
    #: Candidates left out because the limit had no room for them.
    over_cap: List[str] = field(default_factory=list)
    #: True when an import waits for a later cycle (holdings unknown at the limit).
    deferred: bool = False


class _StateUnreadable(Exception):
    pass


def default_state_path() -> Path:
    return Path(settings.OUTPUT_DIR) / _STATE_FILENAME


def _empty_state() -> Dict[str, Any]:
    return {"version": 1, "imported_generated_at": None, "managed": {}, "cooldown": {}, "removed": []}


def _load_state(path: Path) -> Dict[str, Any]:
    """The saved state, or a fresh one when there is no file. An unreadable or
    misshapen file raises: starting over would re-add names deleted by hand."""
    if not path.exists():
        return _empty_state()
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("not a JSON object")
        state = {**_empty_state(), **obj}
        if not (isinstance(state["managed"], dict) and isinstance(state["cooldown"], dict)
                and isinstance(state["removed"], list)):
            raise ValueError("unexpected shape")
        for entry in state["managed"].values():
            if not (isinstance(entry, dict) and isinstance(entry.get("sell_days"), list)):
                raise ValueError("unexpected managed entry")
        return state
    except Exception as exc:  # noqa: BLE001
        raise _StateUnreadable(f"{path}: {type(exc).__name__}: {exc}") from exc


def _save_state(path: Path, state: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _read_watchlist(path: Path) -> List[Tuple[str, str]]:
    """``(symbol, nearest preceding comment line)`` per ticker line."""
    if not path.exists():
        return []
    header = ""
    entries: List[Tuple[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            header = stripped
            continue
        entries.append((stripped.upper(), header))
    return entries


def _owned(entries: List[Tuple[str, str]]) -> Set[str]:
    """Symbols listed exactly once, under this module's header."""
    headers: Dict[str, List[str]] = {}
    for symbol, header in entries:
        headers.setdefault(symbol, []).append(header)
    return {s for s, h in headers.items() if len(h) == 1 and h[0].startswith(_HEADER_PREFIX)}


def _action(value: Any) -> Optional[str]:
    text = value.strip().upper() if isinstance(value, str) else ""
    return text if text in _ACTIONS else None


def _in_cooldown(removed_on: Any, today: date) -> bool:
    try:
        end = nyse_session_after(date.fromisoformat(str(removed_on)), _COOLDOWN_SESSIONS)
    except ValueError:
        return False
    # Unknown calendar: stay in cooldown rather than re-add early.
    return end is None or today < end


def _log_removals(state: Dict[str, Any], symbols: Iterable[str], today: date, reason: str) -> None:
    for symbol in symbols:
        state["removed"].append({"symbol": symbol, "date": today.isoformat(), "reason": reason})
    del state["removed"][:-_REMOVAL_LOG_CAP]


def release(symbols: Iterable[str], state_path: Optional[Path] = None) -> List[str]:
    """Stop managing ``symbols`` (the operator claimed them): they can no longer
    be removed. Returns the ones that were managed. Never raises."""
    path = state_path or default_state_path()
    try:
        with _LOCK:
            state = _load_state(path)
            wanted = {str(s).strip().upper() for s in symbols}
            released = sorted(wanted & set(state["managed"]))
            for symbol in released:
                del state["managed"][symbol]
            if released:
                _save_state(path, state)
            return released
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("discovery auto-watch: could not release %s: %s", list(symbols), exc)
        return []


def sync(
    *,
    readings: Mapping[str, Optional[str]],
    protected: Optional[Set[str]],
    excluded: Set[str],
    now: Optional[datetime] = None,
    watchlist_path: Optional[Path] = None,
    candidates_path: Optional[Path] = None,
    state_path: Optional[Path] = None,
    may_persist: Callable[[], bool] = lambda: True,
) -> SyncReport:
    """One cycle: release, count SELL days, remove, then import a new scan.

    ``readings`` maps symbol to this cycle's measured action (None = no data).
    ``protected`` holds every held or paper-held symbol, or None when unknown.
    ``excluded`` holds the rating-auto-dropped symbols (not counted as active).
    ``may_persist`` is asked again before every write.
    """
    report = SyncReport()
    if settings.WATCHLIST and settings.WATCHLIST.strip():
        report.reason = "watchlist_env_set"
        logger.warning("discovery auto-watch: WATCHLIST is set, so watchlist.txt is not managed.")
        return report
    now = now or datetime.now(timezone.utc)
    today = et_session_date(now)
    watchlist = Path(watchlist_path or DEFAULT_WATCHLIST_PATH)
    state_file = Path(state_path or default_state_path())
    with _LOCK:
        try:
            state = _load_state(state_file)
        except _StateUnreadable as exc:
            report.reason = "state_unreadable"
            logger.warning("discovery auto-watch: unreadable state, nothing done (%s)", exc)
            return report
        entries = _read_watchlist(watchlist)
        managed: Dict[str, Dict[str, Any]] = state["managed"]

        # 1. Hand back anything the operator touched.
        report.released = sorted(set(managed) - _owned(entries))
        for symbol in report.released:
            del managed[symbol]

        # 2. Count SELL days (trading days only).
        trading_day = is_nyse_trading_day(today) is True
        if trading_day:
            for symbol, entry in managed.items():
                action = _action(readings.get(symbol))
                if action is None:
                    continue
                entry["last_action"] = action
                if action != "SELL":
                    entry["sell_days"] = []
                elif today.isoformat() not in entry["sell_days"]:
                    entry["sell_days"].append(today.isoformat())

        if not may_persist():
            report.reason = "may_not_persist"
            return report

        # 3. Remove names that read SELL for long enough.
        needed = int(settings.DISCOVERY_AUTO_WATCH_SELL_DAYS)
        if trading_day and protected is not None:
            due = sorted(
                s for s, e in managed.items()
                if len(e["sell_days"]) >= needed and s not in protected
            )
            if due:
                report.removed_sell = remove_symbols(due, path=watchlist)
                for symbol in report.removed_sell:
                    managed.pop(symbol, None)
                    state["cooldown"][symbol] = today.isoformat()
                _log_removals(state, report.removed_sell, today, f"sell_{needed}_days")
        _save_state(state_file, state)

        # 4. Import a new scan.
        if may_persist():
            _import_scan(
                state, report, state_file=state_file, watchlist=watchlist,
                candidates_path=candidates_path, protected=protected,
                excluded=excluded, now=now, today=today,
            )
    return report


def _import_scan(
    state: Dict[str, Any],
    report: SyncReport,
    *,
    state_file: Path,
    watchlist: Path,
    candidates_path: Optional[Path],
    protected: Optional[Set[str]],
    excluded: Set[str],
    now: datetime,
    today: date,
) -> None:
    obj = _load_candidates_file(str(candidates_path) if candidates_path else None)
    if obj is None or not isinstance(obj.get("candidates"), list):
        return
    generated_at = obj.get("generated_at")
    if not isinstance(generated_at, str) or generated_at == state["imported_generated_at"]:
        return
    try:
        stamp = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    except ValueError:
        return
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    age = now - stamp
    if age > _MAX_FILE_AGE or age < -timedelta(days=1):
        return

    scan: Dict[str, Optional[str]] = {}
    for row in obj["candidates"]:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or "").strip().upper()
        if is_valid_symbol(symbol) and symbol not in scan:
            scan[symbol] = _action(row.get("action"))
        elif symbol and not is_valid_symbol(symbol):
            logger.warning("discovery auto-watch: skipped invalid symbol %r", symbol)

    managed: Dict[str, Dict[str, Any]] = state["managed"]
    state["cooldown"] = {s: d for s, d in state["cooldown"].items() if _in_cooldown(d, today)}
    listed = {s for s, _ in _read_watchlist(watchlist)}
    new = [
        s for s, action in scan.items()
        if s not in listed and s not in excluded
        and (action == "BUY" or s not in state["cooldown"])
    ]

    active = listed - excluded
    cap = int(settings.DISCOVERY_AUTO_WATCH_MAX_ACTIVE)
    need = len(active) + len(new) - cap
    if need > 0:
        if protected is None:
            report.deferred = True
            logger.warning(
                "discovery auto-watch: at the %d-name limit with holdings unknown; "
                "import waits for a later cycle.", cap,
            )
            return
        evictable = sorted(
            (s for s in managed if s in active and s not in protected and s not in scan),
            key=lambda s: (
                _EVICTION_RANK[_action(managed[s].get("last_action"))],
                -len(managed[s]["sell_days"]),
                str(managed[s].get("added") or ""),
                s,
            ),
        )[:need]
        if evictable:
            report.removed_cap = remove_symbols(evictable, path=watchlist)
            for symbol in report.removed_cap:
                managed.pop(symbol, None)
            active -= set(report.removed_cap)
            _log_removals(state, report.removed_cap, today, "limit")

    room = max(cap - len(active), 0)
    ordered = sorted(new, key=lambda s: _ADD_RANK[scan[s]])
    to_add, report.over_cap = ordered[:room], ordered[room:]
    # Ownership is saved BEFORE the append: if either write fails, the next cycle
    # releases an entry that is not in the file, or retries the import.
    for symbol in to_add:
        state["cooldown"].pop(symbol, None)
        managed[symbol] = {"added": today.isoformat(), "sell_days": [], "last_action": scan[symbol]}
    _save_state(state_file, state)
    if to_add:
        result = append_symbols(to_add, path=watchlist, label=SOURCE_LABEL, clock=lambda: now)
        report.added = list(result.added)
        for symbol in result.already_present:
            managed.pop(symbol, None)
    state["imported_generated_at"] = generated_at
    _save_state(state_file, state)
