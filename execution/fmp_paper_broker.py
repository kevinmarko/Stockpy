"""
InvestYo Quant Platform - FMP Paper Broker
==========================================
Paper trading backend using Financial Modeling Prep (FMP) quotes and a local
SQLite store for cash/position tracking. Uses `TieredCostModel` to enforce
realistic commissions, bid-ask spread, slippage, and regulatory fees.

V1 scope (matches main_orchestrator.py's only production caller, which
submits equity market orders exclusively):
  - Market orders: instant fill-or-fail at the current FMP quote.
  - Limit orders: instant fill-or-REJECT -- filled at the quote price only
    if it's already marketable against the limit (immediately executable);
    otherwise rejected. There is no resting-order book, so an unmarketable
    limit order can never later fill on its own -- rejecting it is the
    honest outcome, not silently filling at a price the order didn't ask
    for and not silently accepting an order that will sit forever.
  - Multi-leg options orders (OrderIntent.legs non-empty): priced per leg
    from the caller-supplied leg prices and filled atomically via
    PaperAccountStore.apply_multi_leg_fill. The options import is lazy so
    equity paper trading never depends on the options desk.
"""

import asyncio
import logging
import math
import time
from typing import AsyncIterator, Optional, List
from datetime import datetime, timezone

from execution.broker_base import (
    BrokerBase,
    OrderIntent,
    OrderResult,
    OrderStatus,
    OrderSide,
    OrderType,
    AccountSnapshot,
    PositionSnapshot,
    TradeUpdateEvent
)
from execution.cost_model import TieredCostModel
from execution.trade_context import apply_fill_kwargs
from data.paper_account_store import PaperAccountStore
from data import fmp_client
from settings import settings

logger = logging.getLogger("FMPPaperBroker")

def _short_kwargs(intent: OrderIntent, fill_price: float) -> dict:
    """``apply_fill`` kwargs for an intent allowed to open a short.

    ``{}`` (today's call) unless ``intent.allow_short`` is set on a SELL. Then
    the short is opened only with full cash collateral (``qty * fill_price``),
    the same check ``apply_fill`` applies to option shorts."""
    if not getattr(intent, "allow_short", False) or intent.side != OrderSide.SELL:
        return {}
    return {"allow_short": True, "collateral_required": float(intent.qty) * float(fill_price)}


class FMPPaperBroker(BrokerBase):
    def __init__(self, db_url: Optional[str] = None, *, readonly: bool = False):
        self.store = PaperAccountStore(db_url, readonly=readonly)
        self.cost_model = TieredCostModel()
        self.stream_queue: asyncio.Queue[TradeUpdateEvent] = asyncio.Queue()
        self._readonly = readonly

    async def submit_order(self, intent: OrderIntent) -> OrderResult:
        """Submit an order for execution."""
        if self._readonly:
            return OrderResult(
                client_order_id=intent.client_order_id or "unknown",
                broker_order_id=None,
                status=OrderStatus.ERROR,
                error_message="Cannot submit orders in readonly mode."
            )

        client_order_id = intent.client_order_id or "unknown"

        # 1. Dry-run interception -- the same pattern every broker adapter
        # uses (defense in depth behind OrderManager's own check). Placed before any quote fetch
        # or store write so a dry_run=True intent never touches fmp_client or
        # PaperAccountStore, and OrderManager tests exercising both broker
        # backends see identical dry-run behavior.
        if intent.dry_run:
            logger.info(
                "[DRY-RUN] Would submit %s %s x %.4f @ %s (strategy=%s, coid=%s)",
                intent.side.value.upper(),
                intent.symbol,
                intent.qty,
                intent.limit_price or "MARKET",
                intent.strategy_id,
                client_order_id,
            )
            return OrderResult(
                client_order_id=client_order_id,
                broker_order_id=None,
                status=OrderStatus.ACCEPTED,
                submitted_at=datetime.now(timezone.utc),
            )

        # 2. Check quantity. `not (finite and > 0)`: a NaN qty is False for
        # `qty <= 0` too, and used to slip through to the fill.
        try:
            _qty_ok = math.isfinite(float(intent.qty)) and float(intent.qty) > 0
        except (TypeError, ValueError):
            _qty_ok = False
        if not _qty_ok:
            return self._error_result(
                client_order_id, f"Invalid order quantity {intent.qty}", OrderStatus.REJECTED
            )

        # 3. Multi-leg options execution branch
        if intent.legs:
            try:
                # Self-contained parser (copied from the retired
                # pilots/options_risk.py) so equity paper trading has no
                # options-desk dependency.
                from data.option_symbols import parse_option_symbol

                parsed_legs = []
                signed_prices = []
                strikes = []
                for idx, leg in enumerate(intent.legs):
                    leg_symbol = str(leg.get("symbol", f"{intent.symbol}-LEG-{idx+1}")).upper().strip()
                    parsed_symbol = parse_option_symbol(leg_symbol)
                    if parsed_symbol:
                        strikes.append(parsed_symbol["strike"])
                    raw_side = leg.get("side")
                    if raw_side is None:
                        raw_side = intent.side
                    if hasattr(raw_side, "value"):
                        raw_side = raw_side.value
                    leg_side = str(raw_side).lower().replace("orderside.", "").strip()


                    leg_ratio = float(leg.get("ratio_qty", 1.0))
                    leg_qty = float(intent.qty) * leg_ratio
                    leg_price = float(leg.get("price", leg.get("ask" if leg_side == "buy" else "bid", 0.0)) or 0.0)

                    # If leg price not explicitly given, check for contract data or default limit price
                    if leg_price <= 0 and intent.limit_price and intent.limit_price > 0:
                        leg_price = float(intent.limit_price) / max(1, len(intent.legs))

                    if leg_price <= 0:
                        return self._error_result(
                            client_order_id,
                            f"Missing price for option leg {leg_symbol}; cannot honestly execute.",
                            OrderStatus.REJECTED,
                        )

                    signed_price = (leg_price * leg_ratio) if leg_side == "buy" else (-leg_price * leg_ratio)
                    signed_prices.append(signed_price)

                    parsed_legs.append({
                        "symbol": leg_symbol,
                        "side": leg_side,
                        "qty": leg_qty,
                        "fill_price": leg_price * 100.0,
                    })

                net_price = sum(signed_prices)
                is_debit = net_price >= 0

                # Limit marketability check
                if intent.order_type == OrderType.LIMIT and intent.limit_price is not None:
                    if is_debit and net_price > intent.limit_price:
                        return self._error_result(
                            client_order_id,
                            f"Limit price {intent.limit_price} not marketable at current net debit {net_price}",
                            OrderStatus.REJECTED,
                        )
                    elif not is_debit and abs(net_price) < intent.limit_price:
                        return self._error_result(
                            client_order_id,
                            f"Limit price {intent.limit_price} not marketable at current net credit {abs(net_price)}",
                            OrderStatus.REJECTED,
                        )
                    exec_net_price = intent.limit_price if is_debit else -intent.limit_price
                else:
                    exec_net_price = net_price

                strike_width = None
                if len(strikes) >= 2:
                    strikes_sorted = sorted(strikes)
                    strike_width = abs(strikes_sorted[-1] - strikes_sorted[0])

                commission = 0.65 * intent.qty * len(intent.legs)
                if exec_net_price >= 0:
                    net_cash_impact = -((intent.qty * exec_net_price * 100.0) + commission)
                    collateral = abs(net_cash_impact)
                else:
                    net_cash_impact = (intent.qty * abs(exec_net_price) * 100.0) - commission
                    # Defined-risk collateral for a credit spread is the max
                    # loss (strike width minus credit received), not the
                    # credit itself -- falls back to the credit-only figure
                    # when strikes can't be derived (e.g. a naked short leg
                    # with no offsetting long strike).
                    abs_net_price = abs(exec_net_price)
                    max_risk_per_share = (
                        (strike_width - abs_net_price)
                        if (strike_width and strike_width > abs_net_price)
                        else abs_net_price
                    )
                    collateral = max_risk_per_share * 100.0 * intent.qty

                success = self.store.apply_multi_leg_fill(
                    client_order_id=client_order_id,
                    symbol=intent.symbol,
                    strategy_name=intent.strategy_id or "Multi-Leg Option",
                    contracts=int(intent.qty),
                    legs=parsed_legs,
                    net_cash_impact=net_cash_impact,
                    commission_and_fees=commission,
                    collateral_required=collateral,
                )

                if not success:
                    return self._error_result(
                        client_order_id, "Insufficient funds or collateral for multi-leg order", OrderStatus.REJECTED
                    )

                broker_order_id = f"FMP-{client_order_id}"
                now = datetime.now(timezone.utc)
                res = OrderResult(
                    client_order_id=client_order_id,
                    broker_order_id=broker_order_id,
                    status=OrderStatus.FILLED,
                    filled_qty=intent.qty,
                    filled_avg_price=abs(exec_net_price),
                    submitted_at=now,
                    filled_at=now,
                )
                event = TradeUpdateEvent(
                    event_type="fill",
                    broker_order_id=broker_order_id,
                    client_order_id=client_order_id,
                    symbol=intent.symbol,
                    side=intent.side,
                    filled_qty=intent.qty,
                    filled_avg_price=abs(exec_net_price),
                    timestamp=now,
                )
                try:
                    self.stream_queue.put_nowait(event)
                except Exception as e:
                    logger.error(f"FMPPaperBroker: Failed to enqueue stream event: {e}")
                return res

            except Exception as exc:
                logger.error(f"FMPPaperBroker multi-leg execution error: {exc}")
                return self._error_result(client_order_id, f"Multi-leg execution failed: {exc}")

        # 4. Single equity order: Fetch live quote
        try:

            # quote() returns a list of dicts, e.g. [{"symbol": "AAPL", "price": 150.0, "marketCap": 2e9}]
            resp = await asyncio.to_thread(fmp_client.quote, intent.symbol)
            if not resp or not isinstance(resp, list):
                logger.error(f"FMPPaperBroker: Empty or invalid quote for {intent.symbol}")
                return self._error_result(client_order_id, "Quote not found or invalid format")

            quote_data = resp[0]
            raw_price = float(quote_data.get("price", 0.0))
            if not (math.isfinite(raw_price) and raw_price > 0):  # NaN-safe
                logger.error(f"FMPPaperBroker: Invalid price {raw_price} for {intent.symbol}")
                return self._error_result(client_order_id, f"Invalid price {raw_price}")

            # A fill must be priced off a CURRENT quote. On a holiday, early
            # close or trading halt FMP keeps serving the last trade; filling
            # at that stale price is a fill no real market order would get.
            # A quote of UNKNOWN age (no timestamp, or one that is not a
            # finite, representable epoch -- e.g. NaN, which used to compare
            # as fresh) is treated exactly like a too-old one (fail closed),
            # including the yfinance fallback below. The parse is shared with
            # FMPProvider (data/market_data.py::parse_fmp_quote_timestamp).
            max_age = float(getattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900) or 0)
            if max_age > 0:
                from data.market_data import parse_fmp_quote_timestamp

                quote_dt, ts_reason = parse_fmp_quote_timestamp(quote_data.get("timestamp"))
                quote_age = None if quote_dt is None else time.time() - quote_dt.timestamp()
                if quote_age is None or quote_age > max_age:
                    if quote_age is not None:
                        reason = f"quote is {quote_age:.0f}s old (max {max_age:.0f}s)"
                    elif quote_data.get("timestamp") is None:
                        reason = "quote has no timestamp"
                    else:
                        reason = f"quote age unknown: {ts_reason}"
                    # The yfinance fallback only ever prices a POSITION-
                    # REDUCING order (a SELL of a held long, a BUY covering a
                    # held short). An entry was sized and risk-gated on the
                    # frozen FMP price, so filling it at a different live
                    # price would breach the caps it was checked against
                    # with no drift bound; entries keep the rejection.
                    # Both calls do blocking I/O (SQLite read, yfinance), so
                    # they run together off the event loop.
                    def _fallback() -> Optional[float]:
                        return (
                            self._fresh_fallback_price(intent.symbol, max_age, reason)
                            if self._reduces_existing_position(intent)
                            else None
                        )

                    fallback_price = await asyncio.to_thread(_fallback)
                    if fallback_price is None:
                        logger.warning(f"FMPPaperBroker: rejecting {intent.symbol}: {reason}")
                        return self._error_result(
                            client_order_id, f"Stale quote: {reason}", OrderStatus.REJECTED
                        )
                    raw_price = fallback_price

            # marketCap is genuinely unmeasured when FMP omits it, not zero --
            # a fabricated 0.0 previously routed straight into
            # TieredCostModel.get_liquidity_tier's smallest-market-cap bucket
            # ("illiquid", 20.0 bps) instead of its unknown-market-cap
            # fallback ("large_cap", 1.0 bps), a ~20x cost misclassification
            # (CONSTRAINT #4: missing data must surface as None, never a
            # fabricated default that looks like a real measurement).
            raw_market_cap = quote_data.get("marketCap")
            market_cap = float(raw_market_cap) if raw_market_cap else None

        except Exception as e:
            logger.error(f"FMPPaperBroker: Failed to fetch quote for {intent.symbol}: {e}")
            return self._error_result(client_order_id, f"FMP quote failed: {e}")

        # 4. Limit orders: no resting-order book in V1, so an order that
        # isn't marketable RIGHT NOW against the current quote is honestly
        # rejected rather than silently filled at a price the order never
        # asked for, or silently accepted and left to sit forever.
        if intent.order_type == OrderType.LIMIT:
            if intent.limit_price is None:
                return self._error_result(
                    client_order_id, "LIMIT order missing limit_price", OrderStatus.REJECTED
                )
            marketable = (
                raw_price <= intent.limit_price
                if intent.side == OrderSide.BUY
                else raw_price >= intent.limit_price
            )
            if not marketable:
                return self._error_result(
                    client_order_id,
                    f"Limit price {intent.limit_price} not marketable at current quote "
                    f"{raw_price} (FMPPaperBroker has no resting-order book in V1)",
                    OrderStatus.REJECTED,
                )

        # 5. Calculate execution costs
        costs = self.cost_model.calculate_cost(
            side=intent.side.value,
            shares=intent.qty,
            price=raw_price,
            order_type=intent.order_type.value,
            market_cap=market_cap
        )
        
        # TieredCostModel.calculate_cost's total_dollars already bundles
        # commission, SEC/TAF fees, spread, and slippage into one figure. V1
        # applies it as a flat cash deduction against the raw quote price
        # rather than adjusting the fill price itself -- simpler, and the
        # net cash impact to the paper account is identical either way.
        total_cost_dollars = costs["total_dollars"]
        commission_and_fees = total_cost_dollars
        fill_price = raw_price
        
        # 6. Apply Fill
        # Decision context (execution/trade_context.py) becomes extra
        # apply_fill kwargs: an entry snapshot on open, a real close_reason +
        # exit_context_json on close. No context -> {} -> the exact call this
        # broker always made. Telemetry only: a failure here never blocks the
        # fill.
        try:
            context_kwargs = apply_fill_kwargs(getattr(intent, "decision_context", None))
        except Exception as ctx_err:  # noqa: BLE001
            logger.warning(f"FMPPaperBroker: decision context ignored for {intent.symbol}: {ctx_err}")
            context_kwargs = {}
        # A/B/C rule-testing arm tag: forwarded only when set, so an untagged
        # intent makes exactly the apply_fill call it always made.
        _arm = getattr(intent, "experiment_arm", None)
        arm_kwargs = {"experiment_arm": _arm} if _arm else {}
        success = await asyncio.to_thread(
            self.store.apply_fill,
            client_order_id=client_order_id,
            symbol=intent.symbol,
            side=intent.side.value,
            qty=intent.qty,
            fill_price=fill_price,
            commission_and_fees=commission_and_fees,
            target_qty=getattr(intent, "target_qty", None),
            status=OrderStatus.FILLED.value,
            strategy_id=getattr(intent, "strategy_id", "untagged"),
            **arm_kwargs,
            **context_kwargs,
            **_short_kwargs(intent, fill_price),
        )
        
        if not success:
            return self._error_result(client_order_id, "Insufficient funds or inventory", OrderStatus.REJECTED)
            
        # 7. Result and Stream Event
        broker_order_id = f"FMP-{client_order_id}"
        now = datetime.now(timezone.utc)
        
        result = OrderResult(
            client_order_id=client_order_id,
            broker_order_id=broker_order_id,
            status=OrderStatus.FILLED,
            filled_qty=intent.qty,
            filled_avg_price=fill_price,
            submitted_at=now,
            filled_at=now
        )
        
        event = TradeUpdateEvent(
            event_type="fill",
            broker_order_id=broker_order_id,
            client_order_id=client_order_id,
            symbol=intent.symbol,
            side=intent.side,
            filled_qty=intent.qty,
            filled_avg_price=fill_price,
            timestamp=now
        )
        
        # Push to stream
        try:
            self.stream_queue.put_nowait(event)
        except Exception as e:
            logger.error(f"FMPPaperBroker: Failed to enqueue stream event: {e}")
            
        return result

    async def get_live_quote_price(self, symbol: str) -> Optional[float]:
        """The current FMP quote this broker would fill a ``symbol`` order at,
        or None when it cannot give one (empty/invalid quote, non-positive or
        non-finite price, or older than ``PAPER_FILL_MAX_QUOTE_AGE_SECONDS``).

        Same ``fmp_client.quote`` call and the same validity/freshness rules as
        ``submit_order`` (no new vendor path, and no yfinance fallback: a caller
        sizing an order needs the price the fill will use). Never raises.
        """
        try:
            resp = await asyncio.to_thread(fmp_client.quote, symbol)
            if not resp or not isinstance(resp, list):
                return None
            quote_data = resp[0]
            price = float(quote_data.get("price", 0.0))
            if not (math.isfinite(price) and price > 0):
                return None
            max_age = float(getattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900) or 0)
            if max_age > 0:
                from data.market_data import parse_fmp_quote_timestamp

                quote_dt, _reason = parse_fmp_quote_timestamp(quote_data.get("timestamp"))
                if quote_dt is None or time.time() - quote_dt.timestamp() > max_age:
                    return None
            return price
        except Exception as exc:  # noqa: BLE001 - fail closed: no quote, no sizing
            logger.warning(f"FMPPaperBroker: live quote for {symbol} unavailable: {exc}")
            return None

    def _reduces_existing_position(self, intent: OrderIntent) -> bool:
        """True only when ``intent`` shrinks an existing paper position.

        A SELL of at most the held long qty, or a BUY of at most the held
        short qty, for the same ``(symbol, strategy_id)`` the fill would book
        against (``PaperAccountStore.apply_fill``'s lookup). Anything else --
        no position, an entry, an add, or an order that would flip the
        position through zero -- is not reducing. Any lookup failure returns
        False (fail closed: the order is rejected as stale, as before).
        """
        try:
            from data.paper_account_store import PaperPosition, _QTY_EPSILON
            from db_config import session_scope

            qty = float(intent.qty)
            if not qty > 0:
                return False
            strategy_id = getattr(intent, "strategy_id", "untagged")
            with session_scope(self.store.Session) as session:
                row = (
                    session.query(PaperPosition.qty)
                    .filter_by(symbol=str(intent.symbol).upper(), strategy_id=strategy_id)
                    .first()
                )
            held = float(row[0]) if row is not None and row[0] is not None else 0.0
            if intent.side == OrderSide.SELL:
                return held > _QTY_EPSILON and qty <= held + _QTY_EPSILON
            if intent.side == OrderSide.BUY:
                return held < -_QTY_EPSILON and qty <= -held + _QTY_EPSILON
            return False
        except Exception as exc:  # noqa: BLE001 - fail closed
            logger.warning(
                f"FMPPaperBroker: could not tell whether {intent.symbol} order reduces a position: {exc}"
            )
            return False

    @staticmethod
    def _fresh_fallback_price(symbol: str, max_age: float, fmp_reason: str) -> Optional[float]:
        """A fill price from yfinance when FMP's quote is stale, else None.

        Opt-in (``settings.PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED``, default
        off): FMP can stop updating one symbol's ``/quote`` (ET froze at
        2026-10-16 while it kept trading), which left that paper position
        impossible to close. The caller only asks for position-reducing
        orders (``_reduces_existing_position``); entries keep the rejection.
        The fallback is held to the same freshness rule
        as FMP -- the latest 1-minute bar's OWN timestamp must be within
        ``max_age`` -- so it never fills at a stale price either. Any failure
        returns None and the caller rejects exactly as before (fail closed).
        """
        if not bool(getattr(settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", False)):
            return None
        try:
            from data.market_data import YFinanceProvider

            trade = YFinanceProvider().get_latest_trade(symbol)
        except Exception as exc:  # noqa: BLE001 - fail closed
            logger.warning(f"FMPPaperBroker: yfinance fallback for {symbol} failed: {exc}")
            return None
        if trade is None:
            logger.warning(
                f"FMPPaperBroker: FMP {fmp_reason} for {symbol}; yfinance has no trade today either"
            )
            return None
        price, traded_at = trade
        age = time.time() - traded_at.timestamp()
        if age > max_age:
            logger.warning(
                f"FMPPaperBroker: FMP {fmp_reason} for {symbol}; yfinance's last trade is "
                f"{age:.0f}s old too (max {max_age:.0f}s)"
            )
            return None
        logger.warning(
            f"FMPPaperBroker: FMP {fmp_reason} for {symbol}; filling at yfinance's "
            f"last 1-minute trade {price} ({age:.0f}s old) "
            "(PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED)"
        )
        return price

    def _error_result(self, client_order_id: str, message: str, status: OrderStatus = OrderStatus.ERROR) -> OrderResult:
        now = datetime.now(timezone.utc)
        return OrderResult(
            client_order_id=client_order_id,
            broker_order_id=None,
            status=status,
            error_message=message,
            submitted_at=now
        )

    async def cancel_order(self, broker_order_id: str) -> bool:
        """Cancel an open order."""
        # All our paper orders fill or reject immediately.
        return False

    async def get_open_positions(self) -> List[PositionSnapshot]:
        """Get all open positions."""
        # Using a threadpool if it were purely async, but SQLite reads are fast.
        # Real production would run this via asyncio.to_thread
        return await asyncio.to_thread(self.store.get_open_positions)

    async def get_account(self) -> AccountSnapshot:
        """Get the current account snapshot."""
        return await asyncio.to_thread(self.store.get_account)

    async def get_orders(self, status: Optional[str] = None, limit: int = 100) -> List[OrderResult]:
        """Get order history."""
        return await asyncio.to_thread(self.store.get_orders, status, limit)

    async def stream_trade_updates(self) -> AsyncIterator[TradeUpdateEvent]:
        """Stream real-time trade updates."""
        while True:
            event = await self.stream_queue.get()
            yield event
            self.stream_queue.task_done()
