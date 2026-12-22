"""Dependency-light read helper for paper broker data, keeping heavy engines out of the Pilots API.

Every helper builds its own read-only ``PaperAccountStore`` per call and
disposes its engine afterwards. There is deliberately no module-level cached
store: a cached engine would outlive the root conftest's per-test DB redirect.
"""

import logging
import math
from typing import Any, Dict, List, Optional

from data.paper_account_store import PaperAccountStore

logger = logging.getLogger(__name__)


#: The paper ledgers a read can ask for (``?ledger=`` on the API routes).
#: "main" is the main FMP paper account (the default, unchanged); "lab" is the
#: separate paper-lab ledger (execution/paper_lab_ledger.py); "sleeves" is the
#: separate paper-sleeves ledger (execution/paper_sleeves_ledger.py) that the
#: forward-test, module and rule-arm sleeves open new positions on from
#: PAPER_SLEEVES_LEDGER_SWITCH_DATE.
LEDGERS = ("main", "lab", "sleeves")

#: The agent-test ledger (execution/paper_agent_ledger.py) is deliberately not
#: in LEDGERS: its rows would show the two arms' P&L before the read date.
AGENT_LEDGER = "agent"
AGENT_LEDGER_WITHHELD = (
    "the agent-test ledger is withheld: the two arms' results are not shown before "
    "study A1's read date (docs/experiments/a1_agent_picks.md)"
)


class LedgerUnavailable(RuntimeError):
    """A separate ledger (lab or sleeves) cannot be read (disabled, no safe
    database, or not created yet). The message is the honest reason; it never
    holds a URL."""


#: The original name, kept for existing callers: the lab is one such ledger.
LabLedgerUnavailable = LedgerUnavailable


def _check_ledger(ledger: str) -> None:
    if ledger == AGENT_LEDGER:  # never opened here
        raise LedgerUnavailable(AGENT_LEDGER_WITHHELD)
    if ledger not in LEDGERS:
        raise ValueError(f"unknown paper ledger {ledger!r}; expected one of {list(LEDGERS)}")


def _read_store(ledger: str = "main") -> Any:
    """A read-only store on the process's shared read-only engine
    (``data.paper_account_store.shared_readonly_engine``): one engine per
    database, not one built and disposed per request. ``ledger="lab"`` opens
    the paper-lab ledger's own database and ``ledger="sleeves"`` the
    paper-sleeves ledger's, or raises :class:`LedgerUnavailable`."""
    _check_ledger(ledger)
    if ledger == "main":
        return PaperAccountStore(readonly=True, shared_engine=True)
    if ledger == "sleeves":
        return _read_sleeves_store()
    from execution import paper_lab_ledger

    url, reason = paper_lab_ledger.lab_ledger_url()
    if url is None:
        raise LabLedgerUnavailable(reason or "lab ledger unavailable")
    store = paper_lab_ledger.open_lab_store(readonly=True, shared_engine=True)
    if store is None:
        raise LabLedgerUnavailable("lab ledger not created yet")
    return store


def _read_sleeves_store() -> Any:
    """The paper-sleeves ledger's read-only store, or :class:`LedgerUnavailable`
    (disabled, no safe database, not created yet, or failed to open)."""
    from execution import paper_sleeves_ledger

    url, reason = paper_sleeves_ledger.sleeves_ledger_url()
    if url is None:
        raise LedgerUnavailable(reason or "paper-sleeves ledger unavailable")
    store = paper_sleeves_ledger.open_sleeves_store(readonly=True, shared_engine=True)
    if store is None:
        # open_sleeves_store returns None for a database that does not exist
        # yet (the daemon creates it at start) or one that failed to open (logged).
        raise LedgerUnavailable("paper-sleeves ledger not created yet (or could not be opened)")
    return store


def _sleeves_fields() -> Dict[str, Any]:
    """The paper-sleeves ledger's configuration and switch state, added to a
    sleeves account response: ``switch_date`` (PAPER_SLEEVES_LEDGER_SWITCH_DATE),
    ``entries_moved`` (sleeve entries now go to this ledger; None when the
    switch marker could not be read), ``switched_at_utc`` (the recorded switch
    instant, None before it) and ``configured_starting_cash`` (configuration,
    never shown as equity). Database-only (no quote fetch)."""
    from execution import paper_sleeves_ledger

    status = paper_sleeves_ledger.sleeves_status()
    marker = status.get("switch_marker") if isinstance(status.get("switch_marker"), dict) else None
    return {"ledger": "sleeves", "switch_date": status.get("switch_date"),
            "entries_moved": status.get("entries_moved"),
            "switched_at_utc": (marker or {}).get("switched_at_utc"),
            "configured_starting_cash": status.get("configured_starting_cash")}


def _lab_fields() -> Dict[str, Any]:
    """The lab ledger's configuration, added to a lab account response."""
    from execution import paper_lab_ledger

    status = paper_lab_ledger.lab_status()
    return {k: status[k] for k in ("ledger", "start_date", "started",
                                   "configured_starting_cash", "arm_cash")}


def _account_unavailable(reason: str) -> Dict[str, Any]:
    """The honest empty account: no number is invented for a gap (CONSTRAINT #4)."""
    return {"equity": None, "cash": None, "buying_power": None,
            "unpriced_symbols": None, "error": reason}


def _finite_or_none(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _account_row_problem(store: Any) -> Optional[str]:
    """Why the store's account numbers can't be trusted, or None when they can.

    ``PaperAccountStore.get_account`` (readonly) returns zeros for a missing
    ``paper_account`` table and cash 0.0 for a missing ``id=1`` row, so both
    are checked here, on the same read-only engine, before trusting its result.
    (The engine's own dialect/driver calls keep sqlalchemy off this module's
    import list: tests/test_pilots_strategy_matrix.py's allowlist.)
    """
    with store.engine.connect() as conn:
        if not store.engine.dialect.has_table(conn, "paper_account"):
            return "paper account unavailable: the paper_account table does not exist"
        row = conn.exec_driver_sql("SELECT cash_balance FROM paper_account WHERE id = 1").first()
    if row is None:
        return "paper account unavailable: no account row (id=1) in paper_account"
    if _finite_or_none(row[0]) is None:
        return f"paper account unavailable: the account cash balance is not a number ({row[0]!r})"
    return None


def get_account(ledger: str = "main") -> Dict[str, Any]:
    """Paper account totals for ``ledger`` ("main", the default, "lab" or "sleeves").

    For ``"lab"`` the response also carries ``ledger``, ``start_date``,
    ``started``, ``configured_starting_cash`` and ``arm_cash``; for
    ``"sleeves"`` it carries ``ledger``, ``switch_date``, ``entries_moved``,
    ``switched_at_utc`` and ``configured_starting_cash`` (``_sleeves_fields``).
    The configured starting cash is configuration, never shown as equity. The
    main response is unchanged.

    Contract: ``{"equity": float|None, "cash": float|None, "buying_power":
    float|None, "unpriced_symbols": list[str]|None, "error": str|None}``.

    When the ``paper_account`` table or its ``id=1`` row is missing, or any read
    fails, the three numbers and ``unpriced_symbols`` are ``None`` and ``error``
    says why. Otherwise ``error`` is ``None`` and ``unpriced_symbols`` lists the
    positions with no live mark; while it is non-empty, ``equity`` values those
    positions at cost basis (partly at cost, not a market value).
    """
    if ledger == AGENT_LEDGER:
        return {**_account_unavailable(AGENT_LEDGER_WITHHELD), "ledger": AGENT_LEDGER}
    _check_ledger(ledger)
    result = _account_totals(ledger)
    if ledger == "lab":
        try:
            result.update(_lab_fields())
        except Exception as exc:  # noqa: BLE001 -- the totals still stand
            logger.warning("paper_broker.get_account: lab status unavailable: %s", exc)
            result["ledger"] = "lab"
    elif ledger == "sleeves":
        try:
            result.update(_sleeves_fields())
        except Exception as exc:  # noqa: BLE001 -- the totals still stand
            logger.warning("paper_broker.get_account: sleeves status unavailable: %s", exc)
            result["ledger"] = "sleeves"
    return result


def _account_totals(ledger: str) -> Dict[str, Any]:
    """``get_account``'s totals for one ledger (see its contract)."""
    try:
        store = _read_store(ledger)
    except LedgerUnavailable as exc:
        return _account_unavailable(str(exc))
    except Exception as exc:  # noqa: BLE001 -- honest unavailable shape
        logger.warning("paper_broker.get_account: store unavailable: %s", exc)
        return _account_unavailable(f"paper account unavailable: {type(exc).__name__}: {exc}")
    try:
        problem = _account_row_problem(store)
        if problem is not None:
            return _account_unavailable(problem)
        snapshot = store.get_account()
        equity = _finite_or_none(snapshot.equity)
        cash = _finite_or_none(snapshot.cash)
        buying_power = _finite_or_none(snapshot.buying_power)
        if equity is None or cash is None or buying_power is None:
            return _account_unavailable("paper account unavailable: an account total is not a number")
        # One entry per symbol: two strategies holding the same unpriced name
        # are two positions but one symbol to name.
        unpriced = list(dict.fromkeys(str(s) for s in (getattr(store, "last_unpriced_symbols", None) or [])))
        return {"equity": equity, "cash": cash, "buying_power": buying_power,
                "unpriced_symbols": unpriced, "error": None}
    except Exception as exc:  # noqa: BLE001 -- honest unavailable shape
        logger.warning("paper_broker.get_account failed: %s", exc)
        return _account_unavailable(f"paper account unavailable: {type(exc).__name__}: {exc}")


def get_positions(ledger: str = "main") -> List[Dict[str, Any]]:
    """Open positions on ``ledger``, each with its entry session
    (pilots.paper_sessions). Raises LedgerUnavailable for an unreadable lab or
    sleeves ledger (the API turns it into a 503, never an empty list)."""
    from pilots.paper_sessions import enrich_positions

    store = _read_store(ledger)
    snapshots = store.get_open_positions()
    results = []
    for p in snapshots:
        current_price = None
        unrealized_pl_pct = None
        # sw217 (2026-11): a position the store could not mark carries a
        # cost-basis fallback (mark_is_estimated) -- not a live price. Serve
        # its price, value and P&L as null with ``unpriced`` set, the same
        # rule pilots/paper_portfolio.py applies, never the cost basis
        # dressed up as a market mark (CONSTRAINT #4).
        unpriced = getattr(p, "mark_is_estimated", False) is True
        market_value = None if unpriced else p.market_value
        unrealized_pl = None if unpriced else p.unrealized_pl
        if market_value is not None and p.qty != 0:
            current_price = market_value / p.qty
        if p.avg_entry_price and p.avg_entry_price > 0 and current_price:
            unrealized_pl_pct = (current_price / p.avg_entry_price) - 1.0

        results.append({
            "symbol": p.symbol,
            "qty": p.qty,
            "avg_cost": p.avg_entry_price,
            "current_price": current_price,
            "market_value": market_value,
            "unrealized_pl": unrealized_pl,
            "unrealized_pl_pct": unrealized_pl_pct,
            "unpriced": unpriced,
            "strategy_id": p.strategy_id,
            "pilot_id": p.pilot_id,
            "experiment_arm": p.experiment_arm,
        })
    return enrich_positions(results, store)


def get_orders(status: Optional[str] = None, limit: int = 100,
               ledger: str = "main") -> List[Dict[str, Any]]:
    """Recent paper orders on ``ledger``, each with its session and fill quote
    (pilots.paper_sessions) and ``fill``: the stored fill context summarized
    (impact bps or the reason there is none, ADV participation, cap;
    pilots.fill_impact.order_fill_summary), None when not recorded."""
    from pilots.fill_impact import order_fill_summary
    from pilots.paper_sessions import enrich_orders

    store = _read_store(ledger)
    orders = enrich_orders(store.get_full_orders(status=status, limit=limit), store)
    for o in orders:
        o["fill"] = order_fill_summary(o.pop("fill_context", None), o.get("filled_qty"))
    return orders


def get_closed_trades(symbol: Optional[str] = None, limit: int = 100,
                      ledger: str = "main") -> List[Dict[str, Any]]:
    """Realized-PnL history for flattened/expired/rolled paper positions on
    ``ledger``, each with its entry and exit session (pilots.paper_sessions)."""
    from pilots.paper_sessions import enrich_closed_trades

    store = _read_store(ledger)
    return blind_m1_closed_trades(enrich_closed_trades(store.get_full_closed_trades(symbol=symbol, limit=limit), store))


def blind_m1_closed_trades(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Until M1's read is frozen, a module-sleeve trip entered after M1's cutoff
    is listed with its outcome fields (P&L, return, exit price and quote) null
    and ``outcome_withheld`` set (operator answer 5;
    ``execution.module_sleeve_study.redact_trade_rows``). A failed check
    withholds every module-sleeve row's outcome (fail closed)."""
    try:
        from execution.module_sleeve_study import blinding, redact_trade_rows

        return redact_trade_rows(rows, blinding())
    except Exception as exc:  # noqa: BLE001 -- fail closed
        logger.warning("paper broker: M1 blinding unavailable (%s); module-sleeve outcomes withheld", exc)
        keys = ("realized_pnl", "realized_pnl_pct", "exit_price", "exit_ext_quote", "exit_context_json")
        return [{**r, **{k: None for k in keys if k in r},
                 "outcome_withheld": "M1 blinding state unreadable: withheld"}
                if isinstance(r, dict) and str(r.get("strategy_id") or "").lower().startswith("module/") else r
                for r in rows]


def execute_equity_order(
    symbol: str,
    *,
    side: str = "buy",
    quantity: Optional[float] = None,
    dollar_amount: Optional[float] = None,
    order_type: str = "market",
    limit_price: Optional[float] = None,
    is_live: bool = False,
    client_order_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Manual equity paper order (Quick Trade). See pilots.paper_equity_order."""
    from pilots.paper_equity_order import execute_equity_order as _exec_equity
    return _exec_equity(
        symbol,
        side=side,
        quantity=quantity,
        dollar_amount=dollar_amount,
        order_type=order_type,
        limit_price=limit_price,
        is_live=is_live,
        client_order_id=client_order_id,
    )
