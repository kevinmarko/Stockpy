"""
pilots/paper_equity_order.py
============================
Manual equity (stock) paper order executor, used by the Paper Broker screen's
Quick Trade ticket via ``POST /pilots/paper-broker/order``.

This used to be the ``asset_type == "stock"`` branch of
``pilots/paper_broker_options_order.py``. It lives on its own so equity paper
trading has no dependency on the options desk, which is being archived.
The options executor keeps its own copy of the stock branch until that
module is archived; keep the fill/commission math identical in both.
"""

from __future__ import annotations

import logging
import math
import uuid
from typing import Any, Dict, Optional

from data.paper_account_store import PaperAccountStore
from data.quote_staleness import last_price_note
from pilots.order_sizing import calculate_stock_sizing
from pilots.price_provider import get_checked_quote

logger = logging.getLogger(__name__)

# Commission model shared with the webapp ticket's preview:
# $0.005 per share, $1.00 minimum.
_COMMISSION_PER_SHARE = 0.005
_COMMISSION_MIN = 1.0


def estimate_commission(qty: float) -> float:
    return max(_COMMISSION_MIN, round(qty * _COMMISSION_PER_SHARE, 2))


def execute_equity_order(
    symbol: str,
    *,
    side: str = "buy",
    quantity: Optional[float] = None,
    dollar_amount: Optional[float] = None,
    order_type: str = "market",
    limit_price: Optional[float] = None,
    is_live: bool = False,
    strategy_id: Optional[str] = None,
    pilot_id: Optional[str] = None,
    provenance: Optional[str] = None,
    client_order_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Fill one equity paper order against ``PaperAccountStore``.

    Never raises. Returns ``{"ok", "order_id", "message"}``; a filled order
    adds ``price_note``: None for a live price, else what the fill price was
    ("Filled at the last close, Dec 31, 2026."), also said in ``message``. A
    trade while the market is shut is labelled, never blocked.

    Pricing: every order fills at the live quote from
    ``pilots.price_provider.get_checked_quote``; a missing or stale quote rejects the
    order rather than filling at a fabricated price (CONSTRAINT #4). A
    ``limit`` order (``order_type="limit"`` or a positive ``limit_price``) is
    fill-or-reject at that quote, like ``execution.fmp_paper_broker``: a buy
    fills only when quote <= limit, a sell only when quote >= limit. The
    limit is never used as the fill price (that let a $1 buy limit on a $200
    stock fill at $1).

    ``client_order_id`` is the idempotency key: ``PaperAccountStore.apply_fill``
    treats a repeat of an already-FILLED id as a no-op, so a retried or
    double-submitted ticket fills once.

    ``strategy_id`` defaults to ``"Manual Trade"`` -- the real caller is a human
    at the Quick Trade ticket. ``strategy_id``/``pilot_id``/``provenance`` are
    overrides for an automated caller so its fills aren't misclassified as
    manual (see docs/known_issues/paper_trade_strategy_id_vocabulary.md).
    """
    order_id = client_order_id or f"eq_ord_{uuid.uuid4().hex[:12]}"

    if is_live:
        return {
            "ok": False,
            "order_id": None,
            "message": "Live order execution is disabled in Advisory-Only mode. Please use paper mode.",
        }

    symbol = (symbol or "").strip().upper()
    side = (side or "buy").lower().strip()
    if not symbol:
        return {"ok": False, "order_id": order_id, "message": "Symbol is required."}
    if side not in ("buy", "sell"):
        return {"ok": False, "order_id": order_id, "message": f"Unsupported side {side!r}; use 'buy' or 'sell'."}

    try:
        store = PaperAccountStore()
    except Exception:
        logger.exception("Failed to initialize PaperAccountStore")
        return {"ok": False, "order_id": order_id, "message": "Paper account storage is unavailable. Please try again shortly."}

    is_limit = (order_type or "market").strip().lower() == "limit" or bool(limit_price and limit_price > 0)
    if is_limit and not (limit_price and limit_price > 0):
        return {"ok": False, "order_id": order_id, "message": "A limit order needs a positive limit price."}

    # sw219 (2026-11): the same staleness rule the paper marking path uses; a
    # frozen or undated quote rejects the order with the reason, never fills.
    quote_details: Dict[str, Any] = {}
    quote, quote_problem = get_checked_quote(symbol, details=quote_details)
    try:
        fill_price = float(quote) if quote is not None else 0.0
    except (TypeError, ValueError):
        fill_price = 0.0
    if not math.isfinite(fill_price) or fill_price <= 0:
        why = f" ({quote_problem})" if quote_problem else ""
        return {
            "ok": False,
            "order_id": order_id,
            "message": (
                f"No live quote available for {symbol}{why}; order rejected rather than "
                "filled at a stale or fabricated price."
            ),
        }

    if is_limit:
        limit = float(limit_price)
        marketable = fill_price <= limit if side == "buy" else fill_price >= limit
        if not marketable:
            return {
                "ok": False,
                "order_id": order_id,
                "message": (
                    f"Limit {side.upper()} at ${limit:.2f} not marketable: {symbol} quote is "
                    f"${fill_price:.2f}. Paper limit orders are fill-or-reject at the live quote."
                ),
            }

    # A zero, negative or missing size is refused. It used to fall back to one
    # whole share, so an emptied dollar box bought (or sold) a share.
    if dollar_amount is not None:
        if not (math.isfinite(dollar_amount) and dollar_amount > 0):
            return {"ok": False, "order_id": order_id, "message": "Dollar amount must be greater than zero."}
        qty = calculate_stock_sizing(dollar_amount, fill_price, allow_fractional=True)
    elif quantity is not None and math.isfinite(quantity) and quantity > 0:
        qty = float(quantity)
    else:
        return {"ok": False, "order_id": order_id, "message": "Enter a dollar amount or a share quantity greater than zero."}

    if qty <= 0:
        return {"ok": False, "order_id": order_id, "message": "Calculated share quantity must be greater than zero."}

    commission = estimate_commission(qty)
    total_cost = (qty * fill_price) + commission if side == "buy" else (qty * fill_price) - commission

    success = store.apply_fill(
        client_order_id=order_id,
        symbol=symbol,
        side=side,
        qty=qty,
        fill_price=fill_price,
        commission_and_fees=commission,
        strategy_id=strategy_id or "Manual Trade",
        pilot_id=pilot_id,
        provenance=provenance,
    )

    if not success:
        return {
            "ok": False,
            "order_id": order_id,
            "message": f"Order rejected: Insufficient funds or inventory for {side.upper()} {qty:.2f} {symbol}.",
        }

    price_note = last_price_note(quote_details["as_of"]) if "as_of" in quote_details else None
    message = f"Paper stock order filled: {side.upper()} {qty:.2f} shares of {symbol} at ${fill_price:.2f} (Total: ${total_cost:.2f})."
    return {
        "ok": True,
        "order_id": order_id,
        "message": f"{message} {price_note}" if price_note else message,
        "price_note": price_note,
    }
