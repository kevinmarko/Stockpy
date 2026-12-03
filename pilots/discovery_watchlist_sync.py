"""Keep ``watchlist.txt`` fed from the discovery scan, and trim what it added.

Run once per daemon cycle by ``pipeline/production_steps.py::DiscoveryWatchlistStep``
(``settings.DISCOVERY_AUTO_WATCH_ENABLED``). Rules the operator set on
2026-12-01:

* **Add** every candidate of each new ``scan_candidates.json``, whatever its
  action, once per ``generated_at`` (a name deleted by hand stays deleted).
* **Remove** a name that read SELL on ``DISCOVERY_AUTO_WATCH_SELL_DAYS`` NYSE
  trading days in a row, on a cycle that reads it SELL. A measured BUY/HOLD
  resets the count, as does a gap of more than three sessions since the last
  counted SELL day; a missing or no-data reading and a non-trading day change
  nothing. A rating-auto-dropped name gets no more readings, so one whose last
  reading was SELL is removed without waiting for the count.
* **Limit** the active (not rating-auto-dropped) watchlist to
  ``DISCOVERY_AUTO_WATCH_MAX_ACTIVE`` names. A new candidate then only replaces
  a name rated the same or worse (worst to best: SELL, unscored, HOLD, BUY),
  taking SELL names first (longest streak first), oldest first within a rating;
  with only better names left it is skipped. A file already over the limit is
  trimmed in the same order.

Only names this module added can ever be removed ("managed" names), and only
while the file still lists them exactly once, under this module's own header. A
second line, a move under another header, or a claim (:func:`release`: the
webapp's Watch action, the agentic-discovery skill's "track") hands the name
back to the operator for good. Held names and names with an open paper position
are never removed; when the caller cannot tell what is held
(``protected=None``), nothing is removed at all.

The state remembers which watchlist file it manages. A run pointed at another
file, or one that finds the file missing while names are managed, does nothing.
The ``WATCHLIST`` env var does not stop any of this: the universe is the union
of the variable and the file, and this module touches only the file.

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

from pilots import watchlist_writer
from pilots.discovery import _load_candidates_file
from pilots.watchlist_writer import append_symbols, file_lock, is_valid_symbol, remove_symbols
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
#: A SELL count starts again when the last counted day is more than this many
#: NYSE sessions back (one or two unread days do not break "in a row").
_MAX_SELL_GAP_SESSIONS = 3
_REMOVAL_LOG_CAP = 500
_ACTIONS = ("BUY", "SELL", "HOLD")
_EVICTION_RANK = {"SELL": 0, None: 1, "HOLD": 2, "BUY": 3}
_ADD_RANK = {"BUY": 0, None: 1, "HOLD": 2, "SELL": 3}

# The daemon runs this on a step thread while the Pilots API (same process) may
# call release(); file_lock() on the state file adds other processes.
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
    #: True when an import waits for a later cycle: rating drops unknown, or
    #: holdings unknown at the limit.
    deferred: bool = False


class _StateUnreadable(Exception):
    pass


def default_state_path() -> Path:
    return Path(settings.OUTPUT_DIR) / _STATE_FILENAME


def _empty_state() -> Dict[str, Any]:
    return {
        "version": 1, "watchlist_path": None, "imported_generated_at": None,
        "managed": {}, "cooldown": {}, "removed": [],
    }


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


def _streak_broken(last_sell_day: Any, today: date) -> bool:
    try:
        end = nyse_session_after(date.fromisoformat(str(last_sell_day)), _MAX_SELL_GAP_SESSIONS)
    except ValueError:
        return True
    # Unknown calendar: start again rather than remove on an unproven streak.
    return end is None or today > end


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
        with file_lock(path, _LOCK):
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


class _Deferred:
    """A value, or a zero-arg callable computed at most once and only when
    :meth:`get` is first called (batch review 14, br009: the holdings and the
    rating-drop list cost several store reads and are needed only when a name
    is due for removal or a scan is to be imported). A set or None passes
    through unchanged, so None still means "unknown"."""

    __slots__ = ("_source", "_done", "_value")

    def __init__(self, source: Any) -> None:
        self._source = source
        self._done = not callable(source)
        self._value = None if callable(source) else source

    def get(self) -> Any:
        if not self._done:
            self._value = self._source()
            self._done = True
        return self._value


def sync(
    *,
    readings: Mapping[str, Optional[str]],
    protected: Any,
    excluded: Any,
    now: Optional[datetime] = None,
    watchlist_path: Optional[Path] = None,
    candidates_path: Optional[Path] = None,
    state_path: Optional[Path] = None,
    may_persist: Callable[[], bool] = lambda: True,
) -> SyncReport:
    """One cycle: release, count SELL days, remove, then import a new scan.

    ``readings`` maps symbol to this cycle's measured action (None = no data).
    ``protected`` holds every held or paper-held symbol, or None when unknown.
    ``excluded`` holds the rating-auto-dropped symbols (not counted as active),
    or None when that list could not be read: SELL-count removals still run, but
    nothing is imported, rotated out or removed for a rating drop.
    Either may instead be a zero-arg callable returning that value, evaluated
    at most once and only when this cycle has a removal or an import to decide.
    ``may_persist`` is asked again before every write.
    """
    report = SyncReport()
    protected_d, excluded_d = _Deferred(protected), _Deferred(excluded)
    now = now or datetime.now(timezone.utc)
    today = et_session_date(now)
    watchlist = watchlist_writer.resolve_watchlist_path(watchlist_path)
    resolved = os.path.realpath(watchlist)
    state_file = Path(state_path or default_state_path())
    with file_lock(state_file, _LOCK):
        try:
            state = _load_state(state_file)
        except _StateUnreadable as exc:
            report.reason = "state_unreadable"
            logger.warning("discovery auto-watch: unreadable state, nothing done (%s)", exc)
            return report
        managed: Dict[str, Dict[str, Any]] = state["managed"]
        # Another checkout's file would look like the operator deleted every name.
        if state["watchlist_path"] not in (None, resolved):
            report.reason = "watchlist_path_mismatch"
            logger.warning(
                "discovery auto-watch: %s manages %s, not %s; nothing done.",
                state_file, state["watchlist_path"], resolved,
            )
            return report
        if managed and not watchlist.exists():
            report.reason = "watchlist_missing"
            logger.warning(
                "discovery auto-watch: %s is missing while %d names are managed; nothing done.",
                resolved, len(managed),
            )
            return report
        state["watchlist_path"] = resolved
        entries = _read_watchlist(watchlist)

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
                    if entry["sell_days"] and _streak_broken(entry["sell_days"][-1], today):
                        entry["sell_days"] = []
                    entry["sell_days"].append(today.isoformat())

        if not may_persist():
            report.reason = "may_not_persist"
            return report

        # 3. Remove names that read SELL for long enough and still do, plus
        #    rating-dropped names (no more readings) that last read SELL.
        needed = int(settings.DISCOVERY_AUTO_WATCH_SELL_DAYS)
        # Only a name that could be removed makes the holdings / rating-drop
        # lists matter; with none, neither is built this cycle.
        sell_due = {
            s for s, e in managed.items()
            if len(e["sell_days"]) >= needed and _action(readings.get(s)) == "SELL"
        }
        maybe_dropped = {
            s for s, e in managed.items()
            if s not in sell_due and _action(e.get("last_action")) == "SELL"
        }
        protected_now = protected_d.get() if trading_day and (sell_due or maybe_dropped) else None
        if trading_day and protected_now is not None:
            due = {s for s in sell_due if s not in protected_now}
            excluded_now = excluded_d.get() if maybe_dropped else None
            dropped = {
                s for s in maybe_dropped
                if excluded_now is not None and s in excluded_now and s not in protected_now
            }
            if due or dropped:
                report.removed_sell = remove_symbols(
                    sorted(due | dropped), path=watchlist, empty_header_prefix=_HEADER_PREFIX,
                )
                for symbol in report.removed_sell:
                    managed.pop(symbol, None)
                    state["cooldown"][symbol] = today.isoformat()
                for names, why in ((due, f"sell_{needed}_days"), (dropped, "rating_dropped_sell")):
                    _log_removals(
                        state, [s for s in report.removed_sell if s in names], today, why,
                    )
        _save_state(state_file, state)

        # 4. Import a new scan.
        if may_persist():
            _import_scan(
                state, report, state_file=state_file, watchlist=watchlist,
                candidates_path=candidates_path, protected=protected_d,
                excluded=excluded_d, now=now, today=today,
            )
    return report


def _import_scan(
    state: Dict[str, Any],
    report: SyncReport,
    *,
    state_file: Path,
    watchlist: Path,
    candidates_path: Optional[Path],
    protected: "_Deferred",
    excluded: "_Deferred",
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
    excluded_set = excluded.get()
    if excluded_set is None:
        # Without the drop list neither the active count nor the additions are known.
        report.deferred = True
        logger.warning(
            "discovery auto-watch: rating drops unreadable; import waits for a later cycle."
        )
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
        if s not in listed and s not in excluded_set
        and (action == "BUY" or s not in state["cooldown"])
    ]

    active = listed - excluded_set
    cap = int(settings.DISCOVERY_AUTO_WATCH_MAX_ACTIVE)
    ordered = sorted(new, key=lambda s: _ADD_RANK[scan[s]])
    if len(active) + len(new) <= cap:
        to_add = ordered
    else:
        protected_set = protected.get()
        if protected_set is None:
            report.deferred = True
            logger.warning(
                "discovery auto-watch: at the %d-name limit with holdings unknown; "
                "import waits for a later cycle.", cap,
            )
            return

        def rank(symbol: str) -> int:
            return _EVICTION_RANK[_action(managed[symbol].get("last_action"))]

        # Worst first.
        evictable = sorted(
            (s for s in managed if s in active and s not in protected_set and s not in scan),
            key=lambda s: (
                rank(s),
                -len(managed[s]["sell_days"]),
                str(managed[s].get("added") or ""),
                s,
            ),
        )
        # Whatever is already over the limit goes first, then one-for-one
        # replacements of names rated the same as the newcomer or worse.
        excess = max(len(active) - cap, 0)
        evict, spare = evictable[:excess], evictable[excess:]
        room = cap - (len(active) - len(evict))
        to_add = []
        for symbol in ordered:
            if room > 0:
                room -= 1
            elif room == 0 and spare and rank(spare[0]) <= _EVICTION_RANK[scan[symbol]]:
                evict.append(spare.pop(0))
            else:
                report.over_cap.append(symbol)
                continue
            to_add.append(symbol)
        if evict:
            report.removed_cap = remove_symbols(evict, path=watchlist, empty_header_prefix=_HEADER_PREFIX)
            for symbol in report.removed_cap:
                managed.pop(symbol, None)
            _log_removals(state, report.removed_cap, today, "limit")

    # Ownership is saved BEFORE the append: if either write fails, the next cycle
    # releases an entry that is not in the file, or retries the import.
    for symbol in to_add:
        state["cooldown"].pop(symbol, None)
        managed[symbol] = {"added": today.isoformat(), "sell_days": [], "last_action": scan[symbol]}
    _save_state(state_file, state)
    if to_add:
        result = append_symbols(
            to_add, path=watchlist, label=SOURCE_LABEL, clock=lambda: now, watchlist_env="",
        )
        report.added = list(result.added)
        for symbol in result.already_present:
            managed.pop(symbol, None)
    state["imported_generated_at"] = generated_at
    _save_state(state_file, state)
