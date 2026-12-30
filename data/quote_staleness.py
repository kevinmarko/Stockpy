"""One rule for "is this quote too old to be a live price?".

FMP's ``/quote`` can freeze for a single symbol and keep answering with the old
price (``docs/known_issues/fmp_quote_frozen_paper_close_rejected_2026_11_16.md``).
The live quote chain and fundamentals (``data/market_data.py``) and paper
marking (``pilots/price_provider.py``) all judge a quote with this module.

A quote is current when it is no older than the open of the most recent
COMPLETED regular session (``shared.market_hours.last_completed_session_open``)
less ``PAPER_FILL_MAX_QUOTE_AGE_SECONDS``. It is looser than the broker's fill
rule (quote within that many seconds of now) on purpose: a price is still needed
overnight, on weekends and holidays, and between the open and a thin name's
first trade, when the last trade of the latest session is the honest price. A
quote from before that session is a frozen feed, not a quiet market. Worst case
a current quote is about one and a half sessions old.

``PAPER_FILL_MAX_QUOTE_AGE_SECONDS <= 0`` turns the check off (the same switch
that turns off ``FMPPaperBroker``'s fill check).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def stale_quote_cutoff(now_utc: Optional[datetime] = None) -> Optional[datetime]:
    """The oldest quote time still accepted as current, or ``None`` when the
    check is off (or no session is found)."""
    from settings import settings
    from shared.market_hours import last_completed_session_open

    try:
        max_age = float(getattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900) or 0)
    except (TypeError, ValueError):
        max_age = 900.0
    if max_age <= 0:
        return None
    session_open = last_completed_session_open(now_utc if now_utc is not None else _now_utc())
    if session_open is None:
        return None
    return session_open - timedelta(seconds=max_age)


def quote_staleness(quote: Any, cutoff: Optional[datetime]) -> Optional[str]:
    """``None`` when ``quote`` is current, else why it is not. A quote with no
    usable timestamp (``Quote.timestamp is None``: age unknown, e.g. an FMP row
    with no ``timestamp`` field) is not current (fail closed, as in the
    broker)."""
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


def last_price_note(as_of: Optional[datetime], now_utc: Optional[datetime] = None) -> Optional[str]:
    """How to label a fill at a quote that is not a live price, or ``None``
    when it is one (market open by the clock, quote from today and no older
    than ``PAPER_FILL_MAX_QUOTE_AGE_SECONDS``).

    The staleness rule above accepts the last session's price on purpose, so a
    manual paper trade on a holiday or before the open fills at it; this says
    so. "last close" when the quote is the last print of a finished regular
    session, else "last trade" with its time. Never blocks anything. No
    network: a half day is caught by the quote's age, not a calendar."""
    from settings import settings
    from shared.market_hours import _ET, is_us_market_open

    if not isinstance(as_of, datetime):
        return "Filled at the last known price; the quote does not say when it is from."
    now = now_utc if now_utc is not None else _now_utc()
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)
    quote_et, now_et = as_of.astimezone(_ET), now.astimezone(_ET)
    try:
        max_age = float(getattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900) or 0)
    except (TypeError, ValueError):
        max_age = 900.0
    is_open = is_us_market_open(now)
    if is_open and quote_et.date() == now_et.date() and (
            max_age <= 0 or (now - as_of).total_seconds() <= max_age):
        return None
    day = f"{quote_et:%b} {quote_et.day}, {quote_et.year}"
    minute = quote_et.hour * 60 + quote_et.minute
    session_over = quote_et.date() < now_et.date() or (not is_open and now_et.hour >= 16)
    # Vendors stamp the closing print up to a few minutes after 16:00.
    if session_over and quote_et.weekday() < 5 and 9 * 60 + 30 <= minute <= 16 * 60 + 15:
        return f"Filled at the last close, {day}."
    return f"Filled at the last trade, {day}, {quote_et:%H:%M} ET."
