"""The agent-test ledger: a separate paper account for study A1's two arms.

``.claude/agent_paper_test_implementation_plan.md``: ``agent/picks`` and
``agent/twin`` (``execution/agent_paper_ids.py``) trade their own database
(default ``LOCAL_DATA_ROOT/paper_agent.db``, resolved by
``db_config.resolve_paper_agent_database_url``), seeded once with
``2 x PAPER_AGENT_ARM_CASH``. Built like ``execution/paper_lab_ledger.py``:

* its store is ``PaperAccountStore(ledger="agent")``: it accepts only
  ``agent/`` ids, never starts the ``transactions_store`` bridge (Kelly), and
  refuses to open on the main, lab or sleeves database;
* the main, lab and sleeves stores refuse every ``agent/`` id.

The ledger holds one cash row for both arms: the per-arm cash limit is the
runner's job, not the store's. ``AGENT_PAPER_ENABLED=False`` opens nothing.

Paper only. Nothing here touches real money, Robinhood, the execution queue or
credentials. Every function returns ``None`` / an honest status instead of
raising (CONSTRAINT #6).

This module is the only place an agent store or broker is opened; never build an
agent URL or pass ``ledger="agent"`` by hand.
"""
from __future__ import annotations

import logging
from typing import Any, Optional, Tuple

from settings import settings

logger = logging.getLogger(__name__)

LEDGER = "agent"


def resolve_paper_agent_database_url() -> Tuple[Optional[str], Optional[str]]:
    """``(url, None)`` or ``(None, reason)``; see ``db_config``. A module-level
    name so the root conftest can redirect it per test."""
    from data import paper_account_store as _pas
    from db_config import resolve_paper_agent_database_url as _resolve

    # The main URL as the paper store sees it (the conftest redirects that one).
    return _resolve(_pas.resolve_database_url())


def ledger_enabled() -> bool:
    """False only when the test is switched off on purpose. When True, a None
    URL from :func:`agent_ledger_url` means it could not be resolved."""
    return bool(getattr(settings, "AGENT_PAPER_ENABLED", True))


def agent_ledger_url() -> Tuple[Optional[str], Optional[str]]:
    """``(url, None)`` for the agent ledger's database, or ``(None, reason)``
    when the test is disabled or has no safe database. Never raises."""
    if not ledger_enabled():
        return None, "agent ledger disabled (AGENT_PAPER_ENABLED=false)"
    try:
        return resolve_paper_agent_database_url()
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("paper agent ledger: could not resolve its database: %s", type(exc).__name__)
        return None, f"agent ledger unavailable: {type(exc).__name__}"


def arm_cash() -> float:
    """``settings.PAPER_AGENT_ARM_CASH`` (validated > 0 by settings): what a NEW
    ledger gives each arm. An existing one keeps :func:`seeded_arm_cash`."""
    return float(settings.PAPER_AGENT_ARM_CASH)


def _study_table() -> Any:
    from sqlalchemy import Column, Float, MetaData, String, Table

    return Table("agent_study", MetaData(), Column("name", String(40), primary_key=True),
                 Column("value", Float, nullable=False))


def _untraded_arm_cash(db: Any) -> Optional[float]:
    """Half the cash row while nothing has ever moved it, else None."""
    from data.paper_account_store import (
        PaperAccount, PaperClosedTrade, PaperCorporateActionEffect, PaperOrder, PaperPosition,
    )

    if any(db.query(t).first() is not None
           for t in (PaperPosition, PaperClosedTrade, PaperCorporateActionEffect)):
        return None
    if db.query(PaperOrder.client_order_id).filter(PaperOrder.filled_qty != 0).first() is not None:
        return None
    row = db.query(PaperAccount.cash_balance).filter(PaperAccount.id == 1).first()
    return None if row is None else float(row[0]) / 2.0


def freeze_arm_cash(store: Any) -> None:
    """Record, once, what each arm was seeded with, in the ledger's own database.

    Taken from the cash row before the first trade, never from the setting, so
    changing ``PAPER_AGENT_ARM_CASH`` later moves no book. A record missing once
    trades exist is not rebuilt (it would be a guess). Never raises."""
    from db_config import session_scope

    try:
        table = _study_table()
        table.create(store.engine, checkfirst=True)
        with session_scope(store.Session) as db:
            if db.query(table.c.value).filter(table.c.name == "arm_cash").first() is None:
                value = _untraded_arm_cash(db)
                if value is None:
                    logger.error("paper agent ledger: the seeded arm cash is not on record and trades "
                                 "exist: neither arm will enter")
                else:
                    db.execute(table.insert().values(name="arm_cash", value=value))
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6; the reader then says None
        logger.warning("paper agent ledger: could not record the arm cash: %s", type(exc).__name__)


def seeded_arm_cash(store: Any) -> Optional[float]:
    """The arm cash frozen at seeding, or None when it is not on record."""
    import math

    from db_config import session_scope

    try:
        table = _study_table()
        with session_scope(store.Session) as db:
            row = db.query(table.c.value).filter(table.c.name == "arm_cash").first()
        value = None if row is None else float(row[0])
    except Exception as exc:  # noqa: BLE001 -- unknown is None, never the live setting
        logger.warning("paper agent ledger: the seeded arm cash is unreadable: %s", type(exc).__name__)
        return None
    return value if value is not None and math.isfinite(value) and value > 0 else None


def starting_cash() -> float:
    """Cash a new ledger is seeded with: both arms' ``PAPER_AGENT_ARM_CASH``."""
    return 2.0 * arm_cash()


def max_order_rate_per_min() -> int:
    """The agent ledger's own order-rate limit (orders per rolling minute)."""
    return int(settings.PAPER_AGENT_MAX_ORDER_RATE_PER_MIN)


def database_exists(url: str) -> bool:
    """False only for a SQLite file URL whose file is not there yet."""
    from pathlib import Path

    from db_config import sqlite_file_path

    path = sqlite_file_path(url)
    return path is None or Path(path).exists()


def open_agent_store(*, readonly: bool = False, shared_engine: bool = False) -> Optional[Any]:
    """A ``PaperAccountStore`` on the agent ledger, or None (logged) when the
    ledger is disabled, unavailable or fails to open.

    A write-mode open creates the database and seeds :func:`starting_cash` the
    first time (never re-seeds). A read-only open of a database that does not
    exist yet returns None."""
    url, reason = agent_ledger_url()
    if url is None:
        logger.info("paper agent ledger not opened: %s", reason)
        return None
    try:
        from data.paper_account_store import PaperAccountStore

        if readonly and not database_exists(url):
            logger.info("paper agent ledger not opened: not created yet")
            return None
        store = PaperAccountStore(
            url, readonly=readonly, shared_engine=shared_engine,
            ledger=LEDGER, starting_cash=starting_cash(),
        )
        if not readonly:
            freeze_arm_cash(store)
        return store
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("paper agent ledger: could not open its store: %s: %s", type(exc).__name__, exc)
        return None


def open_agent_broker(*, quote_book: Any = None) -> Optional[Any]:
    """An ``FMPPaperBroker`` on the agent ledger, or None (logged). Pass the
    cycle's shared ``ExtendedQuoteBook`` so fills price off the same quotes as
    the other paper sleeves."""
    url, reason = agent_ledger_url()
    if url is None:
        logger.info("paper agent broker not opened: %s", reason)
        return None
    try:
        from execution.fmp_paper_broker import FMPPaperBroker

        broker = FMPPaperBroker(url, quote_book=quote_book, ledger=LEDGER,
                                starting_cash=starting_cash())
        freeze_arm_cash(broker.store)
        return broker
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("paper agent ledger: could not open its broker: %s: %s", type(exc).__name__, exc)
        return None


def ensure_agent_ledger() -> bool:
    """Create the agent database and seed its cash if it does not exist yet
    (called at daemon start). Places no orders. True when the ledger is open
    after the call. Never raises."""
    store = open_agent_store()
    if store is None:
        return False
    try:
        store.release()
    except Exception as exc:  # noqa: BLE001 -- cleanup must not mask the result
        logger.debug("paper agent ledger: release failed: %s", exc)
    return True
