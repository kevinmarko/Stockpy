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
  - Extended-hours orders (OrderIntent.session "pre"/"post", paper only):
    LIMIT fill-or-REJECT at the real ask (BUY) / bid (SELL) of the caller's
    injected ExtendedQuoteBook, only while the wall clock is in that
    session (always on for paper; no switch). The quote used is returned in
    OrderResult.quote_context.
  - Stale FMP quote (regular session): when the FMP /quote is older than
    PAPER_FILL_MAX_QUOTE_AGE_SECONDS (or of unknown age) and the injected
    ExtendedQuoteBook holds a FRESH bid/ask (same age rule, printed since
    today's 09:30 ET open; PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED,
    default on), a SELL fills at
    the bid and a BUY at the ask (cost model once, spread_paid), recorded as
    price_source "bid_ask_fallback" with the quote age; else rejected as
    before (FMPPaperBroker._bid_ask_fallback).
  - FMP unavailable (regular session, 2026-12-01): when FMP's /quote call
    FAILS with an outage (429, usage-limit body, 5xx, transport error, open
    cooldown: data/fmp_client.py::is_outage; never a bad key, an out-of-plan
    endpoint or a bad symbol), the order (and get_live_quote_price, which the
    sleeves size with) is priced at Yahoo's latest 1-minute trade, held to
    PAPER_FILL_MAX_QUOTE_AGE_SECONDS and printed today since the 09:30 ET
    open, only while the wall clock is in the regular session
    (PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED, default on, and
    FMP_FALLBACK_ENABLED). Tagged quote_source "yahoo_fmp_unavailable"; else
    rejected as before. Extended hours never use it (FMPPaperBroker.
    _yahoo_outage_quote). Every regular fill's fill_context carries
    quote_source.
  - Volume awareness (equity fills, 2026-11-25): an order above the
    participation cap (PAPER_FILL_MAX_ADV_PARTICIPATION x ADV in regular
    hours, PAPER_EXT_MAX_ADV_PARTICIPATION x ADV in extended hours; the
    displayed touch size is disclosed, not enforced) fills up to the cap as PARTIALLY_FILLED, the rest
    cancelled; regular-hours costs add a square-root market-impact term and
    price an unknown market cap (after the FMP profile) at the mid tier. The
    details are in OrderResult.fill_context (see _volume_plan).
  - Multi-leg options orders (OrderIntent.legs non-empty): priced per leg
    from the caller-supplied leg prices and filled atomically via
    PaperAccountStore.apply_multi_leg_fill. The options import is lazy so
    equity paper trading never depends on the options desk.
"""

import asyncio
import json
import logging
import math
import threading
import time
import weakref
from typing import AsyncIterator, Dict, Optional, List, Tuple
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

#: Upper bound on the stored fill context (paper_orders.fill_context_json).
#: Above it the free-text notes are cut first; the numbers are always kept.
_FILL_CONTEXT_MAX_CHARS = 8192


def _fetch_fill_quote(symbol: str):
    """``fmp_client.quote(symbol)`` for a fill or a fill-price check.

    A named function in this module on purpose: ``asyncio.to_thread`` runs it on
    a ``concurrent.futures`` worker whose stack otherwise holds only FMP
    plumbing, so the FMP byte ledger (``data/fmp_usage.py::caller_label``)
    labelled these requests ``concurrent.futures.thread:run``. This frame names
    the paper broker instead. Same request, same freshness: a fill never reuses
    a cached quote."""
    return fmp_client.quote(symbol)


def _validated_quote_price(resp) -> Optional[float]:
    """The price of a raw FMP ``/quote`` answer when this broker would size on
    it: a list whose first row has a finite, positive ``price`` and, when
    ``PAPER_FILL_MAX_QUOTE_AGE_SECONDS`` is set, a vendor timestamp no older
    than that. Else None (never a fabricated price). May raise on a malformed
    row; callers fail closed."""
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


def _json_safe(value):
    """``value`` with every non-finite float replaced by None (recursively), so
    the stored JSON is strict (no NaN/Infinity a JavaScript reader rejects) and
    an unmeasured number stays null, never a sentinel."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _fill_context_json(fill_context) -> Optional[str]:
    """``OrderResult.fill_context`` as the JSON stored on the filled
    ``paper_orders`` row, or None (nothing to store, or it could not be
    serialized: logged, and the fill goes ahead without it). Never raises."""
    if not isinstance(fill_context, dict) or not fill_context:
        return None
    try:
        safe = _json_safe(fill_context)
        out = json.dumps(safe, sort_keys=True, default=str, allow_nan=False)
        if len(out) > _FILL_CONTEXT_MAX_CHARS:
            notes = safe.get("notes") if isinstance(safe.get("notes"), list) else []
            safe["notes"] = [str(n)[:200] for n in notes[:5]] + ["(notes truncated)"]
            out = json.dumps(safe, sort_keys=True, default=str, allow_nan=False)
        if len(out) > _FILL_CONTEXT_MAX_CHARS:
            logger.warning("FMPPaperBroker: fill context too large to store (%d chars)", len(out))
            return None
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"FMPPaperBroker: fill context not stored: {exc}")
        return None


def _short_kwargs(intent: OrderIntent, fill_price: float, qty: Optional[float] = None) -> dict:
    """``apply_fill`` kwargs for an intent allowed to open a short.

    ``{}`` (today's call) unless ``intent.allow_short`` is set on a SELL. Then
    the short is opened only with full cash collateral (``qty * fill_price``;
    ``qty`` = the quantity actually filled, default the intent's), the same
    check ``apply_fill`` applies to option shorts."""
    if not getattr(intent, "allow_short", False) or intent.side != OrderSide.SELL:
        return {}
    q = float(intent.qty) if qty is None else float(qty)
    return {"allow_short": True, "collateral_required": q * float(fill_price)}


# The tier an unknown market cap is priced at on a paper fill (after the quote
# and the FMP profile both had none): the middle tier, not the cheapest
# (docs/known_issues/paper_unknown_market_cap_tier_2026_11.md).
PAPER_UNKNOWN_CAP_TIER = "mid_cap"


def _floor_qty(cap: float, ordered: float) -> float:
    """``cap`` rounded down: whole shares for a whole-share order, else to 1e-6."""
    if abs(ordered - round(ordered)) < 1e-9:
        return float(math.floor(cap + 1e-9))
    return math.floor(cap * 1e6 + 1e-6) / 1e6


def _finite_or_none(value) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _merge_json(raw: Optional[str], extra: dict) -> str:
    """``raw`` (a JSON object string or None) with ``extra``'s keys added.
    A non-object ``raw`` is kept under ``"original"``."""
    import json

    base: dict = {}
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = raw
        base = parsed if isinstance(parsed, dict) else {"original": parsed}
    base.update(extra)
    return json.dumps(base, default=str)


def _with_ext_session(context_kwargs: dict, quote_context: dict, decision_context) -> dict:
    """``context_kwargs`` plus the extended-hours session tag (see the caller).
    Never raises: on any failure the kwargs are returned unchanged."""
    try:
        out = dict(context_kwargs)
        session = quote_context.get("session")
        quote = {k: v for k, v in quote_context.items() if k != "session"}
        extra = {"ext_quote": quote} if quote else {}  # a regular fill has no ext quote
        kind = decision_context.get("kind") if isinstance(decision_context, dict) else None
        if kind == "entry":
            out["key_indicators_json"] = _merge_json(
                out.get("key_indicators_json"), {"session": session, **extra},
            )
        # Merge into a closing fill's exit context when one was built. NULL
        # still means "context unavailable": a decision context that carries
        # the key with None (build_exit_context failed) stays NULL. An exit
        # context whose caller never builds an exit_context_json at all (the
        # forward-test / module sleeves' {"kind": "exit", "close_reason"})
        # gets a fresh one with just the session, so their closes are tagged
        # too. An opening BUY (entry or no context) never gets one.
        if out.get("exit_context_json") is not None:
            out["exit_context_json"] = _merge_json(
                out.get("exit_context_json"), {"exit_session": session, **extra},
            )
        elif kind == "exit" and "exit_context_json" not in decision_context:
            out["exit_context_json"] = _merge_json(None, {"exit_session": session, **extra})
        return out
    except Exception as exc:  # noqa: BLE001 - telemetry only, never blocks the fill
        logger.warning("FMPPaperBroker: extended session tag not recorded: %s", exc)
        return context_kwargs


#: ``OrderResult.quote_context["price_source"]`` (and the ledger's
#: ``fill_price_source``) of a fill priced off the quote book's bid/ask because
#: the FMP ``/quote`` was stale.
BID_ASK_FALLBACK_SOURCE = "bid_ask_fallback"

#: An ENTRY (an order that does not reduce a held position) was sized and
#: risk-gated on the stale FMP price. Its bid/ask fallback fill is allowed only
#: when the book price is within this many bps of that price; past it the
#: order is rejected as stale, as before. Exits are not bounded (they reduce
#: risk, and a stuck exit is the failure this fallback fixes).
_BID_ASK_FALLBACK_MAX_ENTRY_DRIFT_BPS = 100.0
#: The ``"; quote book: <why>"`` reason when that drift bound refused an entry.
BID_ASK_FALLBACK_ENTRY_DRIFT = "entry_drift"


def _with_fill_source(context_kwargs: dict, fallback_context: dict, decision_context,
                      *, strict: bool = False) -> dict:
    """``context_kwargs`` plus the bid/ask-fallback price source: an entry
    snapshot gets ``key_indicators_json["fill_price_source"/"fallback_quote"]``,
    a closing fill's exit context ``exit_context_json[...]`` (same placement
    rules as :func:`_with_ext_session`). Never raises: on any failure the kwargs
    are returned unchanged (telemetry only, never blocks the fill)."""
    try:
        out = dict(context_kwargs)
        extra = {
            "fill_price_source": fallback_context.get("price_source"),
            "fallback_quote": {k: v for k, v in fallback_context.items() if k != "price_source"},
        }
        kind = decision_context.get("kind") if isinstance(decision_context, dict) else None
        if kind == "entry":
            out["key_indicators_json"] = _merge_json(out.get("key_indicators_json"), extra)
        if out.get("exit_context_json") is not None:
            out["exit_context_json"] = _merge_json(out.get("exit_context_json"), extra)
        elif kind == "exit" and "exit_context_json" not in decision_context:
            out["exit_context_json"] = _merge_json(None, extra)
        return out
    except Exception as exc:  # noqa: BLE001 - telemetry only
        if strict:
            # A Yahoo-priced (FMP outage) fill must carry its source, or it is
            # not booked at all (the caller rejects it).
            raise
        logger.warning("FMPPaperBroker: bid/ask fallback source not recorded: %s", exc)
        return context_kwargs


#: ``fill_context["quote_source"]`` of every regular-hours equity fill (and
#: the ledger's ``fill_price_source`` for the fallbacks): which quote priced it.
FMP_QUOTE_SOURCE = "fmp_quote"
YFINANCE_STALE_FALLBACK_SOURCE = "yfinance_stale_fallback"
#: Priced at Yahoo's latest 1-minute trade because FMP's /quote was
#: unavailable (an outage, not a stale quote): FMPPaperBroker._yahoo_outage_quote.
YAHOO_FMP_UNAVAILABLE_SOURCE = "yahoo_fmp_unavailable"

#: A Yahoo quote fetched by the FMP-outage fallback is reused for this long
#: (keyed by symbol, keeping the bar's ORIGINAL time, its age re-checked at
#: every use), so an order is sized (get_live_quote_price) and filled
#: (submit_order) off the same Yahoo trade with one fetch.
_YAHOO_OUTAGE_MEMO_TTL_SECONDS = 60.0
#: Split guard: a Yahoo-priced fill in a symbol with an open paper position
#: whose split check has not succeeded this ET session is rejected when the
#: Yahoo price is more than this fraction away from every open position's
#: average entry (an unapplied split would look exactly like that).
_YAHOO_SPLIT_GUARD_MAX_DEVIATION = 0.30
#: A bar start this many seconds in the future is clock skew; beyond it the
#: quote is rejected (its age is unknown).
_YAHOO_MAX_FUTURE_SKEW_SECONDS = 60.0

_YAHOO_OUTAGE_LOCK = threading.Lock()
# symbol -> (price, traded_at_utc, stored_monotonic), or for a memoised Yahoo miss
# (None, None, stored_monotonic, reject_code, detail)
_YAHOO_OUTAGE_MEMO: Dict[str, tuple] = {}
# id(cycle owner: the shared quote book, else the broker) -> Yahoo fetches made.
# The entry is dropped when its owner is garbage-collected (weakref.finalize),
# so a recycled id never inherits an old cycle's count.
_YAHOO_OUTAGE_FETCHES: Dict[int, int] = {}
# reject reason code -> count this process (telemetry for the log lines).
_YAHOO_OUTAGE_REJECTS: Dict[str, int] = {}


def _yahoo_fetch_allowed(owner) -> bool:
    """Take one Yahoo fetch from ``owner``'s per-cycle budget
    (``PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE``). False = over the
    cap (or the cap is 0). Never raises."""
    try:
        cap = int(getattr(settings, "PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE", 400) or 0)
    except (TypeError, ValueError):
        cap = 0
    if cap <= 0:
        return False
    key = id(owner)
    with _YAHOO_OUTAGE_LOCK:
        n = _YAHOO_OUTAGE_FETCHES.get(key)
        if n is None:
            n = 0
            try:
                weakref.finalize(owner, _YAHOO_OUTAGE_FETCHES.pop, key, None)
            except TypeError:  # not weak-referenceable: the count just lives on
                pass
        if n >= cap:
            return False
        _YAHOO_OUTAGE_FETCHES[key] = n + 1
        return True


def _note_yahoo_reject(code: str, symbol: str, detail: str) -> None:
    """Count and log one FMP-outage fallback refusal (A7: log lines are the
    telemetry). Never raises."""
    try:
        with _YAHOO_OUTAGE_LOCK:
            n = _YAHOO_OUTAGE_REJECTS.get(code, 0) + 1
            _YAHOO_OUTAGE_REJECTS[code] = n
        logger.warning(
            "FMPPaperBroker: FMP unavailable for %s; Yahoo fallback refused (%s, #%d this process): %s",
            symbol, code, n, detail,
        )
    except Exception:  # noqa: BLE001
        pass


def yahoo_outage_reject_counts() -> Dict[str, int]:
    """Snapshot of the FMP-outage fallback's refusals by reason code."""
    with _YAHOO_OUTAGE_LOCK:
        return dict(_YAHOO_OUTAGE_REJECTS)


def _wall_clock_utc() -> datetime:
    """The real current UTC time (tests patch this)."""
    return datetime.now(timezone.utc)


def _ext_codes():
    """execution/extended_quotes.py (reason codes), imported lazily."""
    from execution import extended_quotes

    return extended_quotes


class FMPPaperBroker(BrokerBase):
    #: Optional ``symbol -> raw /quote answer`` used in place of
    #: :func:`_fetch_fill_quote` for regular-hours sizing and fills. Set only by
    #: ``execution/agent_paper.py``, whose two arms must fill a symbol off one
    #: answer per cycle; every validity and age rule below still applies.
    fill_quote_fn = None
    #: True: the participation cap counts only the ordering strategy's own fills
    #: in the window, not every strategy's. Set only by
    #: ``execution/agent_paper.py``: its two arms are alternatives to each
    #: other, so one arm's fill must not shrink the other's.
    cap_per_strategy = False

    def __init__(self, db_url: Optional[str] = None, *, readonly: bool = False, quote_book=None,
                 ledger: str = "main", starting_cash: Optional[float] = None):
        # Extended-hours quote source (execution/extended_quotes.py
        # ExtendedQuoteBook), injected by the caller so one book is shared per
        # cycle. None = extended-session intents are rejected; there is no
        # private fallback book.
        self._quote_book = quote_book
        # ``ledger`` / ``starting_cash``: see PaperAccountStore.__init__. The
        # paper-lab and paper-sleeves ledgers are opened through
        # execution/paper_lab_ledger.py / execution/paper_sleeves_ledger.py,
        # never by passing ledger="lab" / "sleeves" by hand.
        self.store = PaperAccountStore(db_url, readonly=readonly, ledger=ledger,
                                       starting_cash=starting_cash)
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

        # 1a. Wrong ledger (2026-11-25, execution/paper_lab_ledger.py): a lab/
        # sleeve on the main ledger, or anything else on the paper-lab ledger,
        # is rejected here with its real reason and before any quote fetch.
        # The store refuses it too (writing nothing); without this check the
        # broker would report that refusal as "Insufficient funds".
        ledger_refusal = self.store._ledger_refusal(intent.strategy_id)
        if ledger_refusal is not None:
            logger.error("FMPPaperBroker: rejecting %s: %s", client_order_id, ledger_refusal)
            return self._error_result(client_order_id, ledger_refusal, OrderStatus.REJECTED)

        # 1b. Idempotency: a client_order_id the ledger already FILLED returns
        # that stored fill -- its own price, qty and time -- with no quote
        # fetch, no cost calculation and no second stream event. The store's
        # apply_fill is a no-op for it anyway; before this the broker priced
        # the retry off a NEW quote (or rejected it on a stale one) and
        # reported that as the fill
        # (docs/known_issues/paper_filled_retry_repriced_2026_11.md). Only for
        # a real id: the "unknown" placeholder is shared by id-less intents.
        if intent.client_order_id:
            try:
                stored = await asyncio.to_thread(self.store.get_filled_order, client_order_id)
            except Exception as exc:  # noqa: BLE001 - fall through; apply_fill still dedups
                logger.warning(f"FMPPaperBroker: filled-order lookup for {client_order_id} failed: {exc}")
                stored = None
            if stored is not None:
                logger.info(
                    "FMPPaperBroker: %s already FILLED (%s x %s @ %s); returning the stored fill.",
                    client_order_id, intent.symbol, stored.filled_qty, stored.filled_avg_price,
                )
                return stored

        # 1c. Sleeves switch (execution/paper_sleeves_ledger.py): after the
        # switch the MAIN ledger refuses a paper-sleeve order that would open
        # or add exposure (legacy sleeve positions may still be reduced or
        # closed here). Rejected with its real reason before any quote fetch;
        # apply_fill repeats the check under the account lock. While the
        # switch date is unset this reads the main database's switch marker at
        # most once a minute per database (a good "no marker" read is reused,
        # and a failed read reuses it too); only a process that never read the
        # marker successfully fails closed, with its own "marker unreadable"
        # reason (execution/paper_sleeves_ledger.py::entries_moved_reason).
        from execution.module_sleeve_ids import is_paper_sleeve_strategy

        switch_refusal = None
        if is_paper_sleeve_strategy(intent.strategy_id):
            try:
                switch_refusal = await asyncio.to_thread(
                    self.store.ledger_refusal_for_intent,
                    intent.strategy_id, intent.symbol, intent.side, intent.qty)
            except Exception as exc:  # noqa: BLE001 -- apply_fill stays authoritative
                logger.warning("FMPPaperBroker: sleeves-switch check for %s failed: %s", client_order_id, exc)
                switch_refusal = None
        if isinstance(switch_refusal, str) and switch_refusal:
            logger.error("FMPPaperBroker: rejecting %s: %s", client_order_id, switch_refusal)
            return self._error_result(client_order_id, switch_refusal, OrderStatus.REJECTED)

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

        # 2b. Paper extended session ("pre"/"post"). None / "regular" skips all
        # of this and takes the unchanged regular path below.
        ext_session = getattr(intent, "session", None)
        if ext_session not in (None, "regular", "pre", "post"):
            return self._error_result(
                client_order_id, f"unknown order session '{ext_session}'", OrderStatus.REJECTED,
                quote_context={"session": ext_session, "reject_reason": _ext_codes().EXT_UNKNOWN_SESSION},
            )
        if ext_session not in ("pre", "post"):
            ext_session = None
        if ext_session and intent.legs:
            return self._error_result(
                client_order_id,
                "Extended-hours orders are not supported for multi-leg/options intents",
                OrderStatus.REJECTED,
                quote_context={"session": ext_session, "reject_reason": _ext_codes().EXT_MULTI_LEG},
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

                    # A leg with no real price (price / ask / bid) rejects the
                    # whole order below. It used to borrow limit_price / n_legs,
                    # a made-up price (CONSTRAINT #4;
                    # docs/known_issues/paper_multileg_fabricated_leg_price_2026_11.md).
                    if not (math.isfinite(leg_price) and leg_price > 0):  # NaN passes `<= 0`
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
                # The limit only BOUNDS the fill (checked above); the order books
                # at the legs' own net price. It used to book AT the limit,
                # overpaying a debit / under-receiving a credit by the gap
                # (docs/known_issues/paper_multileg_limit_sets_price_2026_11.md).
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

        order_kind = None
        spread_paid = False
        quote_context = None
        # Which quote priced a regular-hours fill (fill_context["quote_source"]).
        quote_source = None
        # Set only when a stale FMP quote was replaced by a fresh book bid/ask
        # (_bid_ask_fallback): the fill's price source, recorded on the result
        # and in the ledger's entry/exit context.
        fallback_context = None
        if ext_session:
            # Extended hours: LIMIT only, filled at the real bid (SELL) / ask
            # (BUY) of the caller's shared quote book, only when marketable
            # against the limit. The limit bounds the fill, never sets it.
            ext_fill = await self._extended_fill_price(intent, ext_session, client_order_id)
            if isinstance(ext_fill, OrderResult):
                return ext_fill
            raw_price, quote_context = ext_fill
            market_cap = None
            order_kind = f"ext_{ext_session}"
            spread_paid = True
        else:
            # 4. Single equity order: Fetch live quote
            quote_fetched = False
            try:

                # quote() returns a list of dicts, e.g. [{"symbol": "AAPL", "price": 150.0, "marketCap": 2e9}]
                resp = await asyncio.to_thread(self.fill_quote_fn or _fetch_fill_quote, intent.symbol)
                quote_fetched = True
                quote_source = FMP_QUOTE_SOURCE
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
                        # Is this order reducing a held position? (blocking
                        # SQLite read, off the event loop.)
                        reduces = await asyncio.to_thread(self._reduces_existing_position, intent)
                        # First choice: a FRESH real bid/ask from the cycle's
                        # shared quote book (SELL at the bid, BUY at the ask),
                        # held to the same age rule. None = nothing fresh.
                        bid_ask, book_why = await self._bid_ask_fallback(
                            intent, max_age=max_age, fmp_price=raw_price,
                            fmp_age=quote_age, fmp_reason=reason, reduces=reduces,
                        )
                        if bid_ask is None and book_why:
                            # Why the book could not rescue it, in the reject
                            # reason (and so in paper_stuck_exits).
                            reason = f"{reason}; quote book: {book_why}"
                        if bid_ask is not None:
                            raw_price, fallback_context = bid_ask
                            spread_paid = True
                        # The yfinance fallback only ever prices a POSITION-
                        # REDUCING order (a SELL of a held long, a BUY covering a
                        # held short). An entry was sized and risk-gated on the
                        # frozen FMP price, so filling it at a different live
                        # price would breach the caps it was checked against
                        # with no drift bound; entries keep the rejection.
                        if bid_ask is not None:
                            fallback_price = raw_price
                        elif reduces:
                            fallback_price = await asyncio.to_thread(
                                self._fresh_fallback_price, intent.symbol, max_age, reason,
                            )
                        else:
                            fallback_price = None
                        if fallback_price is None:
                            # Telemetry only (execution/stale_quote_rejects.py):
                            # the reject below happens either way. A repeat for
                            # the same symbol/side this ET session logs at
                            # INFO with its running count.
                            from execution import stale_quote_rejects

                            n_rejects = stale_quote_rejects.record(
                                intent.symbol,
                                intent.side,
                                quote_age_seconds=quote_age,
                                reason=reason,
                                strategy_id=getattr(intent, "strategy_id", None),
                            )
                            if n_rejects > 1:
                                logger.info(
                                    f"FMPPaperBroker: rejecting {intent.symbol}: {reason} "
                                    f"(stale-quote reject #{n_rejects} for "
                                    f"{intent.side.value} {intent.symbol} this session)"
                                )
                            else:
                                logger.warning(f"FMPPaperBroker: rejecting {intent.symbol}: {reason}")
                            return self._error_result(
                                client_order_id, f"Stale quote: {reason}", OrderStatus.REJECTED
                            )
                        raw_price = fallback_price
                        quote_source = (
                            BID_ASK_FALLBACK_SOURCE if bid_ask is not None
                            else YFINANCE_STALE_FALLBACK_SOURCE
                        )

                # marketCap is genuinely unmeasured when FMP omits it, not zero --
                # a fabricated 0.0 previously routed straight into
                # TieredCostModel.get_liquidity_tier's smallest-market-cap bucket
                # ("illiquid", 20.0 bps) instead of its unknown-market-cap
                # fallback ("large_cap", 1.0 bps), a ~20x cost misclassification
                # (CONSTRAINT #4: missing data must surface as None, never a
                # fabricated default that looks like a real measurement).
                # A non-finite cap (NaN, +/-inf, the JSON string "NaN") is just
                # as unmeasured: NaN is truthy, so it used to pass straight
                # through to the cost model (execution sweep P2).
                raw_market_cap = quote_data.get("marketCap")
                market_cap = float(raw_market_cap) if raw_market_cap else None
                if market_cap is not None and not math.isfinite(market_cap):
                    logger.warning(
                        "FMPPaperBroker: non-finite marketCap %r for %s; treating it as unknown.",
                        raw_market_cap, intent.symbol,
                    )
                    market_cap = None

            except Exception as e:
                # FMP unavailable (an outage, never a setup problem, and only
                # when the /quote CALL itself failed): price a regular-hours
                # order at Yahoo's latest trade under the same freshness rule
                # (_yahoo_outage_quote). Anything else rejects as before.
                yahoo, why = (None, None)
                if not quote_fetched:
                    yahoo, why = await self._yahoo_outage_quote(
                        intent.symbol, e, intent_session=getattr(intent, "session", None),
                    )
                if yahoo is None:
                    logger.error(f"FMPPaperBroker: Failed to fetch quote for {intent.symbol}: {e}")
                    return self._error_result(
                        client_order_id,
                        f"FMP quote failed: {e}" + (f"; Yahoo fallback: {why}" if why else ""),
                    )
                raw_price, fallback_context = yahoo
                quote_source = YAHOO_FMP_UNAVAILABLE_SOURCE
                market_cap = None  # unknown: _volume_plan tries the profile, else the mid tier
                # Split guard: a held symbol whose split check has not run this
                # session must not book a split-distorted Yahoo price.
                guard = await asyncio.to_thread(self._yahoo_split_guard, intent.symbol, raw_price)
                if guard is not None:
                    _note_yahoo_reject("split_guard", intent.symbol, guard)
                    return self._error_result(
                        client_order_id,
                        f"FMP quote failed: {e}; Yahoo fallback: {guard}",
                        OrderStatus.REJECTED,
                    )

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

        # 4b. Volume awareness (paper only): ADV / volatility / profile market
        # cap, the participation cap (partial fill above it) and the inputs of
        # the square-root impact term. Never raises; unknowns are reasons.
        plan = await self._volume_plan(intent, ext_session, quote_context, market_cap)
        if isinstance(plan, OrderResult):
            return plan
        fill_qty, market_cap, cost_kwargs, fill_context = plan
        partial = fill_qty < float(intent.qty) - 1e-12
        yahoo_priced = quote_source == YAHOO_FMP_UNAVAILABLE_SOURCE
        if quote_source is not None and isinstance(fill_context, dict):
            # Which quote priced this regular-hours fill (stored in
            # paper_orders.fill_context_json), so reads can split by source.
            fill_context["quote_source"] = quote_source
            if yahoo_priced and isinstance(fallback_context, dict):
                fill_context["fmp_outage_fallback"] = {
                    k: fallback_context.get(k)
                    for k in ("fmp_error_kind", "yahoo_quote_ts", "quote_age_s")
                }

        # 5. Calculate execution costs (on the quantity that fills)
        costs = self.cost_model.calculate_cost(
            side=intent.side.value,
            shares=fill_qty,
            price=raw_price,
            order_type=intent.order_type.value,
            market_cap=market_cap,
            **({"spread_paid": True} if spread_paid else {}),
            **cost_kwargs,
        )
        if fill_context is not None and "impact_note" in costs:
            fill_context.update({
                "impact_dollars": costs.get("impact"),
                "impact_bps": costs.get("impact_bps"),
                "participation": costs.get("participation"),
                "impact_note": costs.get("impact_note"),
                "liquidity_tier": costs.get("liquidity_tier"),
            })
            if costs.get("impact_note"):
                logger.info(
                    "FMPPaperBroker: %s market impact not charged: %s",
                    intent.symbol, costs.get("impact_note"),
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
        # Extended-hours fills carry their session and the quote they used
        # into the entry snapshot (key_indicators_json["session"/"ext_quote"],
        # only when the intent has an entry context) and the closed trade
        # (exit_context_json["exit_session"/"ext_quote"]; the store reads it
        # only on a closing fill). A regular fill whose caller KNEW the session
        # (intent.session == "regular": main_pipeline and every paper sleeve)
        # gets session "regular" / exit_session "regular" the same way, so a
        # new regular-hours trade is told apart from a legacy untagged one;
        # an intent with session None (manual, MCP, older callers) is untouched.
        if quote_context is not None:
            context_kwargs = _with_ext_session(
                context_kwargs, quote_context, getattr(intent, "decision_context", None),
            )
        elif getattr(intent, "session", None) == "regular":
            context_kwargs = _with_ext_session(
                context_kwargs, {"session": "regular"}, getattr(intent, "decision_context", None),
            )
        if fallback_context is not None:
            try:
                context_kwargs = _with_fill_source(
                    context_kwargs, fallback_context, getattr(intent, "decision_context", None),
                    strict=yahoo_priced,
                )
            except Exception as tag_err:  # noqa: BLE001 - only a Yahoo-priced fill raises
                msg = f"Yahoo-priced fill not booked: its price source could not be recorded ({tag_err})"
                _note_yahoo_reject("tag_failed", intent.symbol, msg)
                return self._error_result(client_order_id, msg, OrderStatus.REJECTED)
        # A/B/C rule-testing arm tag: forwarded only when set, so an untagged
        # intent makes exactly the apply_fill call it always made.
        _arm = getattr(intent, "experiment_arm", None)
        arm_kwargs = {"experiment_arm": _arm} if _arm else {}
        # Extended-hours session tag (paper_orders.order_kind); absent on the
        # regular path so that call is unchanged.
        kind_kwargs = {"order_kind": order_kind} if order_kind else {}
        # The volume plan's fill context (cap, ADV, impact bps) on the order
        # row, so fill-realism readers can report impact afterwards. Forwarded
        # only when there is one; a failure to serialize is logged and the
        # fill goes ahead without it.
        _fc_json = _fill_context_json(fill_context)
        if yahoo_priced and (not _fc_json or YAHOO_FMP_UNAVAILABLE_SOURCE not in _fc_json):
            # Fail closed: a Yahoo-priced fill is only booked with its tag.
            msg = "Yahoo-priced fill not booked: its fill context (quote_source) could not be stored"
            _note_yahoo_reject("tag_failed", intent.symbol, msg)
            return self._error_result(client_order_id, msg, OrderStatus.REJECTED)
        fc_kwargs = {"fill_context_json": _fc_json} if _fc_json else {}
        success = await asyncio.to_thread(
            self.store.apply_fill,
            client_order_id=client_order_id,
            symbol=intent.symbol,
            side=intent.side.value,
            qty=fill_qty,
            fill_price=fill_price,
            commission_and_fees=commission_and_fees,
            target_qty=getattr(intent, "target_qty", None),
            status=(OrderStatus.PARTIALLY_FILLED if partial else OrderStatus.FILLED).value,
            strategy_id=getattr(intent, "strategy_id", "untagged"),
            **arm_kwargs,
            **kind_kwargs,
            **context_kwargs,
            **_short_kwargs(intent, fill_price, fill_qty),
            **({"ordered_qty": float(intent.qty)} if partial else {}),
            **fc_kwargs,
        )
        
        if not success:
            # A ledger refusal (wrong ledger, or a sleeve entry on main after
            # the sleeves switch) is reported with its real reason, not as a
            # funds/inventory shortfall.
            _ledger_reason = None
            _pop = getattr(self.store, "pop_refusal_reason", None)
            if callable(_pop):
                try:
                    _ledger_reason = _pop(client_order_id)
                except Exception:  # noqa: BLE001 -- fall back to the generic reason
                    _ledger_reason = None
            if isinstance(_ledger_reason, str) and _ledger_reason:
                return self._error_result(
                    client_order_id, _ledger_reason, OrderStatus.REJECTED,
                    quote_context=(
                        {**quote_context, "reject_reason": _ext_codes().EXT_LEDGER_REFUSED}
                        if quote_context is not None else None
                    ),
                )
            return self._error_result(
                client_order_id, "Insufficient funds or inventory", OrderStatus.REJECTED,
                quote_context=(
                    {**quote_context, "reject_reason": _ext_codes().EXT_INSUFFICIENT_FUNDS}
                    if quote_context is not None else None
                ),
            )
            
        # 7. Result and Stream Event
        broker_order_id = f"FMP-{client_order_id}"
        now = datetime.now(timezone.utc)
        
        result = OrderResult(
            client_order_id=client_order_id,
            broker_order_id=broker_order_id,
            status=OrderStatus.PARTIALLY_FILLED if partial else OrderStatus.FILLED,
            filled_qty=fill_qty,
            filled_avg_price=fill_price,
            submitted_at=now,
            filled_at=now,
            error_message=(
                f"partially filled {fill_qty:g} of {float(intent.qty):g}: "
                f"{fill_context.get('cap_basis')} cap; remainder cancelled"
                if partial and fill_context is not None else None
            ),
            quote_context=quote_context if quote_context is not None else fallback_context,
            fill_context=fill_context,
        )
        if fallback_context is not None or not partial:
            # #1430 telemetry: the stale (or participation-capped) exit is no
            # longer stuck, so drop this session's reject entry for (symbol,
            # side) and paper_stuck_exits stops listing it. Any full fill
            # clears it, not only one the exit cap budgeted: a capped exit
            # later filled with ADV unknown has cap_budget None and would
            # otherwise stay listed as stuck. Never raises.
            from execution import stale_quote_rejects

            stale_quote_rejects.clear(intent.symbol, intent.side)

        event = TradeUpdateEvent(
            event_type="partial_fill" if partial else "fill",
            broker_order_id=broker_order_id,
            client_order_id=client_order_id,
            symbol=intent.symbol,
            side=intent.side,
            filled_qty=fill_qty,
            filled_avg_price=fill_price,
            timestamp=now
        )
        
        # Push to stream
        try:
            self.stream_queue.put_nowait(event)
        except Exception as e:
            logger.error(f"FMPPaperBroker: Failed to enqueue stream event: {e}")
            
        return result

    async def _volume_plan(self, intent: OrderIntent, ext_session, quote_context, market_cap):
        """``(fill_qty, market_cap, cost_kwargs, fill_context)`` for one equity
        fill, or the REJECTED :class:`OrderResult` when the participation cap
        rounds to zero shares.

        * ADV and daily volatility come from ``execution/paper_liquidity.py``
          (daily bars, FMP profile); an unknown one is a reason in
          ``fill_context["notes"]``, never a number.
        * Cap: regular hours ``PAPER_FILL_MAX_ADV_PARTICIPATION`` x ADV;
          extended hours ``PAPER_EXT_MAX_ADV_PARTICIPATION`` x ADV; either
          minus the shares already filled in the symbol in the cap window
          (every strategy), so the cap is per window, not per order. The
          window is the ET day in regular hours and the session itself in
          extended hours. An ENTRY subtracts every fill; an order that REDUCES
          a held position has its own budget and subtracts only the window's
          reducing fills (``paper_closed_trades``), so entries never use up an
          exit's room. A capped or cap-rejected reducing order is recorded in
          ``execution/stale_quote_rejects.py`` (kind ``participation_cap``) and
          so shows in ``paper_stuck_exits``. The
          displayed touch size is reported, not enforced (its unit is
          undocumented). ADV unknown = no cap (logged). Above the cap the
          order fills up to it (partial; remainder cancelled).
        * Costs (regular hours, ``PAPER_FILL_MARKET_IMPACT_ENABLED``): the
          square-root impact inputs, and an unknown market cap is taken from
          the FMP profile, else priced at ``PAPER_UNKNOWN_CAP_TIER``.
        """
        ordered = float(intent.qty)
        notes: list = []
        impact_on = bool(getattr(settings, "PAPER_FILL_MARKET_IMPACT_ENABLED", True))
        need_cap = market_cap is None and not ext_session and impact_on
        try:
            from execution import paper_liquidity

            liq = await asyncio.to_thread(
                paper_liquidity.get_liquidity, intent.symbol, need_market_cap=need_cap,
            )
        except Exception as exc:  # noqa: BLE001 - unknown liquidity, never blocks the fill
            logger.warning(f"FMPPaperBroker: liquidity lookup for {intent.symbol} failed: {exc}")
            liq = None
            notes.append(f"liquidity lookup failed: {exc}")
        adv = getattr(liq, "adv_shares", None)
        notes.extend(getattr(liq, "notes", []) or [])

        mcap_source = "quote" if market_cap is not None else None
        if need_cap:
            if getattr(liq, "market_cap", None) is not None:
                market_cap, mcap_source = float(liq.market_cap), "fmp_profile"
            else:
                mcap_source = f"unknown: priced at the {PAPER_UNKNOWN_CAP_TIER} tier"
                logger.warning(
                    "FMPPaperBroker: %s market cap unknown (quote and FMP profile); "
                    "pricing at the %s tier", intent.symbol, PAPER_UNKNOWN_CAP_TIER,
                )

        limits: list = []
        touch = None
        if ext_session:
            # The displayed touch size is a DISCLOSURE, not a binding cap: FMP
            # does not document whether aftermarket bidSize/askSize are shares
            # or round lots (live AAPL rows seen 2026-11-25: 71/15 and 100/2),
            # and reading lots as shares would make the cap 100x too tight.
            # It is reported (fill_context["touch_size"], "qty_over_touch_size";
            # quote_context["qty_over_touch_size"] as before); the binding
            # extended-hours cap is ADV-only.
            qc = quote_context or {}
            touch = qc.get("ask_size") if intent.side == OrderSide.BUY else qc.get("bid_size")
            touch = _finite_or_none(touch)
            if touch is None or not touch > 0:
                touch = None
                notes.append("touch size unknown")
            elif ordered > touch:
                notes.append(
                    f"order {ordered:g} exceeds the displayed touch size {touch:g} "
                    "(unit undocumented by FMP; disclosed, not enforced)"
                )
            pct = float(getattr(settings, "PAPER_EXT_MAX_ADV_PARTICIPATION", 0.005) or 0.0)
            basis = "ext_adv_participation"
        else:
            pct = float(getattr(settings, "PAPER_FILL_MAX_ADV_PARTICIPATION", 0.05) or 0.0)
            basis = "adv_participation"
        used_today = None
        reduces = False
        window_label = None
        if pct > 0 and adv is not None:
            # The cap is a share of the window's volume across the paper
            # account (every strategy trades the same market), so a closer
            # re-sending a capped remainder every cycle cannot add up to many
            # times the cap. Two budgets (review of #1461):
            # * an ENTRY (or add) subtracts every fill in the symbol;
            # * an order that REDUCES a held position subtracts only the
            #   window's reducing fills, so the day's entries can never use up
            #   the room a stop-loss / exit needs.
            # Extended hours count only that session's fills (a regular-hours
            # entry must not zero the post-market exit budget); regular hours
            # count the ET day. An unreadable ledger fails closed to "nothing
            # left"; an unknown position fails closed to the entry budget.
            reduces = await asyncio.to_thread(self._reduces_existing_position, intent)
            used_today, window_label = await asyncio.to_thread(
                self._filled_in_window, intent.symbol, ext_session, reduces,
                *((intent.strategy_id,) if self.cap_per_strategy else ()),
            )
            if used_today is None:
                notes.append(
                    f"{window_label or 'window'} filled shares unreadable: treated as the whole cap used"
                )
                limits.append((0.0, basis))
            else:
                limits.append((max(0.0, pct * float(adv) - used_today), basis))
        cap_qty, cap_basis = (min(limits) if limits else (None, None))
        if cap_qty is None:
            notes.append("no participation cap applied (no known limit)")
            logger.info(
                "FMPPaperBroker: %s no participation cap (%s)", intent.symbol,
                "; ".join(notes) or "no known limit",
            )

        fill_qty = ordered
        if cap_qty is not None and ordered > cap_qty:
            fill_qty = _floor_qty(cap_qty, ordered)
        fill_context = {
            "ordered_qty": ordered,
            "filled_qty": fill_qty,
            "cap_qty": cap_qty,
            "cap_basis": cap_basis,
            "cap_fraction": pct if pct > 0 else None,
            "filled_today_before": used_today,
            "cap_window": window_label,
            "cap_budget": ("exit" if reduces else "entry") if limits else None,
            "adv_shares": adv,
            "adv_source": getattr(liq, "adv_source", None),
            "daily_vol": getattr(liq, "daily_vol", None),
            "market_cap_source": mcap_source,
            "touch_size": touch,
            "qty_over_touch_size": (ordered / touch) if touch else None,
            "notes": notes,
        }
        if not (fill_qty > 0):
            # Room below the 1e-6-share fill precision is float dust (the cap
            # minus a day's fills that used it up): shown as 0, which is what
            # _floor_qty already filled. Message text only.
            shown_cap = cap_qty if (cap_qty is None or cap_qty >= 1e-6) else 0.0
            if used_today is None and limits:
                # The cap came from an unreadable window (fail closed to "no
                # room"): say so, never "0 shares left today". The text does NOT
                # start with "participation cap (", so OrderManager keeps this
                # reject at ERROR; a real used-up cap (a designed limit) is the
                # WARNING one below.
                msg = (
                    f"participation cap unavailable ({cap_basis}: filled shares unreadable, "
                    f"no room assumed) leaves nothing of the {ordered:g}-share order"
                )
            else:
                msg = (
                    f"participation cap ({cap_basis}: {shown_cap:g} shares left today"
                    + (f", {used_today:g} already filled" if used_today else "")
                    + f") leaves nothing of the {ordered:g}-share order"
                )
            logger.warning(f"FMPPaperBroker: rejecting {intent.symbol}: {msg}")
            res = self._error_result(
                intent.client_order_id or "unknown", msg, OrderStatus.REJECTED,
                quote_context=(
                    {**quote_context, "reject_reason": "participation_cap"}
                    if quote_context is not None else None
                ),
            )
            res.fill_context = fill_context
            if reduces:
                self._record_capped_exit(intent, msg)
            return res
        if fill_qty < ordered:
            logger.info(
                "FMPPaperBroker: %s %s capped at %s of %s shares (%s)",
                intent.side.value, intent.symbol, fill_qty, ordered, cap_basis,
            )
            if reduces:
                self._record_capped_exit(
                    intent,
                    f"participation cap ({cap_basis}): filled {fill_qty:g} of {ordered:g}; "
                    f"{ordered - fill_qty:g} still held",
                )

        cost_kwargs: dict = {}
        if impact_on:
            cost_kwargs = {"market_impact": True}
            if not ext_session:
                cost_kwargs.update({
                    "adv_shares": adv,
                    "daily_vol": getattr(liq, "daily_vol", None),
                    "unknown_cap_tier": PAPER_UNKNOWN_CAP_TIER,
                })
        return fill_qty, market_cap, cost_kwargs, fill_context

    def _strategy_fills_between(self, symbol: str, strategy_id: str, start, end, reduces: bool) -> float:
        """One strategy's filled (``reduces``: closed) shares in ``symbol``, the
        ``cap_per_strategy`` twin of the store's ``filled_qty_between`` /
        ``reduced_qty_between``. Raises on a database error."""
        from sqlalchemy import func

        from data.paper_account_store import _TERMINAL_FILL_STATUSES, PaperClosedTrade, PaperOrder
        from db_config import session_scope

        sym = str(symbol).upper()
        with session_scope(self.store.Session) as session:
            if reduces:
                q = session.query(func.sum(PaperClosedTrade.qty)).filter(
                    PaperClosedTrade.symbol == sym, PaperClosedTrade.strategy_id == strategy_id,
                    PaperClosedTrade.exit_ts >= start, PaperClosedTrade.exit_ts < end)
            else:
                q = session.query(func.sum(PaperOrder.filled_qty)).filter(
                    PaperOrder.symbol == sym, PaperOrder.strategy_id == strategy_id,
                    func.lower(PaperOrder.status).in_(tuple(_TERMINAL_FILL_STATUSES)),
                    PaperOrder.timestamp >= start, PaperOrder.timestamp < end)
            return float(q.scalar() or 0.0)

    def _filled_in_window(self, symbol: str, ext_session, reduces: bool,
                          strategy_id: Optional[str] = None):
        """``(shares, window_label)`` the participation cap subtracts: fills in
        ``symbol`` (all strategies, or only ``strategy_id``'s when given) inside the cap window -- the ``ext_session``
        window in extended hours, else the ET day -- counting only
        position-reducing fills when ``reduces``. ``shares`` is None when the
        ledger can't be read (the caller fails closed). An unknown extended
        session window falls back to the ET day (more fills counted, never
        fewer). Blocking: call via asyncio.to_thread."""
        label = "today's"
        try:
            from execution.paper_entry_rules import et_day_bounds_utc

            now = _wall_clock_utc()
            start, end = et_day_bounds_utc(now)
            if ext_session:
                try:
                    from shared.market_hours import paper_session_window

                    win = paper_session_window(now, ext_session)
                except Exception:  # noqa: BLE001 - fall back to the ET day
                    win = None
                if win is not None:
                    start, end = (
                        (w.astimezone(timezone.utc).replace(tzinfo=None) if w.tzinfo else w)
                        for w in win
                    )
                    label = f"this {ext_session}-market session's"
            if strategy_id is not None:
                return (self._strategy_fills_between(symbol, strategy_id, start, end, reduces),
                        f"{label} own reducing" if reduces else f"{label} own")
            if reduces:
                return float(self.store.reduced_qty_between(symbol, start, end)), f"{label} reducing"
            return float(self.store.filled_qty_between(symbol, start, end)), label
        except Exception as exc:  # noqa: BLE001 - caller fails closed
            logger.warning(f"FMPPaperBroker: {label} filled shares for {symbol} unreadable: {exc}")
            return None, label

    @staticmethod
    def _record_capped_exit(intent: OrderIntent, reason: str) -> None:
        """A position-reducing order the participation cap rejected or cut
        short is a stuck (or still partly open) exit: record it in the
        per-session reject tally (execution/stale_quote_rejects.py, kind
        ``participation_cap``) so ``paper_stuck_exits`` lists it. Telemetry
        only; never raises."""
        try:
            from execution import stale_quote_rejects

            stale_quote_rejects.record(
                intent.symbol, intent.side, quote_age_seconds=None, reason=reason,
                strategy_id=getattr(intent, "strategy_id", None), kind="participation_cap",
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("capped exit for %s not recorded: %s", intent.symbol, exc)

    async def _extended_fill_price(self, intent: OrderIntent, session: str, client_order_id: str):
        """``(fill_price, quote_context)`` for a marketable extended-hours
        LIMIT intent, or the REJECTED :class:`OrderResult`. Fails closed on
        every unknown: feature off, wall clock not in ``session`` (before AND
        after the quote fetch), no shared quote book, no session window, no
        usable quote, unmarketable limit. Every rejection carries
        ``quote_context = {"session", "reject_reason", <known quote fields>}``
        with a machine-readable code from ``execution/extended_quotes.py``."""
        eq = _ext_codes()
        ctx: dict = {"session": session}

        def reject(message: str, code: str) -> OrderResult:
            logger.warning(f"FMPPaperBroker: rejecting extended-hours {intent.symbol}: {message}")
            return self._error_result(
                client_order_id, message, OrderStatus.REJECTED,
                quote_context={**ctx, "reject_reason": code},
            )

        try:
            limit = float(intent.limit_price) if intent.limit_price is not None else None
        except (TypeError, ValueError):
            limit = None
        if intent.order_type != OrderType.LIMIT or limit is None or not (math.isfinite(limit) and limit > 0):
            return reject("extended-hours orders must be LIMIT", eq.EXT_NOT_LIMIT)
        ctx["limit_price"] = limit
        if self._quote_book is None:
            return reject("extended-hours order without a shared quote book", eq.EXT_NO_BOOK)

        def _clock():
            from shared.market_hours import paper_session, paper_session_window

            now = _wall_clock_utc()
            return now, paper_session(now), paper_session_window(now, session)

        try:
            # paper_session may read FMP market hours (blocking I/O).
            _now_utc, actual, window = await asyncio.to_thread(_clock)
        except Exception as exc:  # noqa: BLE001 - fail closed
            return reject(f"extended-hours session clock unavailable: {exc}", eq.EXT_CLOCK_FAILED)
        if actual != session:
            return reject(
                f"extended-hours '{session}' order outside its session (session now: {actual or 'closed'})",
                eq.EXT_WRONG_SESSION,
            )
        if window is None:
            return reject(f"extended-hours '{session}' session window unknown", eq.EXT_WINDOW_UNKNOWN)
        def _quote():
            q, why = self._quote_book.get(
                intent.symbol, not_before=window[0],
                wait_seconds=eq.FILL_QUOTE_WAIT_SECONDS,
            )
            reduces: list = []  # one ledger read per order, only when needed

            def _reduces() -> bool:
                if not reduces:
                    reduces.append(self._reduces_existing_position(intent))
                return reduces[0]
            if q is None and why == eq.EXT_SPREAD_TOO_WIDE and _reduces():
                # An order that reduces a held position may cross a wider
                # spread (PAPER_EXT_EXIT_MAX_SPREAD_BPS): memo only, same
                # quote and age rules; the fill stays at the real bid/ask.
                q, why = eq.call_with_exit(self._quote_book.peek, intent.symbol, not_before=window[0])
                if q is not None:
                    ctx["exit_spread_cap"] = True
            if (q is None and getattr(intent, "ext_old_quote_exit", False)
                    and bool(getattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", False))
                    and hasattr(self._quote_book, "peek_stop_exit")
                    and _reduces()):
                # A triggered ATR stop (operator 2026-11-25, "Allow old-quote
                # exits"): the session's standing quote, older than the normal
                # fill age, exit spread cap; still at the bid, bounded by the
                # limit. Entries and other exits never reach here. Any get
                # failure (stale, too wide, a failed refetch) falls back to the
                # memo alone, as fresh_exit_limit does.
                q, why = self._quote_book.peek_stop_exit(intent.symbol, not_before=window[0])
                if q is not None:
                    ctx["old_quote_exit"] = True
            return q, why

        try:
            ext_quote, ext_reason = await asyncio.to_thread(_quote)
        except Exception as exc:  # noqa: BLE001 - fail closed
            return reject(f"Extended-hours quote unavailable: {exc}", eq.EXT_FETCH_FAILED)
        # The fetch can take seconds (FMP timeout + retries): age the quote and
        # re-check the session against a reading taken AFTER it returned.
        after_utc = _wall_clock_utc()

        if ext_quote is not None:
            bid = _finite_or_none(getattr(ext_quote, "bid", None))
            ask = _finite_or_none(getattr(ext_quote, "ask", None))
            ts = getattr(ext_quote, "ts", None)
            age = None
            quote_ts = None
            if isinstance(ts, datetime) and ts.tzinfo is not None:
                quote_ts = ts.astimezone(timezone.utc).isoformat()
                try:
                    age = (after_utc - ts).total_seconds()
                except Exception:  # noqa: BLE001 - age unknown
                    age = None
                if age is not None and not (math.isfinite(age) and age >= 0):
                    age = None
            spread_bps = None
            if bid is not None and ask is not None and bid > 0 and ask >= bid:
                spread = (ask - bid) / ((ask + bid) / 2.0) * 1e4
                spread_bps = spread if math.isfinite(spread) else None
            ctx.update({
                "bid": bid,
                "ask": ask,
                "bid_size": _finite_or_none(getattr(ext_quote, "bid_size", None)),
                "ask_size": _finite_or_none(getattr(ext_quote, "ask_size", None)),
                "quote_ts": quote_ts,
                "quote_age_s": age,
                "spread_bps": spread_bps,
            })

        try:
            still_in_session = after_utc < window[1]
        except Exception:  # noqa: BLE001 - unknown: fail closed
            still_in_session = False
        if not still_in_session:
            return reject(
                f"extended-hours '{session}' session ended while the quote was fetched",
                eq.EXT_WRONG_SESSION,
            )
        if ext_quote is None:
            return reject(
                f"Extended-hours quote unavailable: {ext_reason}", ext_reason or eq.EXT_NO_QUOTE
            )
        if ctx["bid"] is None or ctx["ask"] is None or ctx["bid"] <= 0 or ctx["ask"] <= 0 or ctx["bid"] > ctx["ask"]:
            return reject(
                f"Extended-hours quote has an invalid bid/ask ({ctx['bid']} / {ctx['ask']})",
                eq.EXT_BAD_QUOTE,
            )

        if intent.side == OrderSide.BUY:
            price, side_word, touch = ctx["ask"], "ask", ctx["ask_size"]
            marketable = price <= limit
        else:
            price, side_word, touch = ctx["bid"], "bid", ctx["bid_size"]
            marketable = price >= limit
        if not marketable:
            return reject(
                f"Limit price {intent.limit_price} not marketable at {side_word} {price} "
                "(extended-hours; FMPPaperBroker has no resting-order book)",
                eq.EXT_NOT_MARKETABLE,
            )
        quote_context = {
            **ctx,
            "fill_side": side_word,
            "qty_over_touch_size": (
                float(intent.qty) / touch if touch is not None and touch > 0 else None
            ),
        }
        return float(price), quote_context

    async def get_live_quote_price(self, symbol: str) -> Optional[float]:
        """The current FMP quote this broker would fill a ``symbol`` order at,
        or None when it cannot give one (empty/invalid quote, non-positive or
        non-finite price, or older than ``PAPER_FILL_MAX_QUOTE_AGE_SECONDS``).

        Same ``fmp_client.quote`` call and the same validity/freshness rules as
        ``submit_order``. A stale FMP quote gets no fallback here (None). When
        the FMP call itself FAILS with an outage, the same FMP-outage Yahoo
        fallback as ``submit_order`` applies (:meth:`_yahoo_outage_quote`,
        regular session only), and the quote is memoised for 60 s so the fill
        uses the same Yahoo trade the order was sized on. Never raises.
        """
        try:
            resp = await asyncio.to_thread(self.fill_quote_fn or _fetch_fill_quote, symbol)
        except Exception as exc:  # noqa: BLE001
            yahoo, why = await self._yahoo_outage_quote(symbol, exc)
            if yahoo is not None:
                return yahoo[0]
            logger.warning(
                f"FMPPaperBroker: live quote for {symbol} unavailable: {exc}"
                + (f"; Yahoo fallback: {why}" if why else "")
            )
            return None
        try:
            return _validated_quote_price(resp)
        except Exception as exc:  # noqa: BLE001 - fail closed: no quote, no sizing
            logger.warning(f"FMPPaperBroker: live quote for {symbol} unavailable: {exc}")
            return None

    async def get_planning_quote(self, symbol: str) -> Tuple[Optional[float], bool]:
        """``(price, reused)`` for sizing a plan (never for a fill).

        Inside a pipeline cycle, first the cycle's own recent FMP ``/quote``
        answer for ``symbol`` (``CompositeProvider.peek_recent_fmp_quote``: at
        most ``CYCLE_QUOTE_REUSE_SECONDS`` old, no request made), passed
        through the same validity and freshness rules as
        :meth:`get_live_quote_price` -> ``(price, True)``. Otherwise, or when
        that answer fails the rules, :meth:`get_live_quote_price` ->
        ``(price or None, False)``. Fills (``submit_order``) never read it:
        every order still fetches its own quote. Never raises."""
        try:
            from data.market_data import get_provider

            hit = await asyncio.to_thread(get_provider().peek_recent_fmp_quote, symbol)
        except Exception as exc:  # noqa: BLE001 -- no reuse, fetch as before
            logger.debug("FMPPaperBroker: quote reuse peek for %s failed: %s", symbol, exc)
            hit = None
        if hit is not None:
            try:
                price = _validated_quote_price(hit[0])
            except Exception:  # noqa: BLE001 -- an unusable reused answer is just not reused
                price = None
            if price is not None:
                return price, True
        return await self.get_live_quote_price(symbol), False

    async def _yahoo_outage_quote(self, symbol: str, fmp_exc: BaseException, *,
                                  intent_session: Optional[str] = None):
        """``((price, fallback_context), None)`` from Yahoo's latest 1-minute
        trade when FMP's ``/quote`` call failed with an OUTAGE, else
        ``(None, why)`` (``why`` None = not attempted: not an outage, so the
        caller's FMP error stands alone).

        All of these must hold (fail closed on every unknown):

        * ``fmp_client.is_outage(fmp_exc)``: 429, a usage-limit body, 5xx,
          transport error, retries exhausted, an open cooldown (or a future
          byte-budget skip). A bad key, an out-of-plan endpoint or value, a
          404, an unparseable body or a missing key never qualify.
        * ``PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED`` and
          ``FMP_FALLBACK_ENABLED``.
        * The intent's session is None / ``"regular"`` AND the wall clock's
          paper session is ``"regular"`` (pre/post and closed: never).
        * Yahoo's newest 1-minute bar (``YFinanceProvider.get_latest_trade``:
          its close and its own start time) is from today, at or after
          today's 09:30 ET open, at most ``PAPER_FILL_MAX_QUOTE_AGE_SECONDS``
          old (the rule an FMP quote is held to), with a finite price > 0.
        * Within the per-cycle fetch cap
          (``PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE``); a quote
          memoised in the last 60 s is reused without a fetch, its age
          re-checked now.

        Never raises."""
        try:
            if not fmp_client.is_outage(fmp_exc):
                return None, None
            kind = fmp_client.outage_kind(fmp_exc)

            def refuse(code: str, detail: str):
                _note_yahoo_reject(code, symbol, f"{detail} (FMP: {kind})")
                return None, detail

            if not bool(getattr(settings, "PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED", True)):
                return None, "PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED is off"
            if not bool(getattr(settings, "FMP_FALLBACK_ENABLED", True)):
                return None, "FMP_FALLBACK_ENABLED is off"
            if intent_session not in (None, "regular"):
                return refuse("not_regular_session", f"order session is '{intent_session}' (FMP-only)")

            def _clock():
                from shared.market_hours import paper_session, paper_session_window

                now = _wall_clock_utc()
                return now, paper_session(now), paper_session_window(now, "pre")

            try:
                now, session, pre = await asyncio.to_thread(_clock)
            except Exception as exc:  # noqa: BLE001
                return refuse("clock_failed", f"session clock unavailable: {exc}")
            if session != "regular":
                return refuse("not_regular_session", f"wall clock session is {session or 'closed'}")
            if pre is None:
                return refuse("open_unknown", "today's 09:30 ET open is unknown")
            regular_open = pre[1]  # the pre-market window ends at the 09:30 ET open

            sym = str(symbol).upper().strip()
            memo_hit = False
            trade = None
            memoised_miss = None
            with _YAHOO_OUTAGE_LOCK:
                cached = _YAHOO_OUTAGE_MEMO.get(sym)
                if cached is not None:
                    if time.monotonic() - cached[2] <= _YAHOO_OUTAGE_MEMO_TTL_SECONDS:
                        if cached[0] is None:
                            # A memoised miss: (None, None, stored, code, detail).
                            memoised_miss = (cached[3], cached[4])
                        else:
                            trade, memo_hit = (cached[0], cached[1]), True
                    else:
                        _YAHOO_OUTAGE_MEMO.pop(sym, None)
            if memoised_miss is not None:
                return refuse(memoised_miss[0], f"{memoised_miss[1]} (memoised)")

            def _memo_miss(code: str, detail: str) -> None:
                # Same TTL as a hit (batch review 14, br006): a dead name must
                # not spend the cycle's Yahoo fetch cap on every lookup. A miss
                # is a refusal, never a price.
                with _YAHOO_OUTAGE_LOCK:
                    _YAHOO_OUTAGE_MEMO[sym] = (None, None, time.monotonic(), code, detail)

            if trade is None:
                owner = self._quote_book if self._quote_book is not None else self
                if not _yahoo_fetch_allowed(owner):
                    return refuse("cycle_cap", "per-cycle Yahoo fetch cap reached")
                try:
                    from data.market_data import YFinanceProvider

                    trade = await asyncio.to_thread(YFinanceProvider().get_latest_trade, sym, now=now)
                except Exception as exc:  # noqa: BLE001
                    detail = f"Yahoo quote failed: {exc}"
                    _memo_miss("yahoo_failed", detail)
                    return refuse("yahoo_failed", detail)
                if trade is None:
                    detail = "Yahoo has no 1-minute trade today"
                    _memo_miss("no_trade_today", detail)
                    return refuse("no_trade_today", detail)
                with _YAHOO_OUTAGE_LOCK:
                    _YAHOO_OUTAGE_MEMO[sym] = (trade[0], trade[1], time.monotonic())

            price = _finite_or_none(trade[0])
            traded_at = trade[1]
            if price is None or not price > 0:
                return refuse("bad_price", f"Yahoo price {trade[0]!r} is not a positive number")
            if not isinstance(traded_at, datetime) or traded_at.tzinfo is None:
                return refuse("no_timestamp", "Yahoo trade has no usable timestamp")
            if traded_at < regular_open:
                return refuse("before_open", f"Yahoo trade at {traded_at.isoformat()} is before today's open")
            age = (_wall_clock_utc() - traded_at).total_seconds()
            if not math.isfinite(age) or age < -_YAHOO_MAX_FUTURE_SKEW_SECONDS:
                return refuse("no_timestamp", f"Yahoo trade time {traded_at.isoformat()} is in the future")
            age = max(0.0, age)
            max_age = float(getattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900) or 0)
            if max_age > 0 and age > max_age:
                return refuse("stale", f"Yahoo trade is {age:.0f}s old (max {max_age:.0f}s)")
            context = {
                "price_source": YAHOO_FMP_UNAVAILABLE_SOURCE,
                "fmp_error_kind": kind,
                "fmp_error": str(fmp_exc)[:200],
                "yahoo_quote_ts": traded_at.astimezone(timezone.utc).isoformat(),
                "quote_age_s": age,
                "memo_hit": memo_hit,
            }
            logger.warning(
                f"FMPPaperBroker: FMP unavailable ({kind}) for {sym}; pricing at Yahoo's last "
                f"1-minute trade {price} ({age:.0f}s old) [{YAHOO_FMP_UNAVAILABLE_SOURCE}]"
            )
            return (float(price), context), None
        except Exception as exc:  # noqa: BLE001 - fail closed, never crash the order path
            logger.warning(f"FMPPaperBroker: Yahoo outage fallback for {symbol} failed: {exc}")
            return None, f"Yahoo fallback failed: {exc}"

    def _yahoo_split_guard(self, symbol: str, price: float) -> Optional[str]:
        """Why a Yahoo-priced (FMP outage) fill in ``symbol`` must be refused
        as a possible unapplied split, or None to go ahead.

        Only a symbol with an OPEN paper position (any strategy) is checked.
        If its split check has not succeeded this ET session (the
        ``paper_corporate_action_checks`` marker
        ``execution/paper_corporate_actions.py`` writes only after a
        successful FMP fetch: an outage leaves it unwritten) and the price is
        more than ``_YAHOO_SPLIT_GUARD_MAX_DEVIATION`` away from EVERY open
        position's average entry, the fill is refused for operator review. A
        ledger that cannot be read refuses too (fail closed). Blocking: call
        via asyncio.to_thread."""
        try:
            from data.paper_account_store import PaperPosition, _QTY_EPSILON
            from db_config import session_scope
            from execution.paper_corporate_actions import et_session_date

            sym = str(symbol).upper().strip()
            with session_scope(self.store.Session) as session:
                rows = (
                    session.query(PaperPosition.qty, PaperPosition.avg_entry_price)
                    .filter_by(symbol=sym)
                    .all()
                )
            refs = [
                float(avg) for qty, avg in rows
                if qty is not None and abs(float(qty)) > _QTY_EPSILON
                and _finite_or_none(avg) is not None and float(avg) > 0
            ]
            if not rows or not any(
                qty is not None and abs(float(qty)) > _QTY_EPSILON for qty, _ in rows
            ):
                return None  # nothing held: no split can distort a held position
            today = et_session_date(_wall_clock_utc())
            if sym in self.store.corporate_action_checked_symbols(today, "split"):
                return None
            if not refs:
                return f"held {sym} has no usable entry price and its split check has not run today"
            deviation = min(abs(price / ref - 1.0) for ref in refs)
        except Exception as exc:  # noqa: BLE001 - fail closed
            return f"split guard could not read the paper ledger: {exc}"
        if deviation > _YAHOO_SPLIT_GUARD_MAX_DEVIATION:
            return (
                f"Yahoo price {price} is {deviation:.0%} from every open {sym} position's entry "
                f"and its split check has not succeeded today (possible unapplied split; "
                "operator review)"
            )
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

    async def _bid_ask_fallback(
        self,
        intent: OrderIntent,
        *,
        max_age: float,
        fmp_price: float,
        fmp_age: Optional[float],
        fmp_reason: str,
        reduces: bool,
    ):
        """``((fill_price, fallback_context), None)`` from a FRESH bid/ask in
        the broker's injected quote book (the cycle's shared
        ``ExtendedQuoteBook``) when the FMP ``/quote`` is stale, else
        ``(None, why)`` (the caller then tries the yfinance fallback and
        rejects exactly as before, with ``"; quote book: <why>"`` appended to
        the reason). ``why`` is None when no rescue was attempted (no book, or
        ``PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED`` off), else a reason
        code (``execution/extended_quotes.py`` vocabulary, or
        ``entry_drift`` for the entry bound).

        * No book injected, or the setting off -> no attempt (no private book,
          no new vendor path).
        * Session floor: only a quote printed at or after today's 09:30 ET
          regular open counts (``not_before``); a holiday or an unknown
          calendar has no floor, so no fill (fail closed).
        * The book's own verdict must be usable (its age limit, spread cap,
          crossed / non-finite / zero-size rules; an order that REDUCES a
          held position is re-judged against the wider exit spread cap
          ``PAPER_EXT_EXIT_MAX_SPREAD_BPS`` when only the spread failed, and
          its context records ``exit_spread_cap``), AND the quote's own
          timestamp must be within ``max_age`` (``PAPER_FILL_MAX_QUOTE_AGE_SECONDS``,
          the rule the FMP quote failed). Unknown age -> None.
        * SELL at the bid, BUY at the ask. A LIMIT is checked against this
          price by the caller (the limit bounds the fill, never sets it).
        * An entry (``reduces`` False) is also rejected when the book price is
          more than ``_BID_ASK_FALLBACK_MAX_ENTRY_DRIFT_BPS`` from the stale
          FMP price it was sized on.

        Never raises; never returns a stale or invented price."""
        book = self._quote_book
        if book is None or not bool(getattr(settings, "PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED", True)):
            return None, None
        eq = _ext_codes()
        symbol = intent.symbol

        def _floor_and_get():
            from shared.market_hours import paper_session_window

            pre = paper_session_window(_wall_clock_utc(), "pre")
            if pre is None:
                # Not a trading day, or the calendar is unknown: no session
                # floor, so no fill (fail closed).
                return None, eq.EXT_WINDOW_UNKNOWN
            regular_open = pre[1]  # the pre-market window ends at the 09:30 ET open
            q, w = book.get(symbol, not_before=regular_open, wait_seconds=eq.FILL_QUOTE_WAIT_SECONDS)
            if q is None and w == eq.EXT_SPREAD_TOO_WIDE and reduces:
                # An order that reduces a held position may cross the wider
                # exit spread (PAPER_EXT_EXIT_MAX_SPREAD_BPS), exactly as in
                # _extended_fill_price: memo only, same quote, age and session
                # floor; the fill stays at the real bid/ask. Entries keep the
                # strict cap.
                q, w = eq.call_with_exit(book.peek, symbol, not_before=regular_open)
                if q is not None:
                    exit_cap["used"] = True
            return q, w

        exit_cap: Dict[str, bool] = {}
        try:
            quote, why = await asyncio.to_thread(_floor_and_get)
        except Exception as exc:  # noqa: BLE001 - fail closed
            logger.warning(f"FMPPaperBroker: FMP {fmp_reason} for {symbol}; quote book failed: {exc}")
            return None, eq.EXT_FETCH_FAILED
        if quote is None:
            logger.info(
                f"FMPPaperBroker: FMP {fmp_reason} for {symbol}; no fresh bid/ask in the "
                f"quote book either ({why})"
            )
            return None, why or eq.EXT_NO_QUOTE
        bid = _finite_or_none(getattr(quote, "bid", None))
        ask = _finite_or_none(getattr(quote, "ask", None))
        if bid is None or ask is None or bid <= 0 or ask <= 0 or bid > ask:
            logger.warning(f"FMPPaperBroker: quote book bid/ask for {symbol} invalid ({bid} / {ask})")
            return None, eq.EXT_BAD_QUOTE
        ts = getattr(quote, "ts", None)
        age = None
        if isinstance(ts, datetime) and ts.tzinfo is not None:
            try:
                age = (_wall_clock_utc() - ts).total_seconds()
            except Exception:  # noqa: BLE001 - age unknown
                age = None
        if age is None or not math.isfinite(age):
            logger.warning(f"FMPPaperBroker: quote book bid/ask for {symbol} has no usable timestamp")
            return None, eq.EXT_STALE_QUOTE
        if age > max_age:
            logger.info(
                f"FMPPaperBroker: FMP {fmp_reason} for {symbol}; quote book bid/ask is "
                f"{age:.0f}s old too (max {max_age:.0f}s)"
            )
            return None, eq.EXT_STALE_QUOTE
        # The book tolerates a few seconds of clock skew into the future;
        # record such an age as 0, never as a negative age.
        age = max(0.0, age)
        if intent.side == OrderSide.BUY:
            price, side_word, touch = ask, "ask", _finite_or_none(getattr(quote, "ask_size", None))
        else:
            price, side_word, touch = bid, "bid", _finite_or_none(getattr(quote, "bid_size", None))
        drift_bps = None
        fmp_ok = fmp_price is not None and math.isfinite(fmp_price) and fmp_price > 0
        if fmp_ok:
            drift_bps = abs(price / fmp_price - 1.0) * 1e4
        if not reduces and (drift_bps is None or drift_bps > _BID_ASK_FALLBACK_MAX_ENTRY_DRIFT_BPS):
            logger.warning(
                f"FMPPaperBroker: FMP {fmp_reason} for {symbol}; the {side_word} {price} is "
                f"{'an unknown distance' if drift_bps is None else f'{drift_bps:.0f} bps'} from the "
                f"price this entry was sized on (max {_BID_ASK_FALLBACK_MAX_ENTRY_DRIFT_BPS:.0f} bps); "
                "not filling it off the quote book"
            )
            return None, BID_ASK_FALLBACK_ENTRY_DRIFT
        spread_bps = (ask - bid) / ((ask + bid) / 2.0) * 1e4
        context = {
            "price_source": BID_ASK_FALLBACK_SOURCE,
            "bid": bid,
            "ask": ask,
            "bid_size": _finite_or_none(getattr(quote, "bid_size", None)),
            "ask_size": _finite_or_none(getattr(quote, "ask_size", None)),
            "quote_ts": ts.astimezone(timezone.utc).isoformat(),
            "quote_age_s": age,
            "spread_bps": spread_bps if math.isfinite(spread_bps) else None,
            "fill_side": side_word,
            "qty_over_touch_size": (
                float(intent.qty) / touch if touch is not None and touch > 0 else None
            ),
            "fmp_price": fmp_price if fmp_ok else None,
            "fmp_quote_age_s": _finite_or_none(fmp_age),
            "fmp_stale_reason": fmp_reason,
            "drift_bps": drift_bps,
        }
        if exit_cap.get("used"):
            # Priced under the exit spread cap, not the entry one.
            context["exit_spread_cap"] = True
        logger.warning(
            f"FMPPaperBroker: FMP {fmp_reason} for {symbol}; pricing the "
            f"{intent.side.value} at the quote book's {side_word} {price} ({age:.0f}s old) "
            f"[{BID_ASK_FALLBACK_SOURCE}]"
        )
        return (float(price), context), None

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

    def _error_result(
        self,
        client_order_id: str,
        message: str,
        status: OrderStatus = OrderStatus.ERROR,
        *,
        quote_context: Optional[dict] = None,
    ) -> OrderResult:
        now = datetime.now(timezone.utc)
        return OrderResult(
            client_order_id=client_order_id,
            broker_order_id=None,
            status=status,
            error_message=message,
            submitted_at=now,
            quote_context=quote_context,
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

    async def get_account_and_positions(self) -> Tuple[AccountSnapshot, List[PositionSnapshot]]:
        """``(account, positions)`` from ONE database read and ONE live mark
        (``store.get_account_and_positions``), instead of two separate marks."""
        return await asyncio.to_thread(self.store.get_account_and_positions)

    async def get_orders(self, status: Optional[str] = None, limit: int = 100) -> List[OrderResult]:
        """Get order history."""
        return await asyncio.to_thread(self.store.get_orders, status, limit)

    async def stream_trade_updates(self) -> AsyncIterator[TradeUpdateEvent]:
        """Stream real-time trade updates."""
        while True:
            event = await self.stream_queue.get()
            yield event
            self.stream_queue.task_done()
