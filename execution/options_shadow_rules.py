"""Pure rules of study O1, the no-cash options shadow book
(``docs/experiments/o1_options_shadow.md``).

No I/O, no clock, no broker. A *snapshot* is one saved chain: a mapping with
``underlying_price``, ``underlying_bid``, ``underlying_ask`` and ``quotes``
(mappings with ``expiry`` (date), ``strike``, ``right`` "P"/"C", ``bid``,
``ask``). Picks read only the snapshot and the date they are given.

Fills: sell at bid, buy at ask. Never mid, last or a model price (the mid and
Black-Scholes are used only to *select* by delta).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Tuple, Union

from data.option_symbols import black_scholes_price
from shared.market_hours import is_nyse_trading_day

UNDERLYING = "SPY"
ARM_PUT = "put"
ARM_SPREAD = "spread"
ARMS = (ARM_PUT, ARM_SPREAD)
START_DATE = date(2027, 1, 4)  # first session that may open a trade
READ_PUT_TRADES = 24  # the read: this many closed put trades,
READ_LATEST = date(2029, 1, 31)  # or this date, whichever comes first
FEE_PER_CONTRACT = 0.65  # per leg, each way; none at cash settlement
MULTIPLIER = 100
PUT_DTE = (21, 45, 30)  # (min, max, target)
SPREAD_DTE = (30, 45, 37)
SPREAD_DELTA_TARGET = 0.30
SPREAD_DELTA_RANGE = (0.20, 0.40)
SPREAD_WIDTH = 5.0
EXIT_DTE = 21
PROFIT_TAKE = 0.50  # close when the debit is at most this share of the credit
UNDERLYING_MAX_SPREAD = 0.002  # (ask - bid) / mid of a believable SPY quote
UNDERLYING_MAX_PRICE_GAP = 0.003  # |chain price - mid| / mid
NEAR_SPOT_BAND = 0.02  # a usable chain has a two-sided put this close to spot
EXPECTED_DIVIDEND_MONTHS = (3, 6, 9, 12)  # SPY: ex-date on the third Friday
EXPECTED_DIVIDEND_TOLERANCE_DAYS = 7

_IV_LOW, _IV_HIGH, _IV_STEPS = 1e-4, 5.0, 80
_STRIKE_TOL = 1e-6


@dataclass(frozen=True)
class Reason:
    """Why no trade (or no exit) happens."""
    reason: str


@dataclass(frozen=True)
class Pick:
    arm: str
    expiry: date
    short_strike: float
    short_bid: float
    short_delta: float  # signed (a put's is negative)
    long_strike: Optional[float] = None
    long_ask: Optional[float] = None
    long_delta: Optional[float] = None

    @property
    def credit(self) -> float:
        return self.short_bid - (self.long_ask or 0.0)

    @property
    def net_delta(self) -> float:
        """Share-equivalent long delta per unit of the position (positive)."""
        return abs(self.short_delta) - abs(self.long_delta or 0.0)

    @property
    def legs(self) -> int:
        return 1 if self.long_strike is None else 2


def _finite(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def usable_sell(bid: Any, ask: Any) -> bool:
    """A two-sided quote a fill may use: both finite, positive, not crossed."""
    b, a = _finite(bid), _finite(ask)
    return b is not None and a is not None and 0 < b <= a


def quote_spot(snapshot: Mapping[str, Any]) -> Optional[float]:
    """SPY as of the option quotes: the mid of the snapshot's own bid and ask, or
    None. Yahoo's bid/ask and option quotes are delayed while its last price is
    live, so the last price is never used to pick a strike or solve a delta."""
    bid, ask = snapshot.get("underlying_bid"), snapshot.get("underlying_ask")
    return (float(bid) + float(ask)) / 2.0 if usable_sell(bid, ask) else None


def usable_buy_to_close(ask: Any) -> bool:
    """Buying a short leg back needs only a real ask."""
    a = _finite(ask)
    return a is not None and a > 0


def underlying_quote_problem(price: Any, bid: Any, ask: Any) -> Optional[str]:
    """Why an underlying quote cannot be believed, or None when it can."""
    p, b, a = _finite(price), _finite(bid), _finite(ask)
    if p is None or b is None or a is None or min(p, b, a) <= 0:
        return "underlying_quote_incomplete"
    if b > a:
        return "underlying_quote_crossed"
    mid = (b + a) / 2.0
    if (a - b) / mid > UNDERLYING_MAX_SPREAD:
        return "underlying_spread_too_wide"
    if abs(p - mid) / mid > UNDERLYING_MAX_PRICE_GAP:
        return "underlying_price_off_quote"
    return None


def implied_delta(spot: float, strike: float, t_years: float, mid: float, right: str,
                  r: float) -> Optional[float]:
    """Signed Black-Scholes delta at the volatility that reprices ``mid``
    (bisection), or None when no volatility in range does."""
    values = [_finite(v) for v in (spot, strike, t_years, mid, r)]
    if any(v is None for v in values) or min(values[:4]) <= 0:
        return None
    kind = "call" if str(right).upper().startswith("C") else "put"
    low, high = _IV_LOW, _IV_HIGH
    if not (black_scholes_price(spot, strike, t_years, low, kind, r) < mid
            < black_scholes_price(spot, strike, t_years, high, kind, r)):
        return None
    for _ in range(_IV_STEPS):
        sigma = (low + high) / 2.0
        if black_scholes_price(spot, strike, t_years, sigma, kind, r) < mid:
            low = sigma
        else:
            high = sigma
    sigma = (low + high) / 2.0
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma ** 2) * t_years) / (sigma * math.sqrt(t_years))
    cdf = 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))
    return cdf if kind == "call" else cdf - 1.0


def third_friday(year: int, month: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 14)


def is_monthly_expiry(day: date) -> bool:
    """The third Friday, or the Thursday before it when that Friday is not a
    session. False when the calendar is unavailable."""
    friday = third_friday(day.year, day.month)
    trading = is_nyse_trading_day(friday)
    if trading is None:
        return False
    return day == (friday if trading else friday - timedelta(days=1))


def _monthly_expiry(snapshot: Mapping[str, Any], today: date,
                    window: Tuple[int, int, int]) -> Optional[date]:
    low, high, target = window
    days = {q["expiry"] for q in snapshot.get("quotes", ())}
    eligible = [e for e in days if low <= (e - today).days <= high and is_monthly_expiry(e)]
    if not eligible:
        return None
    return min(eligible, key=lambda e: (abs((e - today).days - target), e))


def _calendar_has_monthly(today: date, window: Tuple[int, int, int]) -> bool:
    low, high, _ = window
    return any(is_monthly_expiry(today + timedelta(days=n)) for n in range(low, high + 1))


def snapshot_problem(snapshot: Mapping[str, Any], today: date,
                     required_expiries: Iterable[date]) -> Optional[str]:
    """Why a fetched chain must not be stored (the caller retries), or None.
    A required (held) expiry before ``today`` is no longer listed and is not
    asked for."""
    spot = quote_spot(snapshot)
    if spot is None:
        return "no_underlying_price"
    listed = {q["expiry"] for q in snapshot.get("quotes", ())}
    if any(e >= today and e not in listed for e in required_expiries):
        return "held_expiry_missing"
    for arm, window in ((ARM_PUT, PUT_DTE), (ARM_SPREAD, SPREAD_DTE)):
        if not _calendar_has_monthly(today, window):
            continue
        expiry = _monthly_expiry(snapshot, today, window)
        if expiry is None:
            return f"{arm}_monthly_expiry_missing"
        if not any(abs(k - spot) <= NEAR_SPOT_BAND * spot and usable_sell(q.get("bid"), q.get("ask"))
                   for k, q in _puts(snapshot, expiry).items()):
            return "no_two_sided_put_near_spot"
    return None


def _puts(snapshot: Mapping[str, Any], expiry: date) -> Dict[float, Mapping[str, Any]]:
    return {float(q["strike"]): q for q in snapshot.get("quotes", ())
            if q["expiry"] == expiry and str(q["right"]).upper() == "P"}


def _find(strikes: Mapping[float, Mapping[str, Any]], strike: float) -> Optional[Mapping[str, Any]]:
    for k, quote in strikes.items():
        if abs(k - strike) < _STRIKE_TOL:
            return quote
    return None


def _delta(snapshot: Mapping[str, Any], quote: Mapping[str, Any], today: date, r: float) -> Optional[float]:
    if not usable_sell(quote.get("bid"), quote.get("ask")):
        return None
    mid = (float(quote["bid"]) + float(quote["ask"])) / 2.0
    return implied_delta(quote_spot(snapshot), float(quote["strike"]),
                         (quote["expiry"] - today).days / 365.0, mid, "P", r)


def pick_put(snapshot: Mapping[str, Any], today: date, r: float) -> Union[Pick, Reason]:
    spot = quote_spot(snapshot)
    if spot is None:
        return Reason("no_underlying_price")
    expiry = _monthly_expiry(snapshot, today, PUT_DTE)
    if expiry is None:
        return Reason("no_monthly_expiry")
    puts = _puts(snapshot, expiry)
    below = [k for k in puts if k <= spot + _STRIKE_TOL]
    if not below:
        return Reason("no_strike_at_or_below_spot")
    quote = puts[max(below)]
    if not usable_sell(quote.get("bid"), quote.get("ask")):
        return Reason("unusable_short_quote")
    delta = _delta(snapshot, quote, today, r)
    if delta is None:
        return Reason("delta_unsolvable")
    pick = Pick(ARM_PUT, expiry, max(below), float(quote["bid"]), delta)
    if pick.credit * MULTIPLIER - FEE_PER_CONTRACT <= 0:
        return Reason("no_credit_after_fees")
    return pick


def _unpriced_near_target(puts: Mapping[float, Mapping[str, Any]],
                          deltas: Mapping[float, float]) -> Optional[str]:
    """Why the strike nearest the target delta cannot be known: a listed strike
    that brackets it has no delta. A put's |delta| rises with its strike, so
    only strikes between the two solved neighbours of the target can be nearer."""
    strikes = sorted(puts)
    below = [k for k, d in deltas.items() if abs(d) <= SPREAD_DELTA_TARGET]
    above = [k for k, d in deltas.items() if abs(d) > SPREAD_DELTA_TARGET]
    if below and above:
        low, high = sorted((max(below), min(above)))
        span = [k for k in strikes if low <= k <= high]
    elif above:  # the next listed strike down could be the nearer one
        i = strikes.index(min(above))
        span = strikes[max(i - 1, 0):i]
    else:  # likewise the next one up
        i = strikes.index(max(below))
        span = strikes[i + 1:i + 2]
    for k in span:
        if k not in deltas:
            usable = usable_sell(puts[k].get("bid"), puts[k].get("ask"))
            return "delta_unsolvable" if usable else "unusable_short_quote"
    return None


def pick_spread(snapshot: Mapping[str, Any], today: date, r: float) -> Union[Pick, Reason]:
    if quote_spot(snapshot) is None:
        return Reason("no_underlying_price")
    expiry = _monthly_expiry(snapshot, today, SPREAD_DTE)
    if expiry is None:
        return Reason("no_monthly_expiry")
    puts = _puts(snapshot, expiry)
    deltas = {k: d for k, q in puts.items() if (d := _delta(snapshot, q, today, r)) is not None}
    if not deltas:
        return Reason("delta_unsolvable")
    problem = _unpriced_near_target(puts, deltas)
    if problem is not None:
        return Reason(problem)
    strike = min(deltas, key=lambda k: (abs(abs(deltas[k]) - SPREAD_DELTA_TARGET), -k))
    low, high = SPREAD_DELTA_RANGE
    if not low <= abs(deltas[strike]) <= high:
        return Reason("no_short_delta_in_range")
    long_quote = _find(puts, strike - SPREAD_WIDTH)
    if long_quote is None:
        return Reason("long_strike_missing")
    if not usable_sell(long_quote.get("bid"), long_quote.get("ask")):
        return Reason("unusable_long_quote")
    long_delta = _delta(snapshot, long_quote, today, r)
    if long_delta is None:
        return Reason("delta_unsolvable")
    pick = Pick(ARM_SPREAD, expiry, strike, float(puts[strike]["bid"]), deltas[strike],
                strike - SPREAD_WIDTH, float(long_quote["ask"]), long_delta)
    if pick.credit * MULTIPLIER - 2 * FEE_PER_CONTRACT <= 0:
        return Reason("no_credit_after_fees")
    if pick.credit >= SPREAD_WIDTH:
        return Reason("credit_not_below_width")
    return pick


def control_shares(net_delta: float) -> float:
    return MULTIPLIER * net_delta


def build_trade(pick: Pick, snapshot: Mapping[str, Any], today: date) -> Union[Dict[str, Any], Reason]:
    """The row a pick opens. The control is bought at the underlying's ask."""
    if not usable_sell(snapshot.get("underlying_bid"), snapshot.get("underlying_ask")):
        return Reason("unusable_underlying_quote")
    return {
        "arm": pick.arm, "underlying": UNDERLYING, "entry_session": today,
        "entry_snapshot_id": snapshot.get("id"), "expiry": pick.expiry,
        "short_strike": pick.short_strike, "long_strike": pick.long_strike,
        "entry_short_bid": pick.short_bid, "entry_long_ask": pick.long_ask,
        "entry_credit": pick.credit, "entry_fees": pick.legs * FEE_PER_CONTRACT,
        "short_delta": pick.short_delta, "long_delta": pick.long_delta,
        "net_delta": pick.net_delta, "control_shares": control_shares(pick.net_delta),
        "control_entry_price": float(snapshot["underlying_ask"]),
    }


def capital_base(trade: Mapping[str, Any]) -> float:
    """The dollars P&L percentages are taken over."""
    if trade["arm"] == ARM_PUT:
        return MULTIPLIER * float(trade["short_strike"])
    return MULTIPLIER * SPREAD_WIDTH


def _expected_ex_dates(entry: date, exit_day: date) -> Iterable[date]:
    """SPY's quarterly expected ex-dates whose real ex-date (up to
    ``EXPECTED_DIVIDEND_TOLERANCE_DAYS`` either side) could fall in
    ``entry < ex <= exit_day``."""
    tolerance = timedelta(days=EXPECTED_DIVIDEND_TOLERANCE_DAYS)
    first, last = entry - tolerance, exit_day + tolerance
    for year in range(first.year, last.year + 1):
        for month in EXPECTED_DIVIDEND_MONTHS:
            day = third_friday(year, month)
            while is_nyse_trading_day(day) is False:
                day -= timedelta(days=1)
            if first < day <= last:
                yield day


def dividends_in_window(rows: Iterable[Tuple[date, Optional[float]]], entry_session: date,
                        exit_session: date) -> Tuple[Optional[list], Optional[str]]:
    """``(rows with entry < ex-date <= exit, None)``, or ``(None, reason)`` when
    the cash owed to the control cannot be known. Only listed ex-dates inside the
    window are credited. An expected date that could belong to the window, even
    one just outside it, must first have a listed ex-date (inside the window or
    not) within the tolerance."""
    listed = list(rows)
    inside = []
    for ex, amount in listed:
        if entry_session < ex <= exit_session:
            value = _finite(amount)
            if value is None or value <= 0:
                return None, "dividend_amount_missing"
            inside.append((ex, value))
    for expected in _expected_ex_dates(entry_session, exit_session):
        if not any(abs((ex - expected).days) <= EXPECTED_DIVIDEND_TOLERANCE_DAYS for ex, _ in listed):
            return None, "expected_dividend_not_listed"
    return inside, None


def financing_charge(shares: Any, entry_price: Any, annual_rate: Any, days: Any) -> Optional[float]:
    """Interest the control forgoes relative to the option arm's collateral:
    ``shares * entry_price * annual_rate * days / 365``. The study's primary
    metric is d = option P&L - (control P&L - financing). None when any input is
    missing or non-finite."""
    values = [_finite(v) for v in (shares, entry_price, annual_rate, days)]
    if any(v is None for v in values):
        return None
    n, price, rate, held = values
    return n * price * rate * held / 365.0


def _close_fields(trade: Mapping[str, Any], exit_day: date, reason: str, debit: float, exit_fees: float,
                  control_exit: float, dividends: Iterable[Tuple[date, float]]) -> Dict[str, Any]:
    per_share = float(sum(amount for ex, amount in dividends
                          if trade["entry_session"] < ex <= exit_day))
    shares = float(trade["control_shares"])
    option_pnl = ((float(trade["entry_credit"]) - debit) * MULTIPLIER
                  - float(trade["entry_fees"]) - exit_fees)
    control_pnl = shares * (control_exit - float(trade["control_entry_price"]) + per_share)
    base = capital_base(trade)
    return {
        "exit_session": exit_day, "exit_reason": reason, "exit_debit": debit, "exit_fees": exit_fees,
        "control_exit_price": control_exit, "dividends_per_share": per_share,
        "dividends_cash": shares * per_share, "option_pnl": option_pnl, "control_pnl": control_pnl,
        "option_pnl_pct": 100.0 * option_pnl / base, "control_pnl_pct": 100.0 * control_pnl / base,
    }


def intrinsic_put(strike: float, close: float) -> float:
    return max(0.0, strike - close)


def settle(trade: Mapping[str, Any], close: float,
           dividends: Iterable[Tuple[date, float]]) -> Dict[str, Any]:
    """Cash settlement at the expiry session's official close: intrinsic value,
    no fee; the control is marked out at the same close."""
    debit = intrinsic_put(float(trade["short_strike"]), close)
    if trade.get("long_strike") is not None:
        debit -= intrinsic_put(float(trade["long_strike"]), close)
    fields = _close_fields(trade, trade["expiry"], "expiry_settlement", debit, 0.0, close, dividends)
    fields["settle_close"] = close
    return fields


def spread_exit(trade: Mapping[str, Any], snapshot: Mapping[str, Any], today: date,
                ) -> Union[None, Reason, Callable[[Iterable[Tuple[date, float]]], Dict[str, Any]]]:
    """None = hold. ``Reason`` = the legs cannot be priced, nothing happens.
    Otherwise a function of the dividends giving the closing fields (so the
    caller fetches dividends only when a trade really closes).

    Order: ``time_21dte`` (21 or fewer days left), else ``profit_50``."""
    time_up = (trade["expiry"] - today).days <= EXIT_DTE
    puts = _puts(snapshot, trade["expiry"])
    short, long_ = _find(puts, float(trade["short_strike"])), _find(puts, float(trade["long_strike"]))
    if short is None or long_ is None:
        return Reason("held_leg_not_quoted")
    if not usable_buy_to_close(short.get("ask")):
        return Reason("unusable_short_quote")
    if not usable_sell(long_.get("bid"), long_.get("ask")):
        return Reason("unusable_long_quote")
    ask, bid = float(short["ask"]), float(long_["bid"])
    debit = ask - bid
    if debit < 0:
        return Reason("inverted_spread_quotes")
    if debit > SPREAD_WIDTH + 1e-9:
        return Reason("debit_above_width")
    if time_up:
        reason = "time_21dte"
    elif debit <= PROFIT_TAKE * float(trade["entry_credit"]) + 1e-9:
        reason = "profit_50"
    else:
        return None
    if not usable_sell(snapshot.get("underlying_bid"), snapshot.get("underlying_ask")):
        return Reason("unusable_underlying_quote")

    def fields(divs: Iterable[Tuple[date, float]]) -> Dict[str, Any]:
        out = _close_fields(trade, today, reason, debit, 2 * FEE_PER_CONTRACT,
                            float(snapshot["underlying_bid"]), divs)
        out.update(exit_short_ask=ask, exit_long_bid=bid)
        return out

    return fields
