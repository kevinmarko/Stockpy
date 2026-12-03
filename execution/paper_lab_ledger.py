"""The paper-lab ledger: a second, separate paper account for the lab sleeves.

Operator decision 2026-11-25 (``docs/experiments/lab_README.md``): the lab
sleeves (``lab/<group>/<arm>``, ``execution/lab_sleeve_ids.py``) get their cash
from their own paper ledger, never from the main FMP paper account.

How it is kept separate
-----------------------
The lab ledger is the same ``PaperAccountStore`` schema in its **own database**
(default ``LOCAL_DATA_ROOT/paper_lab.db``, resolved by
``db_config.resolve_paper_lab_database_url``). Each database has one
``paper_account`` row, so each ledger's cash is its own row in its own file:

* every existing reader and writer keeps opening the default (main) database,
  so lab rows can never appear in main equity, buying power, the paper track
  record (``scripts/feature_freeze_status.py``), ML training rows or
  main_pipeline's risk context, even if a filter is forgotten;
* the lab store is built with ``ledger="lab"``: it accepts only ``lab/`` ids,
  never starts the ``transactions_store`` bridge (Kelly), and refuses to open
  on the main database;
* the main store refuses every ``lab/`` id, so a lab step wired to the main
  database by mistake places nothing.

Gates: a lab broker is the same ``FMPPaperBroker`` class (live FMP quote fills,
``TieredCostModel`` costs, stale-quote rejection, extended-hours quote-book
rules, idempotent ``client_order_id``). Lab steps wrap it in ``OrderManager``
with the global kill switch and ``PreTradeRiskGate``, building the
``RiskContext`` from the LAB account and the lab start-of-day equity
(``execution.start_of_day_equity`` with ``ledger="lab"``).

Paper only. Nothing here touches real money, Robinhood, the execution queue or
credentials. Every function returns ``None`` / an honest status instead of
raising (CONSTRAINT #6).

This module is the only place a lab store or broker is opened; never build a
lab URL or pass ``ledger="lab"`` by hand.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Any, Dict, Optional, Tuple

from settings import settings

logger = logging.getLogger(__name__)

LEDGER = "lab"


def resolve_paper_lab_database_url() -> Tuple[Optional[str], Optional[str]]:
    """``(url, None)`` or ``(None, reason)``; see ``db_config``. A module-level
    name so the root conftest can redirect it per test."""
    from db_config import resolve_paper_lab_database_url as _resolve
    from data import paper_account_store as _pas

    # The main URL as the paper store sees it (the conftest redirects that one).
    return _resolve(_pas.resolve_database_url())


def ledger_enabled() -> bool:
    """False only when the ledger is switched off on purpose. When True, a None
    URL from :func:`lab_ledger_url` means it could not be resolved."""
    return bool(getattr(settings, "PAPER_LAB_LEDGER_ENABLED", True))


def lab_ledger_url() -> Tuple[Optional[str], Optional[str]]:
    """``(url, None)`` for the lab ledger's database, or ``(None, reason)``
    when the ledger is disabled or has no safe database. Never raises."""
    if not ledger_enabled():
        return None, "lab ledger disabled (PAPER_LAB_LEDGER_ENABLED=false)"
    try:
        return resolve_paper_lab_database_url()
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("paper lab ledger: could not resolve its database: %s", type(exc).__name__)
        return None, f"lab ledger unavailable: {type(exc).__name__}"


def starting_cash() -> float:
    """``settings.PAPER_LAB_STARTING_CASH`` (validated > 0 by settings)."""
    return float(settings.PAPER_LAB_STARTING_CASH)


def open_lab_store(*, readonly: bool = False, shared_engine: bool = False) -> Optional[Any]:
    """A ``PaperAccountStore`` on the lab ledger, or None (logged) when the
    ledger is disabled, unavailable or fails to open.

    A write-mode open creates the lab database and seeds its cash with
    ``PAPER_LAB_STARTING_CASH`` the first time (never re-seeds). A read-only
    open of a lab database that does not exist yet returns None: read-only
    SQLite cannot create the file."""
    url, reason = lab_ledger_url()
    if url is None:
        logger.info("paper lab ledger not opened: %s", reason)
        return None
    try:
        from data.paper_account_store import PaperAccountStore

        if readonly and not _lab_database_exists(url):
            logger.info("paper lab ledger not opened: not created yet")
            return None
        return PaperAccountStore(
            url, readonly=readonly, shared_engine=shared_engine,
            ledger=LEDGER, starting_cash=starting_cash(),
        )
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("paper lab ledger: could not open its store: %s: %s", type(exc).__name__, exc)
        return None


def open_lab_broker(*, quote_book: Any = None) -> Optional[Any]:
    """An ``FMPPaperBroker`` on the lab ledger, or None (logged). Lab sleeves
    trade only through this broker, wrapped in ``OrderManager`` with the kill
    switch and ``PreTradeRiskGate`` like every other paper sleeve."""
    url, reason = lab_ledger_url()
    if url is None:
        logger.info("paper lab broker not opened: %s", reason)
        return None
    try:
        from execution.fmp_paper_broker import FMPPaperBroker

        return FMPPaperBroker(url, quote_book=quote_book, ledger=LEDGER,
                              starting_cash=starting_cash())
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("paper lab ledger: could not open its broker: %s: %s", type(exc).__name__, exc)
        return None


def ensure_lab_ledger() -> bool:
    """Create the lab database and seed its cash if it does not exist yet
    (called once at daemon start, so the ledger shows in the webapp before the
    lab's first trade). Places no orders. True when the ledger is open after
    the call. Never raises."""
    store = open_lab_store()
    if store is None:
        return False
    try:
        store.release()
    except Exception as exc:  # noqa: BLE001 -- the ledger exists; a failed dispose is only noise
        logger.debug("paper lab ledger: store release failed: %s", exc)
    return True


# ---------------------------------------------------------------------------
# Audited starting-cash change (before the lab has traded)
# ---------------------------------------------------------------------------
#
# The lab's cash is seeded once, when its database is first created, and is
# never re-seeded from the setting. To change it (for example the operator
# settles on a different lab size before the lab starts (2026-12-01)) there is exactly one path:
# set_starting_cash(), which works only while the lab ledger has NO orders,
# positions or closed trades, and records who, when, the old and the new value,
# and why, in the lab database's own ``paper_lab_cash_changes`` table. Once the
# lab has traded it refuses: changing a ledger's cash mid-study would change
# the evidence. CLI: ``scripts/paper_lab_ledger.py``.

def _audit_table():
    """The audit table, on its OWN metadata so ``create_all`` on the main
    paper Base never creates it in the main database."""
    from sqlalchemy import Column, DateTime, Float, Integer, MetaData, String, Table, Text

    md = MetaData()
    return Table(
        "paper_lab_cash_changes", md,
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
    """Set the lab ledger's cash to ``new_cash``, only while it has never
    traded. Returns ``{"ok": bool, "reason": str, "old_cash", "new_cash"}``.
    Never raises; every refusal says why and changes nothing.

    Refused when: the ledger is disabled or has no safe database; ``new_cash``
    is not a finite number > 0; ``actor`` or ``reason`` is empty; or the lab
    ledger has any order, position or closed trade (no re-seeding once trading
    has started, not even a rejected order: it is part of the record).
    The setting PAPER_LAB_STARTING_CASH is not changed (it is only the seed for
    a NEW ledger); the result says so."""
    import math

    def refuse(msg: str, old: Optional[float] = None) -> Dict[str, Any]:
        logger.warning("paper lab ledger: starting cash not changed: %s", msg)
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

    store = open_lab_store()
    if store is None:
        _, why = lab_ledger_url()
        return refuse(why or "lab ledger could not be opened")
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
                    "the lab ledger has already traded ("
                    + ", ".join(f"{n} {t}" for t, n in counts.items() if n)
                    + "); its cash can no longer be changed", old)
            if row is None:
                return refuse("the lab ledger has no account row", old)
            conn.execute(text("UPDATE paper_account SET cash_balance = :v WHERE id = 1"), {"v": value})
            conn.execute(audit.insert().values(
                changed_at=when, actor=actor[:100], old_cash=old, new_cash=value, reason=reason))
        logger.info("paper lab ledger: starting cash changed %s -> %s by %s", old, value, actor)
        return {"ok": True, "reason": (
                    "changed; PAPER_LAB_STARTING_CASH itself is unchanged (it only seeds a new ledger)"),
                "old_cash": old, "new_cash": value}
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        return refuse(f"{type(exc).__name__}: {exc}")
    finally:
        try:
            store.release()
        except Exception as exc:  # noqa: BLE001
            logger.debug("paper lab ledger: store release failed: %s", exc)


def cash_changes() -> list:
    """The audit rows, oldest first (``[]`` when none or the ledger is unreadable)."""
    store = open_lab_store(readonly=True)
    if store is None:
        return []
    try:
        from sqlalchemy import inspect, select

        if not inspect(store.engine).has_table("paper_lab_cash_changes"):
            return []
        audit = _audit_table()
        with store.engine.connect() as conn:
            rows = conn.execute(select(audit).order_by(audit.c.id)).mappings().all()
        return [{**dict(r), "changed_at": r["changed_at"].isoformat() if r["changed_at"] else None}
                for r in rows]
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper lab ledger: could not read cash changes: %s", exc)
        return []
    finally:
        try:
            store.release()
        except Exception as exc:  # noqa: BLE001
            logger.debug("paper lab ledger: store release failed: %s", exc)


def stored_snapshot(store: Any) -> Dict[str, Any]:
    """The lab ledger as stored, with **no quote and no provider call**: the
    ``paper_account`` cash row and the open ``paper_positions`` rows.

    ``{"cash": float | None, "positions": {"count", "n_symbols", "symbols",
    "cost_basis"}}``. ``cash`` is None when the row (or its table) is missing,
    never 0.0; ``cost_basis`` is the gross ``sum(|qty| * avg_entry_price)`` at
    the entry price (what was paid, before modelled fees), not a mark. Never
    raises: an unreadable table is None, with the reason logged (CONSTRAINT #6).
    Read-only status code uses this instead of ``store.get_account()``, which
    marks every position at a live quote."""
    from sqlalchemy import inspect, text

    out: Dict[str, Any] = {"cash": None, "positions": None}
    try:
        names = set(inspect(store.engine).get_table_names())
        with store.engine.connect() as conn:
            if "paper_account" in names:
                row = conn.execute(text("SELECT cash_balance FROM paper_account WHERE id = 1")).first()
                if row is not None and row[0] is not None:
                    out["cash"] = float(row[0])
            if "paper_positions" in names:
                rows = conn.execute(text(
                    "SELECT symbol, qty, avg_entry_price FROM paper_positions WHERE qty != 0")).all()
                syms = sorted({str(r[0]).upper() for r in rows})
                out["positions"] = {
                    "count": len(rows), "n_symbols": len(syms), "symbols": syms,
                    "cost_basis": float(sum(abs(float(r[1])) * float(r[2]) for r in rows)),
                }
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("paper lab ledger: stored snapshot unreadable: %s: %s", type(exc).__name__, exc)
    return out


def start_date() -> Optional[date]:
    """``PAPER_LAB_START_DATE`` as a date, or None if unreadable."""
    try:
        return date.fromisoformat(str(settings.PAPER_LAB_START_DATE))
    except (TypeError, ValueError):
        return None


def lab_status(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Configuration and availability for the API. No account numbers here:
    those come from the ledger itself, never from configuration."""
    from shared.market_hours import et_session_date

    url, reason = lab_ledger_url()
    sd = start_date()
    # lr034: the start date is an ET session date, so "started" compares the ET
    # date (a UTC date says "started" from 19:00 ET the evening before).
    today = et_session_date(now or datetime.now(timezone.utc))
    return {
        "ledger": LEDGER,
        "available": url is not None,
        "reason": reason,
        "start_date": sd.isoformat() if sd else None,
        "started": (today >= sd) if sd else None,
        "configured_starting_cash": starting_cash(),
        "arm_cash": float(settings.PAPER_LAB_ARM_CASH),
    }


def _lab_database_exists(url: str) -> bool:
    """For a SQLite file URL, whether the file exists; True for other backends
    (a server database exists or fails on connect)."""
    from db_config import sqlite_file_path
    import os

    path = sqlite_file_path(url)
    return True if path is None else os.path.exists(path)
