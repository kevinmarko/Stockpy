"""The paper-sleeves ledger: a separate paper account for the paper sleeves.

Operator decision 2026-11-30 (``.claude/paper_sleeves_ledger_implementation_plan.md``):
the forward-test sleeves (``execution/forward_test_ids.py``), the signal-module
sleeves (``execution/module_sleeve_ids.py``) and the S3 rule-arm sleeves
(``execution/rule_arm_ids.py``) MOVE from the main FMP paper account to their
own paper ledger, so they stop competing with main_pipeline for the main
account's cash and caps. From the switch date, sleeve entries open only on this
ledger; sleeve positions already on the main account wind down there (their
exits keep working); nothing is migrated.

This module is the ledger and its switch (PR 1). The sleeve runners route
through ``execution/sleeve_ledgers.py`` (PR 2): before the switch everything
trades the main account as it always did; from
``PAPER_SLEEVES_LEDGER_SWITCH_DATE`` (default 2026-12-07) sleeve entries open
here, exits go to the ledger holding the position, and the first runner cycle
records the sticky marker. Unset the date and every guard below is dormant.

How it is kept separate (the same pattern as ``execution/paper_lab_ledger.py``)
------------------------------------------------------------------------------
The sleeves ledger is the ``PaperAccountStore`` schema in its **own database**
(default ``LOCAL_DATA_ROOT/paper_sleeves.db``, resolved by
``db_config.resolve_paper_sleeves_database_url``, which refuses the main and
the lab databases). Its one ``paper_account`` row is its own cash.

* The sleeves store is built with ``ledger="sleeves"``: it accepts only paper
  sleeve ids (``is_paper_sleeve_strategy``), never starts the
  ``transactions_store`` bridge (Kelly), and refuses to open on the main or the
  lab database.
* The main store refuses a sleeve fill that OPENS or ADDS exposure once the
  switch is in effect (:func:`entries_moved`); a fill that only reduces or
  closes an existing main position still books there. A flip through zero
  counts as opening and is refused (a runner splits it).
* The switch is keyed to the ET session date and is sticky: the first cycle on
  or after the date records a marker (:func:`mark_switched`, a UTC instant) in
  the MAIN database's ``paper_ledger_switches`` table; after that, moving the
  date later or clearing it cannot reopen main entries.

Paper only. Nothing here touches real money, Robinhood, the execution queue or
credentials. Every function returns ``None`` / an honest status instead of
raising (CONSTRAINT #6), except where noted.

This module is the only place a sleeves store or broker is opened; never build
a sleeves URL or pass ``ledger="sleeves"`` by hand.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from settings import settings

logger = logging.getLogger(__name__)

LEDGER = "sleeves"

#: Main-database table holding the sticky switch marker (own metadata, never
#: created by ``create_all`` on the paper Base).
SWITCH_TABLE = "paper_ledger_switches"

#: In-process cache of switch markers already read as present, keyed by the
#: main database URL (password hidden). A marker never goes away, so once one
#: is seen the guard skips the database read for the rest of the process.
_MARKERS_SEEN: Dict[str, Dict[str, Any]] = {}
_MARKERS_LOCK = threading.Lock()

#: Last good "no marker recorded" read per main database (same key), as a
#: ``time.monotonic()`` stamp. Used only while the switch date is UNSET: a read
#: younger than :data:`_NO_MARKER_TTL_SECONDS` is reused without touching the
#: database, and a read that FAILS reuses the last good answer whatever its age
#: (a marker is written only by :func:`mark_switched`, which needs the date
#: set, so a transient read error must not block sleeve entries while the
#: switch is dormant). Never consulted once the date is set.
_NO_MARKER_SEEN: Dict[str, float] = {}
_NO_MARKER_TTL_SECONDS = 60.0

#: Why sleeve entries are refused on main (:func:`entries_moved_reason`).
MOVED_BY_DATE = "date"
MOVED_BY_MARKER = "marker"
MOVED_UNREADABLE = "unreadable"


# ---------------------------------------------------------------------------
# Where the ledger lives
# ---------------------------------------------------------------------------

def resolve_paper_sleeves_database_url() -> Tuple[Optional[str], Optional[str]]:
    """``(url, None)`` or ``(None, reason)``; see ``db_config``. A module-level
    name so the root conftest can redirect it per test."""
    from data import paper_account_store as _pas
    from db_config import resolve_paper_sleeves_database_url as _resolve

    # The main URL as the paper store sees it (the conftest redirects that one).
    return _resolve(_pas.resolve_database_url())


def main_paper_database_url() -> str:
    """The MAIN paper ledger's URL as the paper store resolves it."""
    from data import paper_account_store as _pas

    return _pas.resolve_database_url()


def is_main_database(db_url: Any) -> bool:
    """Whether ``db_url`` is the MAIN paper ledger (None, or the database the
    paper store resolves): only then is the paper-sleeves ledger its
    companion. A caller that passed another database (a test, an archive, a
    copy) reads that database alone, never the production sleeves ledger
    (batch review 15, br017). An unresolvable or unparsable URL is not main."""
    if db_url is None:
        return True
    try:
        from sqlalchemy.engine import make_url

        from db_config import same_database

        main = main_paper_database_url()
        if str(db_url) == str(main):
            return True
        make_url(str(db_url))
        make_url(str(main))
        return bool(same_database(str(db_url), str(main)))
    except Exception as exc:  # noqa: BLE001 -- an explicit other database: main only
        # Still False (br017), but loud: after the switch a reader that lands
        # here silently drops the sleeves ledger and undercounts.
        logger.warning(
            "paper sleeves ledger: could not tell whether %r is the main database "
            "(%s: %s); treating it as another database, so the sleeves ledger is not read",
            str(db_url), type(exc).__name__, exc)
        return False


def is_main_store(store: Any) -> bool:
    """:func:`is_main_database` for a store: None (the caller builds the
    default main store) is main; a store is main only when its resolved
    ``_db_url`` is (an object without one, e.g. a test fake, is not)."""
    if store is None:
        return True
    url = getattr(store, "_db_url", None)
    if not isinstance(url, str) or not url:
        return False
    return is_main_database(url)


def ledger_enabled() -> bool:
    """False only when the ledger is switched off on purpose. When True, a None
    URL from :func:`sleeves_ledger_url` means it could not be resolved."""
    return bool(getattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", True))


def sleeves_ledger_url() -> Tuple[Optional[str], Optional[str]]:
    """``(url, None)`` for the sleeves ledger's database, or ``(None, reason)``
    when the ledger is disabled or has no safe database. Never raises."""
    if not ledger_enabled():
        return None, "sleeves ledger disabled (PAPER_SLEEVES_LEDGER_ENABLED=false)"
    try:
        return resolve_paper_sleeves_database_url()
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("paper sleeves ledger: could not resolve its database: %s", type(exc).__name__)
        return None, f"sleeves ledger unavailable: {type(exc).__name__}"


def starting_cash() -> float:
    """``settings.PAPER_SLEEVES_STARTING_CASH`` (validated > 0 by settings)."""
    return float(settings.PAPER_SLEEVES_STARTING_CASH)


def open_sleeves_store(*, readonly: bool = False, shared_engine: bool = False) -> Optional[Any]:
    """A ``PaperAccountStore`` on the sleeves ledger, or None (logged) when the
    ledger is disabled, unavailable or fails to open.

    A write-mode open creates the database and seeds its cash with
    ``PAPER_SLEEVES_STARTING_CASH`` the first time (never re-seeds). A
    read-only open of a database that does not exist yet returns None."""
    url, reason = sleeves_ledger_url()
    if url is None:
        logger.info("paper sleeves ledger not opened: %s", reason)
        return None
    try:
        from data.paper_account_store import PaperAccountStore

        if readonly and not _database_exists(url):
            logger.info("paper sleeves ledger not opened: not created yet")
            return None
        return PaperAccountStore(
            url, readonly=readonly, shared_engine=shared_engine,
            ledger=LEDGER, starting_cash=starting_cash(),
        )
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("paper sleeves ledger: could not open its store: %s: %s", type(exc).__name__, exc)
        return None


def open_sleeves_broker(*, quote_book: Any = None) -> Optional[Any]:
    """An ``FMPPaperBroker`` on the sleeves ledger, or None (logged). Pass the
    cycle's shared ``ExtendedQuoteBook`` so extended-hours fills price off the
    same quotes as every other paper sleeve (no extra FMP call)."""
    url, reason = sleeves_ledger_url()
    if url is None:
        logger.info("paper sleeves broker not opened: %s", reason)
        return None
    try:
        from execution.fmp_paper_broker import FMPPaperBroker

        return FMPPaperBroker(url, quote_book=quote_book, ledger=LEDGER,
                              starting_cash=starting_cash())
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("paper sleeves ledger: could not open its broker: %s: %s", type(exc).__name__, exc)
        return None


# ---------------------------------------------------------------------------
# Readers: one sleeve's history across both ledgers
# ---------------------------------------------------------------------------

#: Ledger names and their order in pooled reads (F4: main first on ties).
MAIN_LEDGER = "main"
LEDGER_ORDER = {MAIN_LEDGER: 0, LEDGER: 1}


class SleevesLedgerUnreadable(RuntimeError):
    """The switch is in effect but the sleeves ledger cannot be read: a pooled
    read would undercount, so it fails instead (callers already turn a raised
    read into "data unavailable")."""


def ledger_rank(ledger: Any) -> int:
    """Sort rank of a ledger name in pooled reads (main first, unknown last)."""
    return LEDGER_ORDER.get(str(ledger or MAIN_LEDGER), 9)


def sleeves_reader_store(*, main_engine: Any = None, shared_engine: bool = True) -> Optional[Any]:
    """A READ-ONLY ``PaperAccountStore`` on the sleeves ledger for a reader that
    pools a sleeve's history across both ledgers, or None when there is
    nothing to read (the ledger was never created, or is off / unavailable
    while the switch is not in effect: before it every sleeve row is on main).

    Once the switch is in effect (date reached or marker recorded, read on
    ``main_engine`` when given) an unavailable sleeves ledger raises
    :class:`SleevesLedgerUnreadable` instead: the reader must report "data
    unavailable", never a main-only undercount (CONSTRAINT #6)."""
    url = sleeves_reader_url(main_engine=main_engine)
    if url is None:
        return None
    try:
        from data.paper_account_store import PaperAccountStore

        return PaperAccountStore(url, readonly=True, shared_engine=shared_engine,
                                 ledger=LEDGER, starting_cash=starting_cash())
    except Exception as exc:  # noqa: BLE001
        why = f"{type(exc).__name__}: {exc}"
    if _switch_in_effect(main_engine):
        raise SleevesLedgerUnreadable(f"paper-sleeves ledger unreadable after the switch: {why}")
    logger.debug("paper sleeves ledger: not read (%s)", why)
    return None


def sleeves_reader_url(*, main_engine: Any = None) -> Optional[str]:
    """The sleeves ledger's database URL for a pooled READ (raw-SQL readers),
    or None when there is nothing to read; raises
    :class:`SleevesLedgerUnreadable` once the switch is in effect and the
    ledger is unavailable (see :func:`sleeves_reader_store`)."""
    url, reason = sleeves_ledger_url()
    try:
        if url is not None and _database_exists(url):
            return url
        why = reason or "paper-sleeves ledger database missing"
    except Exception as exc:  # noqa: BLE001
        why = f"{type(exc).__name__}: {exc}"
    # Nothing to read: fine before the switch, an undercount after it.
    if _switch_in_effect(main_engine):
        raise SleevesLedgerUnreadable(f"paper-sleeves ledger unreadable after the switch: {why}")
    logger.debug("paper sleeves ledger: not read (%s)", why)
    return None


def _switch_in_effect(main_engine: Any = None) -> bool:
    """Whether sleeve entries have moved (date reached, or the marker is
    recorded), for a READER: never creates the main database (a read-only
    engine on an existing file when no engine is given). An unreadable marker
    leaves the decision to the date (logged)."""
    if switch_date_reached():
        return True
    with _MARKERS_LOCK:
        if _MARKERS_SEEN:
            return True
    if main_engine is not None:
        try:
            main_url = main_engine.url.render_as_string(hide_password=False)
            if not _database_exists(main_url):
                return False  # no main database yet: no marker
            return _marker_row(main_engine) is not None
        except Exception as exc:  # noqa: BLE001
            # A reader cannot tell: the date (above) still decides. Only a
            # date moved later after the switch could then undercount.
            logger.warning("paper sleeves ledger: switch marker unreadable for a reader (%s)",
                           type(exc).__name__)
            return False
    try:
        from data import paper_account_store as _pas
        from db_config import create_readonly_db_engine

        main_url = _pas.resolve_database_url()
        if not _database_exists(main_url):
            return False
        engine = create_readonly_db_engine(main_url)
    except Exception:  # noqa: BLE001 -- as above: the date decides
        return False
    try:
        return _marker_row(engine) is not None
    except Exception:  # noqa: BLE001
        return False
    finally:
        _dispose(engine)


def reader_stores(main_store: Any = None, *, shared_engine: bool = True) -> List[Tuple[str, Any]]:
    """``[("main", store), ("sleeves", store)]`` for a pooled sleeve read: the
    given (or a new read-only) main store, plus the sleeves ledger when there
    is one (:func:`sleeves_reader_store`, which raises once the switch is in
    effect and the ledger cannot be read) and the main store is the main
    paper ledger (:func:`is_main_store`)."""
    if main_store is None:
        from data.paper_account_store import PaperAccountStore

        main_store = PaperAccountStore(readonly=True, shared_engine=shared_engine)
    out: List[Tuple[str, Any]] = [(MAIN_LEDGER, main_store)]
    if not is_main_store(main_store):  # another database: no production sleeves (br017)
        return out
    sl = sleeves_reader_store(main_engine=getattr(main_store, "engine", None),
                              shared_engine=shared_engine)
    if sl is not None:
        out.append((LEDGER, sl))
    return out


def pooled_rows(method: str, *args: Any, main_store: Any = None, stores: Any = None,
                **kwargs: Any) -> List[Dict[str, Any]]:
    """``store.<method>(*args, **kwargs)`` (a list of row dicts) on every
    ledger, each row a copy tagged ``"ledger"``; main's rows first. Raises
    on any read error (the caller fails closed)."""
    out: List[Dict[str, Any]] = []
    for lg, st in (stores if stores is not None else reader_stores(main_store)):
        for r in getattr(st, method)(*args, **kwargs) or []:
            row = dict(r)
            row["ledger"] = lg
            out.append(row)
    return out


def ensure_sleeves_ledger() -> bool:
    """Create the sleeves database and seed its cash if it does not exist yet
    (called once at daemon start). Places no orders. True when the ledger is
    open after the call. Never raises."""
    store = open_sleeves_store()
    if store is None:
        return False
    _release(store)
    return True


# ---------------------------------------------------------------------------
# Audited starting-cash change (before the ledger has traded)
# ---------------------------------------------------------------------------

def _audit_table():
    """The audit table, on its OWN metadata so ``create_all`` on the main
    paper Base never creates it anywhere else."""
    from sqlalchemy import (
        Column,
        DateTime,
        Float,
        Integer,
        MetaData,
        String,
        Table,
        Text,
    )

    md = MetaData()
    return Table(
        "paper_sleeves_cash_changes", md,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("changed_at", DateTime, nullable=False),
        Column("actor", String(100), nullable=False),
        Column("old_cash", Float, nullable=True),
        Column("new_cash", Float, nullable=False),
        Column("reason", Text, nullable=False),
    )


def _activity_counts(conn) -> Dict[str, int]:
    from sqlalchemy import text

    return {
        table: int(conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar() or 0)  # nosec B608 -- fixed names
        for table in ("paper_orders", "paper_positions", "paper_closed_trades")
    }


def set_starting_cash(new_cash: Any, *, actor: str, reason: str,
                      now: Optional[datetime] = None) -> Dict[str, Any]:
    """Set the sleeves ledger's cash to ``new_cash``, only while it has never
    traded. Returns ``{"ok": bool, "reason": str, "old_cash", "new_cash"}``.
    Never raises; every refusal says why and changes nothing.

    Refused when the ledger is disabled or has no safe database, ``new_cash``
    is not a finite number > 0, ``actor`` or ``reason`` is empty, or the ledger
    has any order (even a rejected one), position or closed trade. The setting
    PAPER_SLEEVES_STARTING_CASH is not changed (it only seeds a NEW ledger)."""
    def refuse(msg: str, old: Optional[float] = None) -> Dict[str, Any]:
        logger.warning("paper sleeves ledger: starting cash not changed: %s", msg)
        return {"ok": False, "reason": msg, "old_cash": old, "new_cash": None}

    try:
        value = float(new_cash)
    except (TypeError, ValueError):
        return refuse(f"new cash {new_cash!r} is not a number")
    if not (math.isfinite(value) and value > 0.0):
        return refuse(f"new cash must be a finite number > 0, got {new_cash!r}")
    actor = str(actor or "").strip()
    reason = str(reason or "").strip()
    if not actor:
        return refuse("an actor (who is making the change) is required")
    if not reason:
        return refuse("a reason is required")

    store = open_sleeves_store()
    if store is None:
        _, why = sleeves_ledger_url()
        return refuse(why or "sleeves ledger could not be opened")
    try:
        from sqlalchemy import text

        audit = _audit_table()
        audit.metadata.create_all(store.engine)
        when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
        with store.engine.begin() as conn:
            counts = _activity_counts(conn)
            row = conn.execute(text("SELECT cash_balance FROM paper_account WHERE id = 1")).first()
            old = float(row[0]) if row is not None and row[0] is not None else None
            if any(counts.values()):
                return refuse(
                    "the sleeves ledger has already traded ("
                    + ", ".join(f"{n} {t}" for t, n in counts.items() if n)
                    + "); its cash can no longer be changed", old)
            if row is None:
                return refuse("the sleeves ledger has no account row", old)
            conn.execute(text("UPDATE paper_account SET cash_balance = :v WHERE id = 1"), {"v": value})
            conn.execute(audit.insert().values(
                changed_at=when, actor=actor[:100], old_cash=old, new_cash=value, reason=reason))
        logger.info("paper sleeves ledger: starting cash changed %s -> %s by %s", old, value, actor)
        return {"ok": True, "reason": (
                    "changed; PAPER_SLEEVES_STARTING_CASH itself is unchanged (it only seeds a new ledger)"),
                "old_cash": old, "new_cash": value}
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        return refuse(f"{type(exc).__name__}: {exc}")
    finally:
        _release(store)


def cash_changes() -> List[Dict[str, Any]]:
    """The audit rows, oldest first (``[]`` when none or the ledger is unreadable)."""
    store = open_sleeves_store(readonly=True)
    if store is None:
        return []
    try:
        from sqlalchemy import inspect, select

        if not inspect(store.engine).has_table("paper_sleeves_cash_changes"):
            return []
        audit = _audit_table()
        with store.engine.connect() as conn:
            rows = conn.execute(select(audit).order_by(audit.c.id)).mappings().all()
        return [{**dict(r), "changed_at": r["changed_at"].isoformat() if r["changed_at"] else None}
                for r in rows]
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper sleeves ledger: could not read cash changes: %s", exc)
        return []
    finally:
        _release(store)


# ---------------------------------------------------------------------------
# The switch: ET session date + sticky marker in the main database
# ---------------------------------------------------------------------------

def switch_date() -> Optional[date]:
    """``PAPER_SLEEVES_LEDGER_SWITCH_DATE`` as a date, or None when unset or
    unreadable (dormant)."""
    raw = getattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", None)
    if raw is None or not str(raw).strip():
        return None
    try:
        return date.fromisoformat(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning("paper sleeves ledger: PAPER_SLEEVES_LEDGER_SWITCH_DATE %r is not a date", raw)
        return None


def _session_date(now: Optional[datetime]) -> date:
    from shared.market_hours import et_session_date

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return et_session_date(now)


def switch_date_reached(now: Optional[datetime] = None) -> bool:
    """True when the switch date is set and ``now``'s ET session is on or after it."""
    sd = switch_date()
    return sd is not None and _session_date(now) >= sd


def _switch_table():
    from sqlalchemy import Column, DateTime, MetaData, String, Table

    md = MetaData()
    return Table(
        SWITCH_TABLE, md,
        Column("ledger", String(20), primary_key=True),
        Column("switched_at", DateTime, nullable=False),   # naive UTC
        Column("session_date", String(10), nullable=False),
        Column("switch_date", String(10), nullable=False),
        Column("actor", String(100), nullable=False),
        # The wall clock when the row was inserted (naive UTC). ``switched_at``
        # is the caller's ``now``; this is when the insert really happened,
        # so ``--status`` and the study amendments can show both (PR 2).
        Column("recorded_at", DateTime, nullable=True),
    )


def _wall_clock_utc() -> datetime:
    """The real time (UTC). Module level so tests can pin it."""
    return datetime.now(timezone.utc)


def _main_engine() -> Any:
    from data import paper_account_store as _pas
    from db_config import create_db_engine

    return create_db_engine(_pas.resolve_database_url())


def _engine_key(engine: Any) -> str:
    try:
        return engine.url.render_as_string(hide_password=True)
    except Exception:  # noqa: BLE001
        return str(id(engine))


def _marker_row(engine: Any) -> Optional[Dict[str, Any]]:
    """The stored marker, or None when there is none. Raises on a database
    error (callers decide how to fail)."""
    from sqlalchemy import inspect

    if not inspect(engine).has_table(SWITCH_TABLE):
        return None
    from sqlalchemy import text

    with engine.connect() as conn:
        # SELECT * so a table created before ``recorded_at`` existed still reads.
        row = conn.execute(text(f"SELECT * FROM {SWITCH_TABLE} WHERE ledger = :l"),  # nosec B608 -- fixed name
                           {"l": LEDGER}).mappings().first()
    if row is None:
        return None
    row = dict(row)
    for col in ("switched_at", "recorded_at"):
        v = row.get(col)
        if isinstance(v, str):
            try:
                row[col] = datetime.fromisoformat(v)
            except ValueError:
                row[col] = None

    def _iso(ts: Any) -> Optional[str]:
        if isinstance(ts, datetime) and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.isoformat() if isinstance(ts, datetime) else None

    return {
        "ledger": row["ledger"],
        "switched_at_utc": _iso(row["switched_at"]),
        # None on a table created before the column existed (never live).
        "recorded_at_utc": _iso(row.get("recorded_at")),
        "session_date": row["session_date"],
        "switch_date": row["switch_date"],
        "actor": row["actor"],
    }


def switch_marker(*, engine: Any = None) -> Optional[Dict[str, Any]]:
    """The sticky switch marker in the main database (``switched_at_utc`` is
    the honest switch instant), or None when none is recorded or it cannot be
    read (logged). Cached in-process once seen."""
    own = engine is None
    try:
        engine = engine if engine is not None else _main_engine()
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper sleeves ledger: main database unavailable for the switch marker: %s", exc)
        return None
    key = _engine_key(engine)
    with _MARKERS_LOCK:
        cached = _MARKERS_SEEN.get(key)
    if cached is not None:
        if own:
            _dispose(engine)
        return dict(cached)
    try:
        row = _marker_row(engine)
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper sleeves ledger: could not read the switch marker: %s", exc)
        return None
    finally:
        if own:
            _dispose(engine)
    if row is not None:
        with _MARKERS_LOCK:
            _MARKERS_SEEN[key] = dict(row)
    return row


def entries_moved_reason(now: Optional[datetime] = None, *, engine: Any = None) -> Optional[str]:
    """Why paper-sleeve ENTRIES belong to the sleeves ledger now, or None when
    they still trade on main (dormant): :data:`MOVED_BY_DATE` (the switch date
    is set and ``now``'s ET session is on or after it), :data:`MOVED_BY_MARKER`
    (the sticky switch marker is recorded in the main database) or
    :data:`MOVED_UNREADABLE` (the marker could not be read and there is no good
    earlier answer to reuse: fail closed).

    ``engine`` is the MAIN database's engine (a main store passes its own).
    While the date is unset, a good "no marker" read is reused for
    :data:`_NO_MARKER_TTL_SECONDS` without a database read, and a failed read
    reuses the last good "no marker" answer (whatever its age) instead of
    blocking entries; only a process that never read the marker successfully
    fails closed. Never raises."""
    if switch_date_reached(now):
        return MOVED_BY_DATE
    date_unset = switch_date() is None
    own = engine is None
    try:
        engine = engine if engine is not None else _main_engine()
    except Exception as exc:  # noqa: BLE001 -- fail closed
        logger.error("paper sleeves ledger: main database unavailable; sleeve entries on main refused: %s", exc)
        return MOVED_UNREADABLE
    key = _engine_key(engine)
    try:
        with _MARKERS_LOCK:
            if key in _MARKERS_SEEN:
                return MOVED_BY_MARKER
            last_good = _NO_MARKER_SEEN.get(key) if date_unset else None
        if last_good is not None and time.monotonic() - last_good < _NO_MARKER_TTL_SECONDS:
            return None
        try:
            row = _marker_row(engine)
        except Exception as exc:  # noqa: BLE001
            if last_good is not None:
                logger.warning("paper sleeves ledger: switch marker read failed (%s); the switch "
                               "date is unset, reusing the last good 'no marker' read", exc)
                return None
            logger.error("paper sleeves ledger: switch marker unreadable; sleeve entries on main "
                         "refused: %s", exc)
            return MOVED_UNREADABLE
    finally:
        if own:
            _dispose(engine)
    with _MARKERS_LOCK:
        if row is None:
            _NO_MARKER_SEEN[key] = time.monotonic()
            return None
        _MARKERS_SEEN[key] = dict(row)
        _NO_MARKER_SEEN.pop(key, None)
    return MOVED_BY_MARKER


def entries_moved(now: Optional[datetime] = None, *, engine: Any = None) -> bool:
    """Whether paper-sleeve ENTRIES belong to the sleeves ledger now
    (:func:`entries_moved_reason` is not None). Never raises."""
    return entries_moved_reason(now, engine=engine) is not None


def mark_switched(now: Optional[datetime] = None, *, actor: str,
                  engine: Any = None) -> Dict[str, Any]:
    """Record the sticky switch marker (insert-once) in the main database.
    Called by the first sleeve-runner cycle on or after the switch date.

    Returns ``{"ok": bool, "reason": str, "marker": dict | None}``. Refused
    (nothing written) while the date is unset or not reached. A marker that
    already exists is returned unchanged (``ok`` True): its instant is the
    switch, never a later call's. Never raises."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    sd = switch_date()
    if sd is None:
        return {"ok": False, "reason": "PAPER_SLEEVES_LEDGER_SWITCH_DATE is not set", "marker": None}
    session = _session_date(now)
    if session < sd:
        return {"ok": False, "reason": f"switch date {sd.isoformat()} not reached (ET session "
                f"{session.isoformat()})", "marker": None}
    actor = (str(actor or "").strip() or "unknown")[:100]
    own = engine is None
    try:
        engine = engine if engine is not None else _main_engine()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"main database unavailable: {type(exc).__name__}", "marker": None}
    try:
        from sqlalchemy.exc import IntegrityError

        from sqlalchemy import inspect as _inspect

        table = _switch_table()
        table.metadata.create_all(engine)
        existing = _marker_row(engine)
        if existing is None:
            values = dict(ledger=LEDGER,
                          switched_at=now.astimezone(timezone.utc).replace(tzinfo=None),
                          session_date=session.isoformat(), switch_date=sd.isoformat(), actor=actor)
            cols = {c["name"] for c in _inspect(engine).get_columns(SWITCH_TABLE)}
            if "recorded_at" in cols:
                values["recorded_at"] = _wall_clock_utc().astimezone(timezone.utc).replace(tzinfo=None)
            try:
                with engine.begin() as conn:
                    conn.execute(table.insert().values(**values))
                logger.info("paper sleeves ledger: switch marker recorded at %s by %s",
                            now.astimezone(timezone.utc).isoformat(), actor)
            except IntegrityError:
                pass  # another process recorded it first; read theirs
            existing = _marker_row(engine)
        if existing is None:
            return {"ok": False, "reason": "switch marker not readable after insert", "marker": None}
        with _MARKERS_LOCK:
            _MARKERS_SEEN[_engine_key(engine)] = dict(existing)
            _NO_MARKER_SEEN.pop(_engine_key(engine), None)
        return {"ok": True, "reason": "recorded", "marker": existing}
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.error("paper sleeves ledger: could not record the switch marker: %s", exc)
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"[:200], "marker": None}
    finally:
        if own:
            _dispose(engine)


def switch_overdue_warning(now: Optional[datetime] = None, *, engine: Any = None) -> Optional[str]:
    """A warning when the switch date has passed (ET session) but no switch
    marker is recorded yet, else None. The daemon logs it at start: the
    sleeve runners record the marker on their first cycle on or after the
    date, so a past date with no marker means no sleeve runner has run since
    (or the ledger is unavailable). Never raises."""
    try:
        sd = switch_date()
        if sd is None or not switch_date_reached(now):
            return None
        marker = switch_marker(engine=engine)
        if marker is not None:
            return None
        url, reason = sleeves_ledger_url()
        tail = "" if url is not None else f"; the sleeves ledger is unavailable ({reason})"
        return (f"PAPER_SLEEVES_LEDGER_SWITCH_DATE {sd.isoformat()} has passed but no switch "
                "marker is recorded in the main database: no sleeve runner has switched yet. "
                "Sleeve entries are refused on the main account and go to the sleeves ledger "
                f"from the next sleeve cycle{tail}. Check: python scripts/paper_sleeves_ledger.py "
                "--status")
    except Exception as exc:  # noqa: BLE001 -- a status helper never raises
        return f"paper sleeves ledger: switch state unreadable at start ({type(exc).__name__})"


def reset_marker_cache() -> None:
    """Forget the in-process marker cache (tests)."""
    with _MARKERS_LOCK:
        _MARKERS_SEEN.clear()
        _NO_MARKER_SEEN.clear()


def opens_exposure(current_qty: Any, side: str, qty: Any) -> bool:
    """Whether a fill of ``qty`` on ``side`` against a position of
    ``current_qty`` opens or adds exposure. Only a fill that reduces an
    existing position without crossing zero is not opening; a flip through
    zero is opening. An unreadable quantity counts as opening (fail closed)."""
    eps = 1e-9
    try:
        cur = float(current_qty or 0.0)
        q = float(qty)
    except (TypeError, ValueError):
        return True
    if not (math.isfinite(cur) and math.isfinite(q)):
        return True
    side = str(side or "").lower().strip()
    if side == "buy":
        return not (cur < -eps and q <= -cur + eps)
    if side == "sell":
        return not (cur > eps and q <= cur + eps)
    return True


def main_entry_refusal_reason(kind: Optional[str] = None) -> str:
    """Why the main account refuses a sleeve entry after the switch.
    ``kind`` is :func:`entries_moved_reason`'s answer; an unreadable marker
    gets its own text (never "since the recorded switch", which would claim a
    switch that may not have happened)."""
    if kind == MOVED_UNREADABLE:
        return ("the paper-sleeves switch marker could not be read from the main database, so "
                "sleeve entries on the main account are refused (fail closed, "
                "execution/paper_sleeves_ledger.py); reductions and closes still book there")
    sd = switch_date()
    when = sd.isoformat() if sd is not None else "the recorded switch"
    # Once the sticky marker is known in this process, cite its instant (the
    # honest switch, PR 2): the date alone could have been moved since.
    with _MARKERS_LOCK:
        seen = next(iter(_MARKERS_SEEN.values()), None)
    if seen and seen.get("switched_at_utc"):
        when = f"{seen['switched_at_utc']} (switch marker)"
    return (f"sleeve entries trade only on the sleeves ledger since {when} "
            "(execution/paper_sleeves_ledger.py); positions already on the main account may only "
            "be reduced or closed there")


# ---------------------------------------------------------------------------
# Status (database only: no quote fetch)
# ---------------------------------------------------------------------------

def _family(strategy_id: Any) -> Optional[str]:
    from execution.forward_test_ids import is_forward_test_strategy
    from execution.module_sleeve_ids import is_module_sleeve_strategy
    from execution.rule_arm_ids import is_rule_arm_strategy

    if is_forward_test_strategy(strategy_id):
        return "forward_test"
    if is_module_sleeve_strategy(strategy_id):
        return "module"
    if is_rule_arm_strategy(strategy_id):
        return "rule_arm"
    return None


def _sleeve_positions_by_family(engine: Any) -> Dict[str, Dict[str, Any]]:
    """Open sleeve positions per family, with gross at COST (no quote fetch:
    qty * avg_entry_price, absolute). Raises on a database error."""
    from sqlalchemy import inspect, text

    out: Dict[str, Dict[str, Any]] = {}
    if not inspect(engine).has_table("paper_positions"):
        return out
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT strategy_id, qty, avg_entry_price FROM paper_positions")).all()
    for sid, qty, px in rows:
        fam = _family(sid)
        if fam is None:
            continue
        slot = out.setdefault(fam, {"positions": 0, "gross_at_cost": 0.0, "unmeasured": 0})
        slot["positions"] += 1
        try:
            g = abs(float(qty)) * float(px)
        except (TypeError, ValueError):
            g = float("nan")
        if math.isfinite(g):
            slot["gross_at_cost"] = round(slot["gross_at_cost"] + g, 2)
        else:
            slot["unmeasured"] += 1
    return out


def _sleeves_account_row(url: str) -> Dict[str, Any]:
    """The sleeves ledger's cash and activity counts from its database only."""
    from sqlalchemy import text

    from db_config import create_readonly_db_engine

    engine = create_readonly_db_engine(url)
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT cash_balance FROM paper_account WHERE id = 1")).first()
            counts = _activity_counts(conn)
        cash = float(row[0]) if row is not None and row[0] is not None else None
        return {"cash": cash, **{f"n_{k}": v for k, v in counts.items()},
                "positions_by_family": _sleeve_positions_by_family(engine)}
    finally:
        _dispose(engine)


def sleeves_status(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Configuration, switch state and DATABASE-ONLY figures (no quote fetch,
    so the sleeves ledger's equity is not marked here). Never raises; an
    unreadable part is ``None`` with a reason."""
    url, reason = sleeves_ledger_url()
    sd = switch_date()
    out: Dict[str, Any] = {
        "ledger": LEDGER,
        "available": url is not None,
        "reason": reason,
        "switch_date": sd.isoformat() if sd else None,
        "switch_date_reached": switch_date_reached(now),
        "switch_marker": None,
        "entries_moved": None,
        "configured_starting_cash": starting_cash(),
        "sleeves_ledger": None,
        "legacy_sleeve_positions_on_main": None,
        "errors": [],
    }
    try:
        # Read-only: --status never creates or writes the main database.
        from data import paper_account_store as _pas
        from db_config import create_readonly_db_engine

        engine = create_readonly_db_engine(_pas.resolve_database_url())
    except Exception as exc:  # noqa: BLE001
        out["errors"].append(f"main database: {type(exc).__name__}")
        engine = None
    if engine is not None:
        try:
            # Read directly (not through the fail-closed guard): a status that
            # cannot read the marker says so instead of reporting "moved".
            marker = _marker_row(engine)
            out["switch_marker"] = marker
            out["entries_moved"] = bool(out["switch_date_reached"] or marker is not None)
            out["legacy_sleeve_positions_on_main"] = _sleeve_positions_by_family(engine)
        except Exception as exc:  # noqa: BLE001
            out["errors"].append(f"main database: {type(exc).__name__}: {exc}"[:200])
        finally:
            _dispose(engine)
    if url is not None:
        if not _database_exists(url):
            out["sleeves_ledger"] = {"created": False}
        else:
            try:
                out["sleeves_ledger"] = {"created": True, **_sleeves_account_row(url)}
            except Exception as exc:  # noqa: BLE001
                out["errors"].append(f"sleeves database: {type(exc).__name__}: {exc}"[:200])
    return out


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _release(store: Any) -> None:
    try:
        store.release()
    except Exception as exc:  # noqa: BLE001 -- a failed dispose is only noise
        logger.debug("paper sleeves ledger: store release failed: %s", exc)


def _dispose(engine: Any) -> None:
    try:
        engine.dispose()
    except Exception as exc:  # noqa: BLE001
        logger.debug("paper sleeves ledger: engine dispose failed: %s", exc)


def _database_exists(url: str) -> bool:
    """For a SQLite file URL, whether the file exists; True for other backends."""
    import os

    from db_config import sqlite_file_path

    path = sqlite_file_path(url)
    return True if path is None else os.path.exists(path)
