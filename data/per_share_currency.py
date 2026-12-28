"""Per-share values must be in the currency of the share price (pure, no I/O).

A foreign company listed in the US reports EPS and book value in its home
currency while the price is in dollars, so comparing the two is meaningless.
No exchange rate is used or guessed: a value is kept, derived from a vendor
ratio that already agrees with the price's currency, or NaN (CONSTRAINT #4).
"""
from __future__ import annotations

import math
from typing import Any, Optional

# With no currency on record, raw and price/ratio this close are one currency.
# Vendor rounding and small price moves stay inside it; most exchange rates do not.
_SAME_CURRENCY_TOLERANCE = 0.05
_DEGENERATE = 1e-12


def currencies_match(price_currency: Any, statement_currency: Any) -> Optional[bool]:
    """True/False when both codes are known, else None. Case-sensitive on
    purpose: ``GBp`` (pence) and ``GBP`` (pounds) differ by 100x."""
    codes = [c.strip() if isinstance(c, str) else "" for c in (price_currency, statement_currency)]
    if not all(codes):
        return None
    return codes[0] == codes[1]


def per_share_in_price_currency(
    raw: float,
    *,
    currency_match: Optional[bool],
    price: float = math.nan,
    ratio: float = math.nan,
) -> float:
    """``raw`` (EPS, book value per share) in the price's currency, or NaN.

    ``currency_match`` True keeps ``raw``. Otherwise ``price / ratio`` is the
    only usable evidence, so pass ``ratio`` only if the vendor computes it
    with both sides in one currency. None (unknown) keeps ``raw`` when the two
    agree and takes the derived value when they do not. A missing ``raw`` is
    never filled in.
    """
    if not math.isfinite(raw):
        return math.nan
    if currency_match is True:
        return raw
    if not (math.isfinite(price) and price >= _DEGENERATE
            and math.isfinite(ratio) and ratio >= _DEGENERATE):
        return math.nan
    # A positive ratio beside a non-positive raw value is contradictory data.
    if raw <= 0:
        return math.nan
    derived = price / ratio
    if currency_match is None and abs(raw - derived) <= _SAME_CURRENCY_TOLERANCE * derived:
        return raw
    return derived
