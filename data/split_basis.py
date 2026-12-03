"""The one rule for restamping a price-dependent fundamentals payload to today's price.

A cached ratios-ttm payload (``data/market_data.py``) or a last-known-good
fundamentals copy (``data/fundamentals_fallback.py``) carries P/E, P/B and
dividend yield computed at an earlier price. Moving them to today's price with
``today / as_of`` is right only while the per-share basis is unchanged. A split
or stock dividend changes it, and a 5:4 split (a 20% price move) or a 5% stock
dividend slipped under the old "move over 25%" test (batch review 17 br009).

Order of the checks, first match wins:

1. no usable as-of or current price -> ``no_price`` (no factor);
2. a move beyond ``RESCALE_MAX_MOVE`` -> ``move_too_far`` (big splits, reverse splits);
3. the split calendar lists an ex-date after the copy was priced (or on its day
   when the copy was priced before the 09:30 ET open) -> ``split_in_window``;
4. calendar unknown and the price fell more than ``UNKNOWN_SPLITS_MAX_FALL`` ->
   ``splits_unknown_fall`` (a forward split lowers the price; an unknown calendar
   cannot rule one out, a rise cannot be a forward split);
5. otherwise ``restamped`` with the factor.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

#: Largest relative price move that is still rescaled (fixed algorithm constant: ordinary
#: daily moves stay far inside it; a refetch past it costs one call).
RESCALE_MAX_MOVE = 0.25
#: With an unknown calendar, a fall past this is treated as a possible forward split.
UNKNOWN_SPLITS_MAX_FALL = 0.05

_ET = ZoneInfo("America/New_York")
_OPEN = dtime(9, 30)

RESTAMPED = "restamped"
NO_PRICE = "no_price"
MOVE_TOO_FAR = "move_too_far"
SPLIT_IN_WINDOW = "split_in_window"
SPLITS_UNKNOWN_FALL = "splits_unknown_fall"


@dataclass(frozen=True)
class BasisCheck:
    """``factor`` is the multiplier to apply (None = do not rescale); ``reason``
    is one of the module constants. ``suspect`` = the basis may have changed."""

    factor: Optional[float]
    reason: str

    @property
    def suspect(self) -> bool:
        return self.reason not in (RESTAMPED, NO_PRICE)


def _usable(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) and out >= 1e-12 else None


def price_factor(as_of_price: Any, now_price: Any) -> BasisCheck:
    """Checks 1 and 2 only (no calendar): ``restamped`` here means "within the move bound"."""
    a, n = _usable(as_of_price), _usable(now_price)
    if a is None or n is None:
        return BasisCheck(None, NO_PRICE)
    factor = n / a
    if abs(factor - 1.0) > RESCALE_MAX_MOVE:
        return BasisCheck(None, MOVE_TOO_FAR)
    return BasisCheck(factor, RESTAMPED)


def check_price_basis(
    symbol: str,
    as_of_utc: Optional[datetime],
    as_of_price: Any,
    now_price: Any,
    *,
    now_utc: datetime,
    allow_fetch: bool,
) -> BasisCheck:
    """May the payload priced at ``as_of_price`` (at ``as_of_utc``; None = unknown age,
    e.g. a legacy cache entry, then the whole calendar window is checked) be moved
    to ``now_price``? ``allow_fetch=False`` never calls the vendor. Never raises."""
    base = price_factor(as_of_price, now_price)
    if base.reason != RESTAMPED:
        return base
    factor = base.factor
    try:
        from data import split_calendar

        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        today = now_utc.astimezone(_ET).date()
        if as_of_utc is None:
            as_of_date: date = split_calendar.window_start(today) - timedelta(days=1)
            before_open = False
        else:
            if as_of_utc.tzinfo is None:
                as_of_utc = as_of_utc.replace(tzinfo=timezone.utc)
            local = as_of_utc.astimezone(_ET)
            as_of_date, before_open = local.date(), local.time() < _OPEN
        start = split_calendar.window_start(today) if as_of_utc is None else as_of_date
        splits = split_calendar.splits_between(symbol, start, today, allow_fetch=allow_fetch)
    except Exception:  # noqa: BLE001 - unknown calendar, CONSTRAINT #6
        splits = None
    if splits is not None:
        for ex in splits:
            if as_of_date < ex <= today or (ex == as_of_date and before_open):
                return BasisCheck(None, SPLIT_IN_WINDOW)
        return BasisCheck(factor, RESTAMPED)
    if factor is not None and factor < 1.0 - UNKNOWN_SPLITS_MAX_FALL:
        return BasisCheck(None, SPLITS_UNKNOWN_FALL)
    return BasisCheck(factor, RESTAMPED)
