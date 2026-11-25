"""Dependency-light read helper for paper broker data, keeping heavy engines out of the Pilots API."""

from typing import Any, Dict, List, Optional
from data.paper_account_store import PaperAccountStore

def get_account() -> Dict[str, Any]:
    store = PaperAccountStore(readonly=True)
    snapshot = store.get_account()
    return {
        "equity": snapshot.equity,
        "cash": snapshot.cash,
        "buying_power": snapshot.buying_power
    }

def get_positions() -> List[Dict[str, Any]]:
    store = PaperAccountStore(readonly=True)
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
    return results

def _session_of(ts: Any) -> Optional[str]:
    """Display label for when a row was stamped: "pre" | "regular" | "post" |
    "closed", or None when it cannot be told (never guessed as regular)."""
    try:
        from shared.market_hours import classify_paper_session  # noqa: PLC0415

        return classify_paper_session(ts)
    except Exception:  # noqa: BLE001 -- a label never breaks the read
        return None


def annotate_order_sessions(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Add ``session`` (from ``created_at``) to each order row, in place."""
    for row in rows:
        row["session"] = _session_of(row.get("created_at"))
    return rows


def annotate_trade_sessions(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Add ``entry_session`` / ``exit_session`` to each closed-trade row, in place."""
    for row in rows:
        row["entry_session"] = _session_of(row.get("entry_ts"))
        row["exit_session"] = _session_of(row.get("exit_ts"))
    return rows


def get_orders(status: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
    """Paper orders, newest first. Each row gains ``session``: the trading
    session its ``created_at`` fell in (see ``_session_of``)."""
    store = PaperAccountStore(readonly=True)
    return annotate_order_sessions(store.get_full_orders(status=status, limit=limit))

def get_closed_trades(symbol: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
    """Realized-PnL history for flattened/expired/rolled paper positions.
    Each row gains ``entry_session`` / ``exit_session`` from its timestamps
    (None when the timestamp is missing or the calendar is unknown)."""
    store = PaperAccountStore(readonly=True)
    return annotate_trade_sessions(store.get_full_closed_trades(symbol=symbol, limit=limit))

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
