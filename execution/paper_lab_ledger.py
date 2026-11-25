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


def lab_ledger_url() -> Tuple[Optional[str], Optional[str]]:
    """``(url, None)`` for the lab ledger's database, or ``(None, reason)``
    when the ledger is disabled or has no safe database. Never raises."""
    if not bool(getattr(settings, "PAPER_LAB_LEDGER_ENABLED", True)):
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


def start_date() -> Optional[date]:
    """``PAPER_LAB_START_DATE`` as a date, or None if unreadable."""
    try:
        return date.fromisoformat(str(settings.PAPER_LAB_START_DATE))
    except (TypeError, ValueError):
        return None


def lab_status(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Configuration and availability for the API. No account numbers here:
    those come from the ledger itself, never from configuration."""
    url, reason = lab_ledger_url()
    sd = start_date()
    today = (now or datetime.now(timezone.utc)).date()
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
