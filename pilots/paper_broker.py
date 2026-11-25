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


def _dispose(store: Any) -> None:
    """Release the store's connection pool; never raises."""
    try:
        store.engine.dispose()
    except Exception as exc:  # noqa: BLE001 -- cleanup must not mask the result
        logger.debug("paper_broker: engine dispose failed: %s", exc)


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


def get_account() -> Dict[str, Any]:
    """Paper account totals.

    Contract: ``{"equity": float|None, "cash": float|None, "buying_power":
    float|None, "unpriced_symbols": list[str]|None, "error": str|None}``.

    When the ``paper_account`` table or its ``id=1`` row is missing, or any read
    fails, the three numbers and ``unpriced_symbols`` are ``None`` and ``error``
    says why. Otherwise ``error`` is ``None`` and ``unpriced_symbols`` lists the
    positions with no live mark; while it is non-empty, ``equity`` values those
    positions at cost basis (partly at cost, not a market value).
    """
    try:
        store = PaperAccountStore(readonly=True)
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
    finally:
        _dispose(store)


def get_positions() -> List[Dict[str, Any]]:
    """Open positions, each with its entry session (pilots.paper_sessions)."""
    from pilots.paper_sessions import enrich_positions

    store = PaperAccountStore(readonly=True)
    try:
        snapshots = store.get_open_positions()
        results = []
        for p in snapshots:
            current_price = None
            unrealized_pl_pct = None
            if p.market_value is not None and p.qty != 0:
                current_price = p.market_value / p.qty
            if p.avg_entry_price and p.avg_entry_price > 0 and current_price:
                unrealized_pl_pct = (current_price / p.avg_entry_price) - 1.0

            results.append({
                "symbol": p.symbol,
                "qty": p.qty,
                "avg_cost": p.avg_entry_price,
                "current_price": current_price,
                "market_value": p.market_value,
                "unrealized_pl": p.unrealized_pl,
                "unrealized_pl_pct": unrealized_pl_pct,
                "strategy_id": p.strategy_id,
                "pilot_id": p.pilot_id,
                "experiment_arm": p.experiment_arm,
            })
        return enrich_positions(results, store)
    finally:
        _dispose(store)


def get_orders(status: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
    """Recent paper orders, each with its session and fill quote (pilots.paper_sessions)."""
    from pilots.paper_sessions import enrich_orders

    store = PaperAccountStore(readonly=True)
    try:
        return enrich_orders(store.get_full_orders(status=status, limit=limit), store)
    finally:
        _dispose(store)


def get_closed_trades(symbol: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
    """Realized-PnL history for flattened/expired/rolled paper positions, each
    with its entry and exit session (pilots.paper_sessions)."""
    from pilots.paper_sessions import enrich_closed_trades

    store = PaperAccountStore(readonly=True)
    try:
        return enrich_closed_trades(store.get_full_closed_trades(symbol=symbol, limit=limit), store)
    finally:
        _dispose(store)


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
