"""Extended-hours session tags for the Paper Broker read API.

Two jobs, both read-only:

* **Row enrichment.** :func:`enrich_orders`, :func:`enrich_positions` and
  :func:`enrich_closed_trades` add the session fields of
  ``webapp/src/api/types.ts`` (``PaperBrokerOrder.session`` /
  ``session_source`` / ``ext_quote``; ``entry_session`` /
  ``entry_session_source`` / ``entry_ext_quote`` on positions and closed
  trades; ``exit_session`` / ``exit_session_source`` / ``exit_ext_quote`` on
  closed trades) to rows the existing helpers already built.
* **The clock.** :func:`compute_session_status` is ``GET
  /pilots/paper-broker/session``: the paper session now
  (``shared.market_hours.paper_session``), its window, the live
  ``PAPER_EXT_*`` settings and today's ``ext_*`` entry-decision skips.

Session rules (CONSTRAINT #4: unknown is null, never "regular"):

* An order: ``paper_orders.order_kind`` ``ext_pre`` -> ``pre``, ``ext_post`` ->
  ``post`` (source ``order_kind``). A NULL ``order_kind`` is ``regular`` only
  when the order's timestamp is inside the regular session by the OFFLINE
  clock (weekday 09:30-16:00 ET on an NYSE trading day, 13:00 on an early
  close; source ``order_time``); otherwise, and for any other ``order_kind``
  value, null. Its ``ext_quote`` is the one in the entry snapshot whose
  ``client_order_id`` is the order's id, else null.
* An entry (position / closed trade): the entry snapshot's
  ``key_indicators_json["session"]`` (source ``entry_snapshot``); else the
  snapshot's ``client_order_id`` -> that order, resolved by the order rule
  above (source ``entry_order``); else null.
* An exit: ``exit_context_json["exit_session"]`` (source ``exit_context``);
  else null. There is no fallback.
* Every quote number goes through a finite check (NaN / inf / missing /
  non-numeric -> null); ``fill_side`` is ``"ask"`` / ``"bid"`` or null.

Performance: snapshots and orders for a whole list of rows are read with one
``IN`` query per ~500 ids, and each JSON blob is parsed once. Failure (CONSTRAINT
#6): an enrichment that cannot read the store leaves its fields null on every
row, sets ``session_error`` on each (so a failed lookup never looks like "not
recorded") and never raises.

Dependency-light: stdlib at import; ``data.paper_account_store``,
``shared.market_hours``, ``settings`` and ``sqlalchemy`` are imported lazily
inside functions (``tests/test_pilots_strategy_matrix.py`` allowlist).
"""

from __future__ import annotations

import copy
import json
import logging
import math
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_ET = ZoneInfo("America/New_York")

__all__ = [
    "SESSIONS", "SOURCES", "QUOTE_FIELDS", "CHUNK_SIZE", "CACHE_TTL_SECONDS",
    "normalize_session", "normalize_ext_quote", "order_session", "regular_by_offline_clock",
    "enrich_orders", "enrich_positions", "enrich_closed_trades",
    "compute_session_status", "clear_cache",
]

SESSIONS = ("regular", "pre", "post")
SRC_ORDER_KIND = "order_kind"
SRC_ORDER_TIME = "order_time"
SRC_ENTRY_SNAPSHOT = "entry_snapshot"
SRC_ENTRY_ORDER = "entry_order"
SRC_EXIT_CONTEXT = "exit_context"
SOURCES = (SRC_ORDER_KIND, SRC_ORDER_TIME, SRC_ENTRY_SNAPSHOT, SRC_ENTRY_ORDER, SRC_EXIT_CONTEXT)

_NUM_FIELDS = ("bid", "ask", "bid_size", "ask_size", "quote_age_s", "spread_bps",
               "limit_price", "qty_over_touch_size")
QUOTE_FIELDS = ("bid", "ask", "bid_size", "ask_size", "quote_ts", "quote_age_s",
                "spread_bps", "limit_price", "fill_side", "qty_over_touch_size")
_FILL_SIDES = ("ask", "bid")

#: Ids per ``IN (...)`` query (SQLite's bound-parameter limit is 999 on old builds).
CHUNK_SIZE = 500

CACHE_TTL_SECONDS = 15.0
SKIPS_CACHE_TTL_SECONDS = 30.0
_cache_lock = threading.Lock()
#: GET /pilots/paper-broker/session TTL cache: ``{"status": (monotonic_ts, payload)}``
#: (15 s) and ``{"skips:<ET date>": (monotonic_ts, (skips, error))}`` (30 s).
_cache: Dict[str, Tuple[float, Any]] = {}

CLOCK_SOURCE = "offline_calendar"
EXT_SKIPS_SCOPE = ("main_pipeline entry decisions only (names = distinct symbols, decisions = one "
                   "row per cycle and symbol); blocked extended exits and sleeve skips are not recorded")

_ENTRY_FIELDS = ("entry_session", "entry_session_source", "entry_ext_quote")
_ERROR_FIELD = "session_error"
_EXIT_FIELDS = ("exit_session", "exit_session_source", "exit_ext_quote")
_ORDER_FIELDS = ("session", "session_source", "ext_quote")


# ---------------------------------------------------------------------------
# pure normalizers
# ---------------------------------------------------------------------------

def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _err(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def normalize_session(value: Any) -> Optional[str]:
    """``"regular"`` / ``"pre"`` / ``"post"``, else None (unknown)."""
    return value if isinstance(value, str) and value in SESSIONS else None


def _ts_utc(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def regular_by_offline_clock(ts: Any) -> bool:
    """Whether ``ts`` falls inside the NYSE regular session by the offline
    clock: ``shared.market_hours.offline_us_market_open`` (weekday 09:30-16:00
    ET, not an NYSE holiday) plus the early-close rule ``paper_session``
    applies (13:00 ET on a half day). An unknown calendar or timestamp is
    False (fail closed: the caller reports unknown)."""
    from datetime import time as _time  # noqa: PLC0415

    from shared import market_hours as mh  # noqa: PLC0415

    t = _ts_utc(ts)
    if t is None or not mh.is_us_market_open(t):
        return False
    day = mh.et_session_date(t)
    if mh.is_nyse_trading_day(day) is not True:
        return False
    early = mh.nyse_early_close(day)
    if early is None:
        return False
    et_time = t.astimezone(_ET).time()
    if early and et_time >= _time(13, 0):
        return False
    # The close is exclusive: 16:00:00 ET sharp is already the post session.
    if et_time >= _time(16, 0):
        return False
    return True


def order_session(order_kind: Any, ts: Any) -> Tuple[Optional[str], Optional[str]]:
    """``(session, source)`` of one order: ``ext_pre``/``ext_post`` ->
    pre/post (``order_kind``); NULL -> ``regular`` (``order_time``) only when
    ``ts`` is inside the regular session by the offline clock; anything else
    -> ``(None, None)``."""
    if order_kind == "ext_pre":
        return "pre", SRC_ORDER_KIND
    if order_kind == "ext_post":
        return "post", SRC_ORDER_KIND
    if order_kind is None or order_kind == "":
        try:
            if regular_by_offline_clock(ts):
                return "regular", SRC_ORDER_TIME
        except Exception as exc:  # noqa: BLE001 -- unknown, never guessed
            logger.debug("paper sessions: offline clock unreadable: %s", exc)
    return None, None


def _quote_ts(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        return value
    return None


def normalize_ext_quote(raw: Any) -> Optional[Dict[str, Any]]:
    """The ``PaperExtQuote`` shape from a recorded quote dict, else None.

    Every number is finite or null; ``fill_side`` is ``ask``/``bid`` or null;
    ``quote_ts`` is a non-empty string or null. A missing / empty / non-dict
    quote is None (a regular fill records none)."""
    if not isinstance(raw, dict) or not raw:
        return None
    out: Dict[str, Any] = {k: _finite(raw.get(k)) for k in _NUM_FIELDS}
    out["quote_ts"] = _quote_ts(raw.get("quote_ts"))
    side = raw.get("fill_side")
    out["fill_side"] = side if side in _FILL_SIDES else None
    return {k: out[k] for k in QUOTE_FIELDS}


def _parse_json_dict(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _null(row: Dict[str, Any], fields: Iterable[str]) -> None:
    for f in fields:
        row[f] = None


# ---------------------------------------------------------------------------
# bulk store reads (one IN query per CHUNK_SIZE ids)
# ---------------------------------------------------------------------------

def _chunks(ids: List[str]) -> Iterable[List[str]]:
    for i in range(0, len(ids), CHUNK_SIZE):
        yield ids[i:i + CHUNK_SIZE]


def _columns(engine: Any, table: str, insp: Any = None) -> Optional[set]:
    """Column names of ``table``, or None when it does not exist. Pass one
    ``insp`` (a SQLAlchemy Inspector) to reuse its reflection cache."""
    from sqlalchemy import inspect  # noqa: PLC0415

    insp = insp if insp is not None else inspect(engine)
    if not insp.has_table(table):
        return None
    return {c["name"] for c in insp.get_columns(table)}


def _in_query(engine: Any, sql: str, ids: List[str]) -> List[Tuple[Any, ...]]:
    """Rows of ``sql`` (``:ids`` is an expanding IN parameter), one query per chunk."""
    from sqlalchemy import bindparam, text  # noqa: PLC0415

    stmt = text(sql).bindparams(bindparam("ids", expanding=True))
    rows: List[Tuple[Any, ...]] = []
    with engine.connect() as conn:
        for chunk in _chunks(ids):
            rows.extend(tuple(r) for r in conn.execute(stmt, {"ids": chunk}))
    return rows


class _Snap:
    """One entry snapshot, its JSON parsed once."""

    __slots__ = ("client_order_id", "session", "ext_quote")

    def __init__(self, client_order_id: Any, key_indicators_json: Any) -> None:
        self.client_order_id = str(client_order_id) if client_order_id else None
        ki = _parse_json_dict(key_indicators_json) or {}
        self.session = normalize_session(ki.get("session"))
        self.ext_quote = normalize_ext_quote(ki.get("ext_quote"))


_SNAP_SELECT = "SELECT snapshot_id, client_order_id, key_indicators_json FROM paper_entry_snapshots "


def _snapshots_by_id(engine: Any, snapshot_ids: Iterable[Any], insp: Any = None) -> Dict[str, _Snap]:
    ids = sorted({str(s) for s in snapshot_ids if s})
    if not ids or _columns(engine, "paper_entry_snapshots", insp) is None:
        return {}
    rows = _in_query(engine, _SNAP_SELECT + "WHERE snapshot_id IN :ids", ids)
    return {str(sid): _Snap(coid, ki) for sid, coid, ki in rows}


def _snapshots_by_order_id(engine: Any, order_ids: Iterable[Any], insp: Any = None) -> Dict[str, _Snap]:
    """``{client_order_id: snapshot}``; with several, one that carries a quote wins."""
    ids = sorted({str(s) for s in order_ids if s})
    if not ids or _columns(engine, "paper_entry_snapshots", insp) is None:
        return {}
    out: Dict[str, _Snap] = {}
    for _sid, coid, ki in _in_query(engine, _SNAP_SELECT + "WHERE client_order_id IN :ids", ids):
        snap = _Snap(coid, ki)
        prev = out.get(str(coid))
        if prev is None or (prev.ext_quote is None and snap.ext_quote is not None):
            out[str(coid)] = snap
    return out


def _orders_by_id(engine: Any, order_ids: Iterable[Any], insp: Any = None) -> Dict[str, Tuple[Optional[str], Any]]:
    """``{client_order_id: (order_kind, timestamp)}`` for the ids in ``paper_orders``
    (order_kind None on a DB that predates the column)."""
    ids = sorted({str(s) for s in order_ids if s})
    if not ids:
        return {}
    cols = _columns(engine, "paper_orders", insp)
    if cols is None:
        return {}
    kind = "order_kind" if "order_kind" in cols else "NULL"
    rows = _in_query(engine, f"SELECT client_order_id, {kind}, timestamp FROM paper_orders "
                             "WHERE client_order_id IN :ids", ids)
    return {str(c): (k, ts) for c, k, ts in rows}


def _open_position_snapshot_ids(engine: Any, insp: Any = None) -> Dict[Tuple[str, str], Optional[str]]:
    """``{(strategy_id, SYMBOL): entry_snapshot_id}`` for open positions (one query)."""
    from sqlalchemy import text  # noqa: PLC0415

    cols = _columns(engine, "paper_positions", insp)
    if cols is None or "entry_snapshot_id" not in cols:
        return {}
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT strategy_id, symbol, entry_snapshot_id FROM paper_positions WHERE qty != 0"
        )).fetchall()
    return {(str(sid), str(sym).upper()): (str(snap) if snap else None) for sid, sym, snap in rows if sym}


def _inspector(engine: Any) -> Any:
    """One SQLAlchemy Inspector per enrich call (it caches reflection)."""
    from sqlalchemy import inspect  # noqa: PLC0415

    return inspect(engine)


def _engine_of(store: Any) -> Any:
    if store is None:
        from data.paper_account_store import PaperAccountStore  # noqa: PLC0415

        store = PaperAccountStore(readonly=True)
    return store.engine


# ---------------------------------------------------------------------------
# entry resolution
# ---------------------------------------------------------------------------

_Resolved = Tuple[Optional[str], Optional[str], Optional[Dict[str, Any]]]


def _resolve_entries(engine: Any, snapshot_ids: List[Optional[str]], insp: Any = None) -> Dict[str, _Resolved]:
    """``{snapshot_id: (session, source, ext_quote)}`` for every id found."""
    snaps = _snapshots_by_id(engine, snapshot_ids, insp)
    need = [s.client_order_id for s in snaps.values() if s.session is None and s.client_order_id]
    orders = _orders_by_id(engine, need, insp) if need else {}
    out: Dict[str, _Resolved] = {}
    for sid, snap in snaps.items():
        if snap.session is not None:
            out[sid] = (snap.session, SRC_ENTRY_SNAPSHOT, snap.ext_quote)
            continue
        order = orders.get(snap.client_order_id) if snap.client_order_id else None
        session = order_session(order[0], order[1])[0] if order is not None else None
        out[sid] = (session, SRC_ENTRY_ORDER if session is not None else None, snap.ext_quote)
    return out


def _apply_entry(row: Dict[str, Any], resolved: Dict[str, _Resolved], snapshot_id: Any) -> None:
    session, source, quote = resolved.get(str(snapshot_id), (None, None, None)) if snapshot_id else (None, None, None)
    row["entry_session"] = session
    row["entry_session_source"] = source
    row["entry_ext_quote"] = copy.deepcopy(quote)


# ---------------------------------------------------------------------------
# public: enrichment (never raises; failure = null fields + session_error)
# ---------------------------------------------------------------------------

def enrich_orders(orders: List[Dict[str, Any]], store: Any = None) -> List[Dict[str, Any]]:
    """Add ``session`` / ``session_source`` / ``ext_quote`` / ``session_error``
    to each order dict (from ``get_full_orders``), in place."""
    for o in orders:
        _null(o, _ORDER_FIELDS + (_ERROR_FIELD,))
        o.setdefault("order_kind", None)
        o["session"], o["session_source"] = order_session(o.get("order_kind"), o.get("created_at"))
    if not orders:
        return orders
    try:
        engine = _engine_of(store)
        snaps = _snapshots_by_order_id(engine, (o.get("order_id") for o in orders), _inspector(engine))
        for o in orders:
            snap = snaps.get(str(o.get("order_id")))
            o["ext_quote"] = copy.deepcopy(snap.ext_quote) if snap is not None else None
    except Exception as exc:  # noqa: BLE001 -- quote unknown, never guessed
        logger.warning("paper sessions: order quotes unreadable: %s", exc)
        for o in orders:
            o["ext_quote"] = None
            o[_ERROR_FIELD] = f"fill quote lookup failed: {_err(exc)}"
    return orders


def enrich_positions(rows: List[Dict[str, Any]], store: Any = None, *,
                     snapshot_ids: Optional[Dict[Tuple[str, str], Optional[str]]] = None) -> List[Dict[str, Any]]:
    """Add ``entry_session`` / ``entry_session_source`` / ``entry_ext_quote`` /
    ``session_error`` to each open-position dict (keys ``strategy_id`` +
    ``symbol``), in place. ``snapshot_ids`` (``{(strategy_id, SYMBOL):
    entry_snapshot_id}``) is the caller's already-read map: when given, no
    ``paper_positions`` query is made here; None reads it."""
    for r in rows:
        _null(r, _ENTRY_FIELDS + (_ERROR_FIELD,))
    if not rows:
        return rows
    try:
        engine = _engine_of(store)
        insp = _inspector(engine)
        snap_ids = snapshot_ids if snapshot_ids is not None else _open_position_snapshot_ids(engine, insp)
        keyed = [snap_ids.get((str(r.get("strategy_id")), str(r.get("symbol") or "").upper())) for r in rows]
        resolved = _resolve_entries(engine, keyed, insp)
        for r, sid in zip(rows, keyed):
            _apply_entry(r, resolved, sid)
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper sessions: position sessions unreadable: %s", exc)
        for r in rows:
            _null(r, _ENTRY_FIELDS)
            r[_ERROR_FIELD] = f"entry session lookup failed: {_err(exc)}"
    return rows


def enrich_closed_trades(rows: List[Dict[str, Any]], store: Any = None) -> List[Dict[str, Any]]:
    """Add the entry and exit session fields and ``session_error`` to each
    closed-trade dict, in place. The exit side reads the row's own
    ``exit_context_json`` string (no fallback)."""
    for r in rows:
        _null(r, _ENTRY_FIELDS + _EXIT_FIELDS + (_ERROR_FIELD,))
        ctx = _parse_json_dict(r.get("exit_context_json")) or {}
        session = normalize_session(ctx.get("exit_session"))
        r["exit_session"] = session
        r["exit_session_source"] = SRC_EXIT_CONTEXT if session is not None else None
        r["exit_ext_quote"] = normalize_ext_quote(ctx.get("ext_quote"))
    if not rows:
        return rows
    try:
        engine = _engine_of(store)
        keyed = [r.get("entry_snapshot_id") for r in rows]
        resolved = _resolve_entries(engine, keyed, _inspector(engine))
        for r, sid in zip(rows, keyed):
            _apply_entry(r, resolved, sid)
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper sessions: closed-trade entry sessions unreadable: %s", exc)
        for r in rows:
            _null(r, _ENTRY_FIELDS)
            r[_ERROR_FIELD] = f"entry session lookup failed: {_err(exc)}"
    return rows


def null_order_fields(orders: List[Dict[str, Any]], error: str) -> List[Dict[str, Any]]:
    for o in orders:
        _null(o, _ORDER_FIELDS)
        o.setdefault("order_kind", None)
        o[_ERROR_FIELD] = error
    return orders


# ---------------------------------------------------------------------------
# public: the session clock (GET /pilots/paper-broker/session)
# ---------------------------------------------------------------------------

def clear_cache() -> None:
    """Drop every cached session payload (tests; safe in production)."""
    with _cache_lock:
        _cache.clear()


def _settings_block() -> Dict[str, Optional[float]]:
    try:
        from settings import settings  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return {"max_spread_bps": None, "limit_buffer_bps": None, "max_quote_age_seconds": None,
                "exit_limit_buffer_bps": None}
    return {
        "max_spread_bps": _finite(getattr(settings, "PAPER_EXT_MAX_SPREAD_BPS", None)),
        "limit_buffer_bps": _finite(getattr(settings, "PAPER_EXT_LIMIT_BUFFER_BPS", None)),
        "max_quote_age_seconds": _finite(getattr(settings, "PAPER_EXT_MAX_QUOTE_AGE_SECONDS", None)),
        # PAPER_EXT_EXIT_LIMIT_BUFFER_BPS arrives with PR-2: null until the field exists.
        "exit_limit_buffer_bps": _finite(getattr(settings, "PAPER_EXT_EXIT_LIMIT_BUFFER_BPS", None)),
    }


def _ext_skips(engine: Any, trading_date: str) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    """``(skips, error)``: today's ``main_pipeline`` entry decisions with an
    ``ext_*`` reason as ``[{reason, count, symbols}]`` sorted by symbols then
    count desc. ``entry_decisions`` holds one row per (cycle, symbol, strategy),
    so ``count`` is decision rows and ``symbols`` is ``COUNT(DISTINCT symbol)``.
    A missing table or ``session`` column (extended-hours decisions not recorded
    on this DB yet) is ``(None, reason)``."""
    from sqlalchemy import text  # noqa: PLC0415

    insp = _inspector(engine)
    cols = _columns(engine, "entry_decisions", insp)
    if cols is None:
        return None, "entry_decisions table not found (no entry decision recorded on this database yet)"
    if "session" not in cols:
        return None, ("entry_decisions has no session column yet (extended-hours entry decisions "
                      "are not recorded on this database)")
    scope = "AND (strategy_id = 'main_pipeline' OR strategy_id IS NULL) " if "strategy_id" in cols else ""
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT reason, COUNT(*), COUNT(DISTINCT symbol) FROM entry_decisions "
                 "WHERE trading_date = :d AND reason LIKE 'ext\\_%' ESCAPE '\\' "
                 + scope + "GROUP BY reason"),
            {"d": trading_date},
        ).fetchall()
    out = [{"reason": str(reason), "count": int(n), "symbols": int(sy)} for reason, n, sy in rows if reason]
    out.sort(key=lambda d: (-d["symbols"], -d["count"], d["reason"]))
    return out, None


def _cached_ext_skips(trading_date: str) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    key = f"skips:{trading_date}"
    t = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and t - hit[0] < SKIPS_CACHE_TTL_SECONDS:
            return copy.deepcopy(hit[1])
    try:
        engine = _engine_of(None)
        try:
            value = _ext_skips(engine, trading_date)
        finally:
            try:
                engine.dispose()  # a skips-cache miss builds its own engine: never leak the pool
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001 -- reported, never an empty list
        logger.warning("paper sessions: entry decisions unreadable: %s", exc)
        value = (None, f"entry decisions unreadable: {_err(exc)}")
    with _cache_lock:
        for k in [k for k in _cache if k.startswith("skips:") and k != key]:
            _cache.pop(k, None)
        _cache[key] = (time.monotonic(), value)
    return copy.deepcopy(value)


def _clock(now: datetime) -> Dict[str, Any]:
    """state / session / window / reason from the OFFLINE market-hours clock
    (no FMP call: ``regular_open`` is ``offline_us_market_open(now)``)."""
    from shared import market_hours as mh  # noqa: PLC0415

    out: Dict[str, Any] = {"state": "unknown", "session": None, "window_start": None,
                           "window_end": None, "reason": None}
    try:
        session = normalize_session(mh.paper_session(now, regular_open=mh.offline_us_market_open(now)))
    except Exception as exc:  # noqa: BLE001
        out["reason"] = f"session clock unreadable: {_err(exc)}"
        return out
    if session is not None:
        out["state"] = out["session"] = session
        if session in ("pre", "post"):
            try:
                window = mh.paper_session_window(now, session)
            except Exception as exc:  # noqa: BLE001
                window = None
                out["reason"] = f"session window unreadable: {_err(exc)}"
            if window is not None:
                out["window_start"], out["window_end"] = window[0].isoformat(), window[1].isoformat()
        return out
    try:
        day = mh.et_session_date(now)
        trading = mh.is_nyse_trading_day(day)
        early = mh.nyse_early_close(day) if trading else False
    except Exception as exc:  # noqa: BLE001
        out["reason"] = f"NYSE calendar unreadable: {_err(exc)}"
        return out
    if trading is None:
        out["reason"] = "NYSE holiday calendar unavailable"
        return out
    if not trading:
        out["state"] = "closed"
        out["reason"] = f"{day.isoformat()} is not an NYSE trading day"
        return out
    if early is None:
        # paper_session gives no post window when the half-day reading is unknown.
        out["reason"] = "NYSE early-close calendar unavailable (the post window cannot be placed)"
        return out
    out["state"] = "closed"
    close = "13:00" if early else "16:00"
    out["reason"] = (f"outside the paper sessions today (pre 04:00-09:30 ET, regular to {close} ET, "
                     f"post {close} ET + 4 h)")
    return out


def _build_status(now: datetime) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "generated_at": now.isoformat(),
        "state": "unknown", "session": None, "window_start": None, "window_end": None,
        "reason": None,
        "clock_source": CLOCK_SOURCE,
        "settings": _settings_block(),
        "ext_skips_today": None,
        "ext_skips_error": None,
        "ext_skips_scope": EXT_SKIPS_SCOPE,
    }
    try:
        payload.update(_clock(now))
    except Exception as exc:  # noqa: BLE001
        payload["state"], payload["session"] = "unknown", None
        payload["reason"] = f"session clock unreadable: {_err(exc)}"
    try:
        from shared.market_hours import et_session_date  # noqa: PLC0415

        payload["ext_skips_today"], payload["ext_skips_error"] = _cached_ext_skips(
            et_session_date(now).isoformat())
    except Exception as exc:  # noqa: BLE001
        payload["ext_skips_today"] = None
        payload["ext_skips_error"] = f"entry decisions unreadable: {_err(exc)}"
    return payload


def compute_session_status(now: Optional[datetime] = None) -> Dict[str, Any]:
    """``PaperSessionStatus``. Never raises. The payload is cached
    ``CACHE_TTL_SECONDS`` when ``now`` is None (the wall clock); an explicit
    ``now`` bypasses that cache (the skips have their own 30 s cache)."""
    if now is not None:
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return _build_status(now)
    t = time.monotonic()
    with _cache_lock:
        hit = _cache.get("status")
        if hit is not None and t - hit[0] < CACHE_TTL_SECONDS:
            return copy.deepcopy(hit[1])
    payload = _build_status(datetime.now(timezone.utc))
    with _cache_lock:
        _cache["status"] = (time.monotonic(), payload)
    return copy.deepcopy(payload)


def session_status_fallback(exc: BaseException) -> Dict[str, Any]:
    """The honest ``unknown`` shape for an endpoint-level failure."""
    reason = f"session status unavailable: {_err(exc)}"
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "state": "unknown", "session": None, "window_start": None, "window_end": None,
        "reason": reason,
        "clock_source": CLOCK_SOURCE,
        "settings": {"max_spread_bps": None, "limit_buffer_bps": None, "max_quote_age_seconds": None,
                     "exit_limit_buffer_bps": None},
        "ext_skips_today": None,
        "ext_skips_error": reason,
        "ext_skips_scope": EXT_SKIPS_SCOPE,
    }
