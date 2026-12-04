"""
pilots/price_provider.py
========================
Pricing provider for stock and options paper trading.
Routes through `data.market_data.get_provider()` (the `CompositeProvider`
`MarketDataProvider` ABC), per CLAUDE.md's data-layer convention that all
quote fetches outside `DataEngine.fetch_technical_raw()` MUST go through it
-- this gets the FMP/yfinance fallback chain, the in-process TTL
quote cache, and `is_stale` staleness flagging for free, rather than a
second, uncached, ungated direct FMP client.

Quote structure returned by `get_stock_quote`:
  - Real fields: ``price``, ``previousClose`` (mirrors ``price`` -- the
    underlying ``Quote`` dataclass has no separate previous-close field),
    ``dayLow``, ``dayHigh``, ``volume``.
  - Does NOT provide real-time bid/ask on the default configuration;
    execution models must use ``price`` as the reference fill price.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


def get_stock_quote(symbol: str) -> Dict[str, Any]:
    """
    Fetches a quote for a symbol via `data.market_data.get_provider()`.
    Returns dict with price, previousClose, dayLow, dayHigh, volume --
    all 0.0 (never fabricated) when no live quote is available.
    """
    from data.market_data import MarketDataError, get_provider

    symbol = symbol.strip().upper()
    try:
        quote = get_provider().get_latest_quote(symbol)
        price = float(quote.price or 0.0)
        return {
            "symbol": symbol,
            "price": price,
            "previousClose": price,
            "dayLow": 0.0,
            "dayHigh": 0.0,
            "volume": 0.0,
        }
    except MarketDataError as e:
        logger.warning(f"Failed to fetch quote for {symbol}: {e}")
    except Exception as e:
        logger.warning(f"Unexpected error fetching quote for {symbol}: {e}")

    return {
        "symbol": symbol,
        "price": 0.0,
        "previousClose": 0.0,
        "dayLow": 0.0,
        "dayHigh": 0.0,
        "volume": 0.0,
    }


def get_latest_price(symbol: str) -> float:
    """Returns the latest spot price for symbol, or 0.0 if unavailable."""
    quote = get_stock_quote(symbol)
    return float(quote.get("price") or 0.0)


def get_latest_prices(symbols: List[str]) -> Dict[str, float]:
    """Fetch latest spot prices for MANY symbols in as few requests as possible.

    Routes through ``data.market_data.get_provider().get_quotes_batch`` --
    the same ``CompositeProvider`` every other quote in this module uses --
    so callers get (a) one ``/batch-quote`` request for every cache miss,
    (b) the in-process quote TTL cache (``MARKET_DATA_QUOTE_TTL_SECONDS``),
    and (c) the FMP -> yfinance fallback chain for symbols FMP
    can't resolve. The cache matters for high-frequency callers such as the
    1 Hz ``/ws/risk/portfolio`` stream: previously this called
    ``data.fmp_client.batch_quote`` directly, uncached, costing one live FMP
    request per tick per connected client.

    Never raises: any symbol whose quote is missing, non-finite, zero, or
    negative is SKIPPED from the returned dict rather than included as a
    fabricated 0.0, so a caller can distinguish "no price available" (key
    absent) from a real price. A failure of the batch call itself degrades
    to an empty dict with a WARNING logged.

    Frozen quotes are dropped too (fixed 2026-11-20): FMP can stop updating
    one symbol's quote and keep serving the old price (ET, frozen from
    2026-10-16). A quote stamped before :func:`_stale_quote_cutoff` is not
    current. When ``settings.PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED`` is on
    it is replaced by yfinance's latest 1-minute trade under the same rule
    ``FMPPaperBroker`` fills with (that bar's own time within
    ``PAPER_FILL_MAX_QUOTE_AGE_SECONDS``); otherwise, or when that trade is
    not fresh, the symbol is left out (price unknown) and logged.

    Concurrent calls for the same symbol set share one fetch
    (:class:`_InFlightPrices`); nothing is kept once it finishes.
    """
    clean_symbols = [str(s).strip().upper() for s in symbols if str(s).strip()]
    if not clean_symbols:
        return {}
    key = tuple(sorted(set(clean_symbols)))
    return _IN_FLIGHT.run(key, lambda: _fetch_latest_prices(clean_symbols))


class _InFlightCall:
    __slots__ = ("done", "result")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Optional[Dict[str, float]] = None


class _InFlightPrices:
    """Concurrent ``get_latest_prices`` calls for the same symbol set share one
    fetch (the Paper Broker screen asks ``/account`` and ``/portfolio`` at
    once, and both mark the same positions; each would miss the quote cache
    and send its own ``/batch-quote``).

    An entry lives only while its fetch runs and no result is kept after it,
    so freshness is exactly the quote cache's. A caller that joins waits at
    most :func:`_in_flight_wait_seconds` (30 s plus 0.5 s per symbol, capped at
    180 s, since a batch is one serial /quote per symbol on this plan); if the
    first fetch is slower than that,
    raised, or priced nothing (``_fetch_latest_prices`` turns a provider
    failure into ``{}``), the caller fetches on its own, as it did before
    calls were shared.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: Dict[Tuple[str, ...], _InFlightCall] = {}

    def run(self, key: Tuple[str, ...], fetch: Any) -> Dict[str, float]:
        with self._lock:
            call = self._calls.get(key)
            leader = call is None
            if leader:
                call = _InFlightCall()
                self._calls[key] = call
        if not leader:
            if call.done.wait(_in_flight_wait_seconds(len(key))) and call.result:
                return dict(call.result)
            return fetch()
        try:
            call.result = fetch()
            return dict(call.result)
        finally:
            with self._lock:
                self._calls.pop(key, None)
            call.done.set()


# The wait is a bound, not a guess at fetch time: past it the joiner just pays
# for its own fetch, as it did before calls were shared. It scales with the
# symbol count because this FMP plan has no /batch-quote: a batch is one serial
# /quote per symbol through the shared throttle (FMPProvider._quotes_one_by_one),
# measured at ~0.42 s each on 2026-12-04 (92 positions took ~39 s). With a flat
# 30 s wait the joiner gave up mid-fetch, before the quote cache was filled, and
# re-quoted every symbol: the Pilots API priced 92 positions twice at 11:03 ET.
_IN_FLIGHT_WAIT_SECONDS = 30.0
_IN_FLIGHT_WAIT_PER_SYMBOL_SECONDS = 0.5
_IN_FLIGHT_WAIT_CAP_SECONDS = 180.0
_IN_FLIGHT = _InFlightPrices()


def _in_flight_wait_seconds(n_symbols: int) -> float:
    """How long a joiner waits for the leader's fetch of ``n_symbols``: the
    base wait plus a per-symbol allowance for serial /quote issuance, capped so
    a stuck leader never holds a caller for more than three minutes."""
    return min(
        _IN_FLIGHT_WAIT_CAP_SECONDS,
        _IN_FLIGHT_WAIT_SECONDS + _IN_FLIGHT_WAIT_PER_SYMBOL_SECONDS * max(0, int(n_symbols)),
    )


def _fetch_latest_prices(clean_symbols: List[str]) -> Dict[str, float]:
    """``get_latest_prices`` without the call sharing."""
    import math

    from data.market_data import get_provider

    try:
        quotes = get_provider().get_quotes_batch(clean_symbols)
    except Exception as e:
        logger.warning(f"Failed to fetch batch quotes for {clean_symbols}: {e}")
        return {}

    cutoff = _stale_quote_cutoff()
    try:  # measurement only: record which FMP quotes are frozen (never raises)
        from data.frozen_quote_detector import observe_quotes

        observe_quotes(quotes, cutoff)
    except Exception as exc:  # noqa: BLE001
        logger.debug("frozen-quote detector unavailable: %s", exc)
    prices: Dict[str, float] = {}
    stale: Dict[str, str] = {}
    for sym, quote in (quotes or {}).items():
        try:
            price = float(getattr(quote, "price", None))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(price) and price > 0.0):
            continue
        key = str(sym).strip().upper()
        reason = _quote_staleness(quote, cutoff)
        if reason is not None:
            stale[key] = reason
            continue
        prices[key] = price

    for sym, reason in stale.items():
        fallback = _fresh_fallback_mark(sym, reason)
        if fallback is not None:
            prices[sym] = fallback

    return prices


def _now_utc() -> datetime:
    """The current time (a seam for tests)."""
    return datetime.now(timezone.utc)


def _stale_quote_cutoff() -> Optional[datetime]:
    """The oldest quote time still accepted as a current mark, or ``None``
    when the check is off (``PAPER_FILL_MAX_QUOTE_AGE_SECONDS <= 0``, the same
    switch that turns off ``FMPPaperBroker``'s fill check).

    The cutoff is the open of the most recent COMPLETED regular session
    (``shared.market_hours.last_completed_session_open``) less
    ``PAPER_FILL_MAX_QUOTE_AGE_SECONDS``. It is looser than the broker's fill
    rule (quote within that many seconds of now) on purpose: a mark is still
    needed overnight, on weekends and holidays, and between the open and a
    thin name's first trade, when the last trade of the latest session is the
    honest price. A quote from before that session is a frozen feed, not a
    quiet market. Worst case a mark is about one and a half sessions old.
    """
    from datetime import timedelta

    from settings import settings
    from shared.market_hours import last_completed_session_open

    try:
        max_age = float(getattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900) or 0)
    except (TypeError, ValueError):
        max_age = 900.0
    if max_age <= 0:
        return None
    session_open = last_completed_session_open(_now_utc())
    if session_open is None:
        return None
    return session_open - timedelta(seconds=max_age)


def _quote_staleness(quote: Any, cutoff: Optional[datetime]) -> Optional[str]:
    """``None`` when ``quote`` is current, else why it is not. A quote with
    no usable timestamp (``Quote.timestamp is None``: age unknown, e.g. an FMP
    row with no ``timestamp`` field) is not current (fail closed, as in the
    broker), so it takes the same yfinance-fallback-or-unknown path as a
    frozen one."""
    if cutoff is None:
        return None
    ts = getattr(quote, "timestamp", None)
    if not isinstance(ts, datetime):
        detail = getattr(quote, "timestamp_unavailable_reason", None)
        return f"quote age unknown ({detail})" if detail else "quote has no timestamp"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    if ts < cutoff:
        return f"quote is from {ts.isoformat(timespec='minutes')}, before {cutoff.isoformat(timespec='minutes')}"
    return None


# symbol -> (monotonic time, fallback price or None). Paper marking runs on a
# 1 Hz risk stream, so a stale symbol's yfinance lookup (and its WARNING) is
# repeated at most once per MARKET_DATA_QUOTE_TTL_SECONDS, not every tick.
_STALE_FALLBACK_CACHE: Dict[str, Tuple[float, Optional[float]]] = {}
_STALE_FALLBACK_LOCK = threading.Lock()


def _reset_stale_quote_fallback_cache() -> None:
    """Clear the stale-quote fallback cache (tests)."""
    with _STALE_FALLBACK_LOCK:
        _STALE_FALLBACK_CACHE.clear()


def _fresh_fallback_mark(symbol: str, reason: str) -> Optional[float]:
    """yfinance's latest trade for a symbol whose quote is stale, or ``None``.

    Same rule as ``FMPPaperBroker._fresh_fallback_price``: only when
    ``PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED``, and only when the latest
    1-minute bar's OWN time is within ``PAPER_FILL_MAX_QUOTE_AGE_SECONDS``.
    Never raises.
    """
    import time

    from settings import settings

    try:
        ttl = float(getattr(settings, "MARKET_DATA_QUOTE_TTL_SECONDS", 60) or 0)
    except (TypeError, ValueError):
        ttl = 60.0
    now_mono = time.monotonic()
    with _STALE_FALLBACK_LOCK:
        hit = _STALE_FALLBACK_CACHE.get(symbol)
        if hit is not None and (now_mono - hit[0]) < ttl:
            return hit[1]

    price: Optional[float] = None
    if not bool(getattr(settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", False)):
        logger.warning(
            "price_provider: dropping %s: %s; price unknown "
            "(PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED is off)", symbol, reason,
        )
    else:
        try:
            max_age = float(getattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900) or 0)
            from data.market_data import YFinanceProvider

            trade = YFinanceProvider().get_latest_trade(symbol)
        except Exception as exc:  # noqa: BLE001 -- fail closed: price unknown
            logger.warning("price_provider: yfinance fallback for %s failed: %s", symbol, exc)
            trade = None
        if trade is None:
            logger.warning(
                "price_provider: dropping %s: %s; yfinance has no trade today either; price unknown",
                symbol, reason,
            )
        else:
            fb_price, traded_at = trade
            age = (_now_utc() - traded_at).total_seconds()
            if max_age > 0 and age > max_age:
                logger.warning(
                    "price_provider: dropping %s: %s; yfinance's last trade is %.0fs old too "
                    "(max %.0fs); price unknown", symbol, reason, age, max_age,
                )
            else:
                price = float(fb_price)
                logger.warning(
                    "price_provider: %s: %s; marking at yfinance's last 1-minute trade %s "
                    "(%.0fs old, PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED)",
                    symbol, reason, price, age,
                )
    with _STALE_FALLBACK_LOCK:
        _STALE_FALLBACK_CACHE[symbol] = (now_mono, price)
    return price


def get_checked_quote(symbol: str) -> Tuple[Optional[float], Optional[str]]:
    """``(price, None)`` for a CURRENT quote, else ``(None, reason)``.

    The fill price for a manual Quick Trade (``pilots/paper_equity_order.py``).
    Applies the same staleness rule the paper marking path uses
    (:func:`get_latest_prices`: :func:`_stale_quote_cutoff` /
    :func:`_quote_staleness`, with the yfinance fresh-trade fallback when
    ``PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED``). Before sw219 (2026-11) a
    Quick Trade filled at whatever ``get_latest_quote`` returned, including a
    frozen FMP quote days old. Never raises.
    """
    import math

    from data.market_data import get_provider

    sym = (symbol or "").strip().upper()
    try:
        quote = get_provider().get_latest_quote(sym)
    except Exception as exc:  # noqa: BLE001 -- fail closed: no price
        logger.warning("get_checked_quote: quote fetch for %s failed: %s", sym, exc)
        return None, f"quote fetch failed ({type(exc).__name__})"
    try:
        price = float(getattr(quote, "price", None))
    except (TypeError, ValueError):
        return None, "the quote has no price"
    if not (math.isfinite(price) and price > 0.0):
        return None, "the quote has no positive price"
    reason = _quote_staleness(quote, _stale_quote_cutoff())
    if reason is None:
        return price, None
    fallback = _fresh_fallback_mark(sym, reason)
    if fallback is not None and math.isfinite(fallback) and fallback > 0.0:
        return float(fallback), None
    return None, f"stale quote: {reason}"


def get_current_price(symbol: str, fallback_price: Optional[float] = None) -> float:
    """
    Returns current stock price from FMP, falling back to previousClose or explicit fallback.

    No staleness check: not a fill price. Fills use :func:`get_checked_quote`.
    """
    quote = get_stock_quote(symbol)
    price = quote.get("price", 0.0)
    if price > 0.0:
        return price
    prev_close = quote.get("previousClose", 0.0)
    if prev_close > 0.0:
        return prev_close
    if fallback_price is not None and fallback_price > 0.0:
        return float(fallback_price)
    return 0.0
