"""US market-hours helpers shared by the orchestrator daemon, the pipeline and preflight.

Moved verbatim from ``engine/advisory_agent.py`` in shrink step 5.5, when that module's
``--agent`` loop was archived to ``legacy/`` with ``main.py`` (operator decision 4).
"""

from __future__ import annotations

import functools
import logging
import threading
from datetime import date, datetime, timezone
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# Timezone constants (mirror execution/risk_gate.py)
_ET = ZoneInfo("America/New_York")
_RTH_OPEN_HM = (9, 30)
_RTH_CLOSE_HM = (16, 0)

# ---------------------------------------------------------------------------
# Market-hours detection
# ---------------------------------------------------------------------------

def is_us_market_open(now_utc: datetime) -> bool:
    """Return True iff `now_utc` falls within NYSE regular trading hours.

    RTH = 09:30 – 16:00 America/New_York, Monday-Friday.  Holiday calendar
    is NOT applied (would require pandas_market_calendars or an external
    feed); the operator should set `enforce_market_hours=False` if running
    on a half-day or holiday.

    Parameters
    ----------
    now_utc :
        Timezone-aware UTC datetime.  Naive datetimes are promoted to UTC.
    """
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    now_et = now_utc.astimezone(_ET)
    if now_et.weekday() >= 5:  # Saturday=5, Sunday=6
        return False
    open_t = now_et.replace(
        hour=_RTH_OPEN_HM[0], minute=_RTH_OPEN_HM[1], second=0, microsecond=0,
    )
    close_t = now_et.replace(
        hour=_RTH_CLOSE_HM[0], minute=_RTH_CLOSE_HM[1], second=0, microsecond=0,
    )
    return open_t <= now_et <= close_t


# One ``(at, value)`` tuple under one key: a single dict store/load is atomic
# under the GIL, so a concurrent reader never pairs one call's timestamp with
# another call's value.
_MARKET_OPEN_CACHE: Dict[str, Any] = {"entry": None}
_MARKET_OPEN_CACHE_SECONDS = 60.0


def _fmp_market_is_open() -> Optional[bool]:
    """FMP's live ``isMarketOpen`` for NASDAQ, or None when unavailable."""
    try:
        from data import fmp_client

        payload = fmp_client.exchange_market_hours("NASDAQ")
        row = payload[0] if isinstance(payload, list) and payload else payload
        value = row.get("isMarketOpen") if isinstance(row, dict) else None
        return value if isinstance(value, bool) else None
    except Exception as exc:  # noqa: BLE001 -- fall back to the local calendar
        logger.debug("FMP market-hours lookup failed: %s", exc)
        return None


def is_us_market_open_now(now_utc: datetime) -> bool:
    """Holiday- and early-close-aware "is the US market open right now".

    Primary source: FMP ``exchange-market-hours`` ``isMarketOpen`` (covers
    holidays and early closes), cached for 60 s. Fallback when FMP is
    unavailable: :func:`is_us_market_open` (weekday 09:30-16:00 ET) AND today
    is not an NYSE holiday (``holidays.NYSE``). Disclosed gap: the fallback
    has no early-close data, so on a half day it reports open until 16:00.
    Use this for anything that SUBMITS orders; the plain clock check remains
    for display/cadence callers.
    """
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    entry = _MARKET_OPEN_CACHE.get("entry")
    if entry is not None:
        cached_at, cached_value = entry
        if abs((now_utc - cached_at).total_seconds()) < _MARKET_OPEN_CACHE_SECONDS:
            return bool(cached_value)

    value = _fmp_market_is_open()
    if value is None:
        value = offline_us_market_open(now_utc)
    _MARKET_OPEN_CACHE["entry"] = (now_utc, value)
    return value


def offline_us_market_open(now_utc: datetime) -> bool:
    """:func:`is_us_market_open_now`'s no-network fallback: weekday 09:30-16:00
    ET (:func:`is_us_market_open`) AND today is not an NYSE holiday
    (``holidays.NYSE``). No early-close data (a half day reads open until
    16:00). An unavailable holiday calendar reads as CLOSED (fail closed).
    Never touches the network, so callers with a hard deadline can use it when
    the FMP read is too slow.
    """
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    if not is_us_market_open(now_utc):
        return False
    try:
        import holidays

        return now_utc.astimezone(_ET).date() not in holidays.NYSE()
    except Exception as exc:  # noqa: BLE001 -- no calendar: fail closed
        logger.warning("NYSE holiday calendar unavailable (%s); treating market as closed.", exc)
        return False


def reset_market_open_cache() -> None:
    """Clear the 60 s market-open cache (tests)."""
    _MARKET_OPEN_CACHE["entry"] = None


def et_session_date(now_utc: datetime) -> date:
    """The America/New_York calendar date of ``now_utc`` -- the key of one
    ET trading session (a naive datetime is read as UTC). Used to key
    once-per-session state such as ``execution/start_of_day_equity.py``."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(_ET).date()


def is_extended_hours(now_utc: datetime) -> bool:
    """Return True iff `now_utc` is inside the 4 AM – 8 PM ET weekday window.

    Used to distinguish "premarket / aftermarket" cadence from
    "overnight / weekend" cadence.  RTH is a strict subset of extended hours.
    """
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    now_et = now_utc.astimezone(_ET)
    if now_et.weekday() >= 5:
        return False
    return 4 <= now_et.hour < 20


def is_automatic_run_gated(now_utc: datetime, *, extended_hours_only: bool) -> bool:
    """True when an automatic-trigger cycle (the daemon timer) should be
    skipped: the gate is enabled AND `now_utc` falls outside the extended-hours
    window. Single source of truth for the
    `settings.ORCHESTRATOR_EXTENDED_HOURS_ONLY and not is_extended_hours(now_utc)`
    expression. Never gates manual/API-triggered runs -- those call sites simply
    never call this function."""
    return bool(extended_hours_only) and not is_extended_hours(now_utc)


def has_regular_session_closed(now_utc: datetime) -> bool:
    """True iff the America/New_York clock at ``now_utc`` is at or past the
    16:00 regular close on that ET calendar date (a naive datetime is read as
    UTC). No holiday or early-close data: on a half day this reports "not
    closed" until 16:00, so a caller dropping a still-forming bar drops it
    for longer than needed (the conservative direction). Used by
    ``macro_engine.py`` to keep today's partial SPY bar out of the
    calibrated HMM regime reading."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    now_et = now_utc.astimezone(_ET)
    close_t = now_et.replace(
        hour=_RTH_CLOSE_HM[0], minute=_RTH_CLOSE_HM[1], second=0, microsecond=0,
    )
    return now_et >= close_t


def last_completed_session_open(now_utc: datetime) -> Optional[datetime]:
    """The 09:30 ET open (as UTC) of the most recent NYSE regular session whose
    16:00 ET close is at or before ``now_utc`` (a naive datetime is read as
    UTC). Weekends and ``holidays.NYSE`` holidays are skipped. On an early-close
    day the 16:00 close is still used, so that day only counts as completed
    from 16:00 (the conservative direction for a staleness cutoff: the previous
    session stays the reference a little longer). Without the holiday calendar
    every weekday counts as a session, so on a holiday the holiday itself is
    taken as the last session and older quotes read as stale (fails closed).
    Returns ``None`` only if no session is found in the last 15 days.
    No network. Used by ``pilots/price_provider.py`` to tell a frozen quote
    from the last trade of the latest session."""
    from datetime import time as _time, timedelta

    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    now_et = now_utc.astimezone(_ET)
    try:
        import holidays

        calendar = holidays.NYSE()
    except Exception as exc:  # noqa: BLE001 -- no calendar: every weekday is a session
        logger.debug("NYSE holiday calendar unavailable (%s).", exc)
        calendar = None
    for back in range(15):
        day = now_et.date() - timedelta(days=back)
        if day.weekday() >= 5 or (calendar is not None and day in calendar):
            continue
        close_et = datetime.combine(day, _time(*_RTH_CLOSE_HM), tzinfo=_ET)
        if close_et <= now_et:
            open_et = datetime.combine(day, _time(*_RTH_OPEN_HM), tzinfo=_ET)
            return open_et.astimezone(timezone.utc)
    return None


# ---------------------------------------------------------------------------
# Paper-ledger session clock (regular / pre / post)
# ---------------------------------------------------------------------------

_PRE_OPEN_HM = (4, 0)
_EARLY_CLOSE_HM = (13, 0)
_POST_WINDOW_HOURS = 4


@functools.lru_cache(maxsize=1)
def _nyse_calendar_cached() -> Any:
    """The one ``holidays.NYSE()`` object, built once per process. Raises when
    the package is unavailable; lru_cache does not cache a raise, so a failed
    build is retried on the next call (tests that simulate the package missing
    clear this cache first)."""
    import holidays

    return holidays.NYSE()


# holidays.NYSE populates each year lazily on first lookup (a dict mutation),
# so membership checks on the shared calendar are serialized.
_NYSE_LOOKUP_LOCK = threading.Lock()


def _nyse_calendar() -> Any:
    """The cached ``holidays.NYSE()`` or None when the package is unavailable."""
    try:
        return _nyse_calendar_cached()
    except Exception as exc:  # noqa: BLE001 -- no calendar: callers fail closed
        logger.debug("NYSE holiday calendar unavailable (%s).", exc)
        return None


def is_nyse_trading_day(d: date) -> Optional[bool]:
    """True iff ``d`` is a weekday and not a ``holidays.NYSE`` holiday.

    ``None`` when the holiday package is unavailable (unknown; callers fail
    closed). No network.
    """
    calendar = _nyse_calendar()
    if calendar is None:
        return None
    if d.weekday() >= 5:
        return False
    with _NYSE_LOOKUP_LOCK:
        return d not in calendar


def nyse_early_close(d: date) -> Optional[bool]:
    """True iff NYSE closes at 13:00 ET on ``d``; False otherwise; ``None``
    when the holiday package is unavailable (unknown; callers fail closed).

    Only these rules are applied (no other half days are modelled): July 3 when
    it is a weekday trading day (so not when July 4 is a Saturday and July 3 is
    the observed holiday); the day after Thanksgiving (4th Thursday of
    November); December 24 when it is a weekday trading day. A date that is
    not a trading day is never an early close. Consequently 2027-07-02 (the
    Friday before the observed July 5 holiday) is NOT an early close under
    these rules.
    """
    trading = is_nyse_trading_day(d)
    if trading is None:
        return None
    if not trading:
        return False
    if d.month == 7 and d.day == 3:
        return True
    if d.month == 12 and d.day == 24:
        return True
    if d.month == 11 and d.weekday() == 4:
        # Friday after the 4th Thursday: that Thursday is d - 1 day.
        thursday = d.day - 1
        return thursday >= 1 and (thursday - 1) // 7 == 3
    return False


def paper_session(
    now_utc: datetime, *, regular_open: Optional[bool] = None,
) -> Optional[str]:
    """The paper ledger's session clock: ``"regular"``, ``"pre"``, ``"post"`` or None.

    A naive datetime is read as UTC. ``regular_open`` is the caller's already
    taken regular-session reading; when None it is read from
    :func:`is_us_market_open_now` (looked up at call time; that reader keeps a
    live 60 s cache, so pass the WALL clock, never a cycle-start timestamp).

    * regular_open True -> ``"regular"``, except on an NYSE early-close day at
      or after 13:00 ET, where it is ignored and the post rule applies (the
      offline fallback of :func:`is_us_market_open_now` has no half-day data
      and reads open until 16:00).
    * Otherwise, only on an NYSE trading day (unknown calendar -> None):
      04:00 <= ET < 09:30 -> ``"pre"``; close <= ET < close + 4 h ->
      ``"post"`` with close 13:00 on an early-close day, else 16:00. An
      unknown early-close reading gives no ``"post"`` (fail closed).
    * ``regular_open`` False while the ET clock is inside the regular session
      of a normal day (a halt or a data problem) -> None, never pre/post.
    * Everything else (overnight, weekends, holidays) -> None.

    Robinhood / real-money paths keep using :func:`is_us_market_open_now`.
    """
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    if regular_open is None:
        regular_open = bool(is_us_market_open_now(now_utc))
    now_et = now_utc.astimezone(_ET)
    day = now_et.date()
    t = (now_et.hour, now_et.minute, now_et.second, now_et.microsecond)
    if regular_open:
        past_half_day_close = (
            t >= _EARLY_CLOSE_HM + (0, 0) and nyse_early_close(day) is True
        )
        if not past_half_day_close:
            return "regular"
    if is_nyse_trading_day(day) is not True:
        return None
    early = nyse_early_close(day)
    pre_open = _PRE_OPEN_HM + (0, 0)
    rth_open = _RTH_OPEN_HM + (0, 0)
    if pre_open <= t < rth_open:
        return "pre"
    if early is None:
        return None
    close_hm = _EARLY_CLOSE_HM if early else _RTH_CLOSE_HM
    close_t = close_hm + (0, 0)
    post_end = (close_hm[0] + _POST_WINDOW_HOURS, close_hm[1], 0, 0)
    if close_t <= t < post_end:
        return "post"
    return None


def paper_session_window(
    now_utc: datetime, session: Optional[str],
) -> Optional[Tuple[datetime, datetime]]:
    """UTC ``(start, end)`` of today's (ET date of ``now_utc``) paper
    ``session`` window: ``"pre"`` = [04:00, 09:30) ET; ``"post"`` =
    [close, close + 4 h) with close 13:00 ET on an NYSE early-close day, else
    16:00. None for any other ``session``, a non-trading day, or an unknown
    calendar / early-close reading (fail closed). A naive datetime is read as
    UTC. No network. Used as the ``not_before`` floor for extended-hours
    quotes (a quote printed before the session opened is stale).
    """
    if session not in ("pre", "post"):
        return None
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    from datetime import time as _time

    day = now_utc.astimezone(_ET).date()
    if is_nyse_trading_day(day) is not True:
        return None
    if session == "pre":
        start_hm, end_hm = _PRE_OPEN_HM, _RTH_OPEN_HM
    else:
        early = nyse_early_close(day)
        if early is None:
            return None
        start_hm = _EARLY_CLOSE_HM if early else _RTH_CLOSE_HM
        end_hm = (start_hm[0] + _POST_WINDOW_HOURS, start_hm[1])
    start = datetime.combine(day, _time(*start_hm), tzinfo=_ET)
    end = datetime.combine(day, _time(*end_hm), tzinfo=_ET)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


#: Labels :func:`classify_paper_session` returns besides None.
SESSION_LABELS: Tuple[str, ...] = ("pre", "regular", "post", "closed")


def classify_paper_session(ts: Any) -> Optional[str]:
    """Which paper session a PAST timestamp fell in, for display labels.

    Returns ``"pre"``, ``"regular"`` or ``"post"`` (the :func:`paper_session`
    windows), ``"closed"`` when the calendar is known and the instant is in no
    session (overnight, weekend, holiday, a manual trade at 21:00 ET), or None
    when it cannot be told: no or unparseable timestamp, or an unavailable
    NYSE / early-close calendar (never guessed as regular).

    ``ts`` is an aware or naive (= UTC) datetime, a pandas Timestamp or an ISO
    8601 string. The regular-session reading is :func:`offline_us_market_open`
    (no network, so it is safe per row on a read path); :func:`paper_session`
    then applies the half-day close. This labels when an order or trade was
    stamped; it is not the session an intent declared (PR-2 of extended-hours
    paper trading adds that).
    """
    when: Optional[datetime] = None
    if isinstance(ts, datetime):
        when = ts
    elif hasattr(ts, "to_pydatetime"):
        try:
            when = ts.to_pydatetime()
        except Exception:  # noqa: BLE001 -- NaT and friends: unknown
            when = None
    elif isinstance(ts, str) and ts.strip():
        try:
            when = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        except ValueError:
            when = None
    if not isinstance(when, datetime):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    try:
        label = paper_session(when, regular_open=offline_us_market_open(when))
        if label is not None:
            return label
        day = when.astimezone(_ET).date()
        trading = is_nyse_trading_day(day)
        if trading is None:
            return None
        if trading is False:
            return "closed"
        # A trading day outside every window: closed only when the half-day
        # reading is known (paper_session gives no "post" without it).
        return "closed" if nyse_early_close(day) is not None else None
    except Exception:  # noqa: BLE001 -- a display label never raises
        logger.debug("classify_paper_session failed for %r", ts, exc_info=True)
        return None
