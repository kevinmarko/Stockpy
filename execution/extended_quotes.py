"""Extended-hours (pre/post-market) bid/ask quotes from FMP ``/aftermarket-quote``.

One :class:`ExtendedQuoteBook` is built per cycle and shared by the paper
broker, the main pipeline, the sleeves and the shadow ledger, so each symbol is
fetched once per cycle when the fetch succeeds (plus refreshes of a quote that
aged out, below). A quote that is missing, stale,
crossed, non-finite, without displayed size or too wide is returned as
``(None, reason)`` and never replaced: this module never falls back to
``/quote`` or the dashboard price (CONSTRAINT #4: a missing value is an
explicit reason, not a guess).

Memo and freshness: the book memoizes the parsed quote (or the payload's
static verdict: no quote, bad prices, no timestamp), never a final freshness
verdict. Every :meth:`ExtendedQuoteBook.get` / :meth:`~ExtendedQuoteBook.peek`
re-checks the quote's age against the book's clock, so a quote that was fresh
when fetched and has since aged past ``PAPER_EXT_MAX_QUOTE_AGE_SECONDS`` is
``ext_stale_quote``. When that happens to a quote that was usable at fetch time
and the age is the ONLY problem (not the session floor, the spread or a static
reason), :meth:`~ExtendedQuoteBook.get` refetches it under the symbol's lock
(concurrent callers share one refetch) and re-evaluates; still stale ->
``ext_stale_quote``. Refetch rules: the unbounded ``get`` path makes at most
``max_refetches`` per symbol per book (default 1, separate from
``max_fetch_attempts``); refetches inside a deadline-bounded ``prefetch`` do not
count against that cap (the deadline paces them, so a later consumer's prefetch
can refresh a symbol again). Either path skips a refetch when the symbol's last
fetch is under ``min(60 s, max_age / 2)`` old, or when the quote's own age at
its last fetch was already over ``max_age / 2`` (an illiquid name returns the
same print). ``cycle_budget_seconds`` gives the book one absolute monotonic
cycle deadline shared by every prefetch (:func:`prefetch_deadline_seconds`).
``not_before`` (the session start, from
``shared.market_hours.paper_session_window``) rejects a quote printed before
the current session opened, e.g. last night's after-hours print served at
04:01 ET.

Book reasons:

* ``ext_no_quote``: the payload is empty/absent, or a bid/ask size is exactly
  0 (no displayed liquidity on that side rejects the whole quote: the
  conservative reading). Thin names having no quote pre-market is normal.
* ``ext_fetch_failed``: the fetch raised (a timeout, an HTTP failure, anything
  but the instant skip below). Not memoized: a later ``get`` retries, at most
  ``max_fetch_attempts`` times per symbol per book.
* ``ext_fmp_unavailable``: the FMP client skipped the request with zero network
  (``data.fmp_client.FMPRequestSkipped``: no API key, open cooldown, endpoint
  or value out of plan). Instant, so it does NOT consume ``max_fetch_attempts``
  (a later ``get`` asks the client again). Not memoized.
* ``ext_stale_quote``: no/unparseable timestamp, older than the age limit, or
  printed before ``not_before``.
* ``ext_bad_quote``: non-finite / non-positive / crossed prices, a negative or
  non-finite displayed size, a malformed payload, or a timestamp more than
  60 s in the future.
* ``ext_spread_too_wide``: spread over the mid above ``PAPER_EXT_MAX_SPREAD_BPS``
  (an exit, ``exit=True`` on :meth:`~ExtendedQuoteBook.get` /
  :meth:`~ExtendedQuoteBook.peek`: above ``PAPER_EXT_EXIT_MAX_SPREAD_BPS``,
  never below the entry cap). An exit still fills at the real bid; only the
  widest spread it may cross differs. The age limit is the same for both.

Stop check (detection only): :meth:`~ExtendedQuoteBook.peek_stop_check` reads
the memo under looser rules (``PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS``,
``PAPER_EXT_STOP_CHECK_MAX_SPREAD_BPS``; never tighter than the fill rules,
and still floored at the session start) so an ATR stop on a thin name whose
quote stands unchanged for half an hour can be judged as triggered. Its bid
never prices a fill: a triggered stop is sent only with a fill-usable bid
from :func:`fresh_exit_limit`, else it is not sent and re-checked next cycle.
* ``ext_prefetch_deadline``: :meth:`~ExtendedQuoteBook.prefetch` ran out of
  time before reaching the symbol, or timed out waiting for another caller's
  in-flight fetch of it (not memoized; a later ``get`` fetches it).
* ``ext_not_fetched``: :meth:`~ExtendedQuoteBook.peek` of a symbol the book
  has never tried.

S3 quote-outage rule (PR-2): count ``ext_fetch_failed`` and
``ext_fmp_unavailable`` (the vendor did not serve us). Do NOT count
``ext_stale_quote``, ``ext_no_quote`` or ``ext_spread_too_wide``: those are a
served answer about a thin or quiet name, not an outage.

Broker reasons: :class:`execution.fmp_paper_broker.FMPPaperBroker` rejects an
extended-hours order with ``OrderResult.quote_context["reject_reason"]`` set to
one of the book reasons above or one of
``EXT_UNKNOWN_SESSION``, ``EXT_MULTI_LEG``, ``EXT_NOT_LIMIT``, ``EXT_NO_BOOK``,
``EXT_CLOCK_FAILED``, ``EXT_WRONG_SESSION``, ``EXT_WINDOW_UNKNOWN``,
``EXT_NOT_MARKETABLE``, ``EXT_INSUFFICIENT_FUNDS`` (defined here so callers
match on one vocabulary). A post-fetch wall-clock reading past the session end
is ``EXT_WRONG_SESSION``; a quote object with a non-finite / non-positive /
crossed bid or ask is ``EXT_BAD_QUOTE``; a book that raises is
``EXT_FETCH_FAILED``.

Dependency-light: ``settings`` and ``data.fmp_client`` are imported lazily.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

logger = logging.getLogger(__name__)

EXT_NO_QUOTE = "ext_no_quote"
EXT_STALE_QUOTE = "ext_stale_quote"
EXT_SPREAD_TOO_WIDE = "ext_spread_too_wide"
EXT_BAD_QUOTE = "ext_bad_quote"
EXT_FETCH_FAILED = "ext_fetch_failed"
EXT_PREFETCH_DEADLINE = "ext_prefetch_deadline"
EXT_NOT_FETCHED = "ext_not_fetched"
EXT_FMP_UNAVAILABLE = "ext_fmp_unavailable"
EXT_GET_TIMEOUT = "ext_get_timeout"

# Broker-side extended-hours reject codes (OrderResult.quote_context["reject_reason"]).
EXT_WRONG_SESSION = "ext_wrong_session"
EXT_NO_BOOK = "ext_no_book"
EXT_WINDOW_UNKNOWN = "ext_window_unknown"
EXT_NOT_MARKETABLE = "ext_not_marketable"
EXT_NOT_LIMIT = "ext_not_limit"
EXT_UNKNOWN_SESSION = "ext_unknown_session"
EXT_CLOCK_FAILED = "ext_clock_failed"
EXT_MULTI_LEG = "ext_multi_leg"
EXT_INSUFFICIENT_FUNDS = "ext_insufficient_funds"
#: The paper store refused the fill on ledger grounds (a sleeve entry on the
#: main account after the paper-sleeves switch, or a wrong-ledger id).
EXT_LEDGER_REFUSED = "ext_ledger_refused"
#: A paper sleeve re-read the clock right before an order and the cycle's
#: session was over (e.g. a run that began at 15:59:58 reaching 16:00).
EXT_SESSION_ENDED = "ext_session_ended"

_MS_THRESHOLD = 1e11
_FUTURE_TOLERANCE_SECONDS = 60.0
#: A refetch is skipped when the symbol's last fetch is younger than this
#: (capped at half the max quote age): the vendor would return the same print.
_REFETCH_MIN_INTERVAL_SECONDS = 60.0


@dataclass(frozen=True)
class ExtQuote:
    symbol: str
    bid: float
    ask: float
    bid_size: Optional[float]
    ask_size: Optional[float]
    ts: datetime  # timezone-aware UTC

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread_bps(self) -> float:
        return (self.ask - self.bid) / self.mid * 1e4


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


_SIZE_UNKNOWN = object()
_SIZE_BAD = object()


def _parse_size(value: Any) -> Any:
    """A displayed size: a finite float >= 0, ``_SIZE_UNKNOWN`` (absent or not
    a number, allowed), or ``_SIZE_BAD`` (a number that is negative, NaN or
    infinite)."""
    if value is None or isinstance(value, bool):
        return _SIZE_UNKNOWN
    try:
        f = float(value)
    except (TypeError, ValueError):
        return _SIZE_UNKNOWN
    if not math.isfinite(f) or f < 0:
        return _SIZE_BAD
    return f


def _parse_ts(raw: Any) -> Optional[datetime]:
    f = _finite(raw)
    if f is None or f <= 0:
        return None
    seconds = f / 1000.0 if f > _MS_THRESHOLD else f
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _positive_finite(name: str, value: Any) -> float:
    f = _finite(value)
    if f is None or f <= 0:
        raise ValueError(f"{name} must be a finite number > 0 (got {value!r}); it cannot be disabled")
    return f


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _parse_static(
    payload: Any, symbol: Optional[str]
) -> Tuple[Optional[ExtQuote], Optional[str]]:
    """The time-independent part of the verdict: an :class:`ExtQuote` whose
    prices, sizes and timestamp parse, or ``(None, reason)``."""
    row: Any = payload
    if isinstance(payload, (list, tuple)):
        row = payload[0] if payload else None
    if not isinstance(row, dict) or not row:
        return None, EXT_NO_QUOTE

    bid = _finite(row.get("bidPrice"))
    ask = _finite(row.get("askPrice"))
    if bid is None or ask is None or bid <= 0 or ask <= 0 or bid > ask:
        return None, EXT_BAD_QUOTE

    # A negative / non-finite size is a broken quote. A displayed size of
    # exactly 0 on EITHER side is no liquidity there and rejects the whole
    # quote (conservative). An absent or non-numeric size is unknown, which
    # stays allowed.
    sizes = [_parse_size(row.get(key)) for key in ("bidSize", "askSize")]
    if any(sz is _SIZE_BAD for sz in sizes):
        return None, EXT_BAD_QUOTE
    if any(isinstance(sz, float) and sz == 0 for sz in sizes):
        return None, EXT_NO_QUOTE
    bid_size, ask_size = (sz if isinstance(sz, float) else None for sz in sizes)

    ts = _parse_ts(row.get("timestamp"))
    if ts is None:
        return None, EXT_STALE_QUOTE  # unknown age is not fresh

    sym = str(symbol if symbol is not None else row.get("symbol") or "").strip().upper()
    return (
        ExtQuote(
            symbol=sym,
            bid=bid,
            ask=ask,
            bid_size=bid_size,
            ask_size=ask_size,
            ts=ts,
        ),
        None,
    )


def _verdict(
    quote: ExtQuote,
    *,
    now_utc: datetime,
    max_age_seconds: float,
    max_spread_bps: float,
    not_before: Optional[datetime],
    check_age: bool = True,
) -> Tuple[Optional[ExtQuote], Optional[str]]:
    """The time-dependent part: age, session floor, then spread.
    ``check_age=False`` skips only the too-old check (used to tell an
    age-only staleness from the others)."""
    age = (_as_utc(now_utc) - quote.ts).total_seconds()
    if age < -_FUTURE_TOLERANCE_SECONDS:
        return None, EXT_BAD_QUOTE
    if check_age and age > max_age_seconds:
        return None, EXT_STALE_QUOTE
    if not_before is not None and quote.ts < _as_utc(not_before):
        return None, EXT_STALE_QUOTE
    spread = quote.spread_bps
    if not math.isfinite(spread) or spread > max_spread_bps:
        return None, EXT_SPREAD_TOO_WIDE
    return quote, None


def parse_aftermarket_quote(
    payload: Any,
    *,
    now_utc: datetime,
    max_age_seconds: float,
    max_spread_bps: float,
    symbol: Optional[str] = None,
    not_before: Optional[datetime] = None,
) -> Tuple[Optional[ExtQuote], Optional[str]]:
    """Validate one ``/aftermarket-quote`` payload (list or dict).

    ``max_age_seconds`` must be a finite number > 0 (ValueError otherwise): the
    age check cannot be disabled.
    """
    max_age = _positive_finite("max_age_seconds", max_age_seconds)
    quote, reason = _parse_static(payload, symbol)
    if quote is None:
        return None, reason
    return _verdict(
        quote,
        now_utc=now_utc,
        max_age_seconds=max_age,
        max_spread_bps=float(max_spread_bps),
        not_before=not_before,
    )


def _default_fetch(symbol: str) -> Any:
    from data import fmp_client

    return fmp_client.aftermarket_quote(symbol)


def _default_clock() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class _Entry:
    """A memoized fetch outcome: a parsed quote, or a static reason.
    ``usable_at_fetch``: the verdict right after the fetch was usable."""

    quote: Optional[ExtQuote]
    reason: Optional[str]
    usable_at_fetch: bool = False
    #: The quote's own age (book clock) when it was fetched; None = no quote.
    age_at_fetch: Optional[float] = None


_LOCK_TIMEOUT = object()  # sentinel: prefetch gave up waiting for a symbol lock


def _setting_or(value: Any) -> Optional[float]:
    """A setting's value as a float, None when absent or unreadable."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _at_least(value: Any, floor: float) -> float:
    """``max(value, floor)`` for a finite positive ``value``; else ``floor``
    (an unreadable looser cap degrades to the tighter one: fail closed)."""
    v = _finite(value)
    if v is None or v <= 0:
        return float(floor)
    return max(v, float(floor))


def _is_fmp_skip(exc: BaseException) -> bool:
    """True for ``data.fmp_client.FMPRequestSkipped`` (zero-network skip)."""
    try:
        from data.fmp_client import FMPRequestSkipped
    except Exception:  # noqa: BLE001 - client unavailable: treat as a real failure
        return False
    return isinstance(exc, FMPRequestSkipped)


class ExtendedQuoteBook:
    """Per-cycle memo of extended-hours quotes, one FMP call per symbol (plus
    at most ``max_refetches`` refreshes of an aged-out quote).

    Thread-safe: ``self._lock`` guards the memo, attempt/refetch counts and
    stats, and each symbol has its own fetch lock (single-flight per symbol),
    so one hung fetch never blocks other symbols. All methods are synchronous
    (blocking I/O); async callers run them via ``asyncio.to_thread``.
    """

    def __init__(
        self,
        *,
        max_age_seconds: Optional[float] = None,
        max_spread_bps: Optional[float] = None,
        fetch: Optional[Callable[[str], Any]] = None,
        clock: Optional[Callable[[], datetime]] = None,
        max_fetch_attempts: int = 2,
        max_refetches: int = 1,
        monotonic: Optional[Callable[[], float]] = None,
        cycle_budget_seconds: Optional[float] = None,
        max_exit_spread_bps: Optional[float] = None,
        stop_check_max_age_seconds: Optional[float] = None,
        stop_check_max_spread_bps: Optional[float] = None,
    ) -> None:
        if None in (max_age_seconds, max_spread_bps, max_exit_spread_bps,
                    stop_check_max_age_seconds, stop_check_max_spread_bps):
            from settings import settings

            if max_age_seconds is None:
                max_age_seconds = float(settings.PAPER_EXT_MAX_QUOTE_AGE_SECONDS)
            if max_spread_bps is None:
                max_spread_bps = float(settings.PAPER_EXT_MAX_SPREAD_BPS)
            if max_exit_spread_bps is None:
                max_exit_spread_bps = _setting_or(getattr(settings, "PAPER_EXT_EXIT_MAX_SPREAD_BPS", None))
            if stop_check_max_age_seconds is None:
                stop_check_max_age_seconds = _setting_or(getattr(settings, "PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS", None))
            if stop_check_max_spread_bps is None:
                stop_check_max_spread_bps = _setting_or(getattr(settings, "PAPER_EXT_STOP_CHECK_MAX_SPREAD_BPS", None))
        self._max_age = _positive_finite("max_age_seconds", max_age_seconds)
        self._max_spread = float(max_spread_bps)
        # Looser caps are never tighter than the entry/fill caps; an unreadable
        # one (None / NaN / <= 0) falls back to the tighter cap (fail closed).
        self._max_exit_spread = _at_least(max_exit_spread_bps, self._max_spread)
        self._stop_check_age = _at_least(stop_check_max_age_seconds, self._max_age)
        self._stop_check_spread = _at_least(stop_check_max_spread_bps, self._max_exit_spread)
        if isinstance(max_fetch_attempts, bool) or not isinstance(max_fetch_attempts, int) or max_fetch_attempts < 1:
            raise ValueError(f"max_fetch_attempts must be an int >= 1 (got {max_fetch_attempts!r})")
        if isinstance(max_refetches, bool) or not isinstance(max_refetches, int) or max_refetches < 0:
            raise ValueError(f"max_refetches must be an int >= 0 (got {max_refetches!r})")
        self._max_attempts = max_fetch_attempts
        self._max_refetches = max_refetches
        self._fetch = fetch or _default_fetch
        self._clock = clock or _default_clock
        self._monotonic = monotonic or time.monotonic
        # One absolute monotonic deadline for every bounded prefetch of this
        # book (None = no cycle cap): see cycle_remaining_seconds().
        self._cycle_deadline: Optional[float] = None
        if cycle_budget_seconds is not None:
            budget = _positive_finite("cycle_budget_seconds", cycle_budget_seconds)
            self._cycle_deadline = self._monotonic() + budget
        self._lock = threading.Lock()  # guards everything below
        self._memo: Dict[str, _Entry] = {}
        self._attempts: Dict[str, int] = {}  # failed fetches per symbol
        self._refetches: Dict[str, int] = {}  # age-out refreshes per symbol (stats)
        # Refreshes made on the unbounded get() path: the only ones the
        # max_refetches cap counts (a deadline-bounded prefetch's refetches
        # are paced by the deadline and the min-interval rule instead).
        self._cap_refetches: Dict[str, int] = {}
        self._last_try_at: Dict[str, datetime] = {}  # book clock, any fetch outcome
        self._last_failure: Dict[str, str] = {}  # un-memoized symbols: why the last fetch failed
        self._deadline_skipped: set = set()
        self._forced: set = set()  # symbols given their one forced refresh
        self._symbol_locks: Dict[str, threading.Lock] = {}
        # Symbols whose WAITED get (wait_seconds) timed out this cycle, with
        # the worker thread still finishing that fetch. A later waited get
        # never waits on the same symbol again: see _get_entry.
        self._wait_timed_out: Dict[str, threading.Thread] = {}
        self._fetches = 0
        self._reasons: Dict[str, int] = {}

    def cycle_remaining_seconds(self) -> Optional[float]:
        """Seconds left of the cycle quote budget (>= 0), or None when the book
        has no cycle cap."""
        if self._cycle_deadline is None:
            return None
        return max(0.0, self._cycle_deadline - self._monotonic())

    @staticmethod
    def _key(symbol: Any) -> str:
        return str(symbol or "").strip().upper()

    def _symbol_lock(self, key: str) -> threading.Lock:
        with self._lock:
            lock = self._symbol_locks.get(key)
            if lock is None:
                lock = self._symbol_locks[key] = threading.Lock()
            return lock

    def _evaluate(
        self,
        entry: _Entry,
        not_before: Optional[datetime],
        now_utc: Optional[datetime] = None,
        check_age: bool = True,
        max_spread_bps: Optional[float] = None,
    ) -> Tuple[Optional[ExtQuote], Optional[str]]:
        if entry.quote is None:
            return None, entry.reason
        return _verdict(
            entry.quote,
            now_utc=self._clock() if now_utc is None else now_utc,
            max_age_seconds=self._max_age,
            max_spread_bps=self._max_spread if max_spread_bps is None else max_spread_bps,
            not_before=not_before,
            check_age=check_age,
        )

    def _evaluate_for_refetch(
        self, entry: _Entry, not_before: Optional[datetime]
    ) -> Tuple[Tuple[Optional[ExtQuote], Optional[str]], bool]:
        """``(verdict now, aged_out)``: ``aged_out`` is True iff the quote was
        usable at fetch time and the too-old check is the ONLY thing making it
        unusable now (one clock reading for both evaluations)."""
        now = self._clock()
        verdict = self._evaluate(entry, not_before, now)
        if verdict[0] is not None or verdict[1] != EXT_STALE_QUOTE or not entry.usable_at_fetch:
            return verdict, False
        # The exit cap: a quote an exit may use is refreshed when it ages out
        # too (an entry then re-judges the refreshed quote with its own cap).
        return verdict, self._evaluate(entry, not_before, now, check_age=False,
                                       max_spread_bps=self._max_exit_spread)[0] is not None

    def _record(self, reason: Optional[str]) -> None:
        # caller holds self._lock
        self._fetches += 1
        if reason is not None:
            self._reasons[reason] = self._reasons.get(reason, 0) + 1

    def _call_fetch(self, key: str) -> Tuple[Optional[Any], Optional[str]]:
        """``(payload, None)`` or ``(None, failure reason)``; never raises."""
        try:
            return self._fetch(key), None
        except Exception as exc:  # fail closed, never crash the cycle
            reason = EXT_FMP_UNAVAILABLE if _is_fmp_skip(exc) else EXT_FETCH_FAILED
            logger.warning("extended quote fetch for %s: %s (%s)", key, reason, type(exc).__name__)
            return None, reason

    def _store(
        self, key: str, payload: Any, not_before: Optional[datetime]
    ) -> Tuple[Optional[ExtQuote], Optional[str]]:
        """Parse ``payload``, memoize it and return its verdict now."""
        try:
            quote, reason = _parse_static(payload, key)
        except Exception as exc:  # noqa: BLE001 - malformed payload: fail closed
            logger.warning("extended quote parse failed for %s: %s", key, type(exc).__name__)
            quote, reason = None, EXT_BAD_QUOTE
        now = self._clock()
        verdict = self._evaluate(_Entry(quote, reason), not_before, now)
        age_at_fetch = None
        if quote is not None:
            age_at_fetch = (_as_utc(now) - quote.ts).total_seconds()
        # "Usable at fetch" (may it be refreshed once it ages out?) is judged
        # with the exit cap: a quote only an exit may use ages out too.
        usable = verdict[0] is not None or (
            verdict[1] == EXT_SPREAD_TOO_WIDE
            and self._evaluate(_Entry(quote, reason), not_before, now,
                               max_spread_bps=self._max_exit_spread)[0] is not None
        )
        entry = _Entry(quote, reason, usable_at_fetch=usable, age_at_fetch=age_at_fetch)
        with self._lock:
            self._memo[key] = entry
            self._deadline_skipped.discard(key)
            self._last_failure.pop(key, None)
            self._record(verdict[1])
        return verdict

    def _refetch_ok(self, key: str, entry: _Entry, bounded: bool) -> bool:
        """May an aged-out ``entry`` be refetched now?

        * unbounded ``get`` path only: fewer than ``max_refetches`` made;
        * the last fetch of the symbol is not younger than
          ``min(60 s, max_age / 2)`` (the vendor would return the same print);
        * the quote's own age at its last fetch was not already over
          ``max_age / 2`` (an illiquid name keeps returning the same print).
        """
        if not bounded:
            with self._lock:
                if self._cap_refetches.get(key, 0) >= self._max_refetches:
                    return False
        with self._lock:
            last_try = self._last_try_at.get(key)
        if last_try is not None:
            min_gap = min(_REFETCH_MIN_INTERVAL_SECONDS, self._max_age / 2.0)
            try:
                if (self._clock() - last_try).total_seconds() < min_gap:
                    return False
            except Exception:  # noqa: BLE001 - unknown gap: do not hammer the vendor
                return False
        if entry.age_at_fetch is not None and entry.age_at_fetch > self._max_age / 2.0:
            return False
        return True

    def _take_force(self, key: str) -> bool:
        """Claim ``key``'s one forced refresh in this book (False if used)."""
        with self._lock:
            if key in self._forced:
                return False
            self._forced.add(key)
            return True

    def _get_locked(
        self, key: str, not_before: Optional[datetime], bounded: bool = False,
        force: bool = False,
    ) -> Tuple[Optional[ExtQuote], Optional[str]]:
        """The fetch / refetch path. Caller holds the symbol lock. ``force``:
        an unusable memoized quote gets ONE refresh per symbol per book even
        where the refetch rules would refuse it (a stop judged on its
        stop-check bid: the vendor's current print, read right now)."""
        with self._lock:
            entry = self._memo.get(key)
            attempts = self._attempts.get(key, 0)
        if entry is not None:
            # Another caller may have fetched or refreshed it meanwhile.
            verdict, aged_out = self._evaluate_for_refetch(entry, not_before)
            forced = force and verdict[0] is None and self._take_force(key)
            if not forced and (not aged_out or not self._refetch_ok(key, entry, bounded)):
                return verdict
            payload, failure = self._call_fetch(key)
            # Counted once the refetch is done (the symbol lock is held
            # throughout), so callers arriving meanwhile see budget left, wait
            # on the lock and then read the refreshed memo. An instant
            # zero-network skip does not spend the budget.
            if failure != EXT_FMP_UNAVAILABLE:
                with self._lock:
                    self._refetches[key] = self._refetches.get(key, 0) + 1
                    if not bounded and not forced:
                        self._cap_refetches[key] = self._cap_refetches.get(key, 0) + 1
                    self._last_try_at[key] = self._clock()
            if failure is not None:
                # The aged-out memo stays; this call reports the vendor failure.
                with self._lock:
                    self._record(failure)
                return None, failure
            return self._store(key, payload, not_before)
        if attempts >= self._max_attempts:
            return None, EXT_FETCH_FAILED
        payload, failure = self._call_fetch(key)
        with self._lock:
            self._last_try_at[key] = self._clock()
        if failure is not None:
            with self._lock:
                if failure == EXT_FETCH_FAILED:  # an instant skip burns no attempt
                    self._attempts[key] = attempts + 1
                self._last_failure[key] = failure
                self._record(failure)
            return None, failure
        return self._store(key, payload, not_before)

    def _quick_verdict(
        self, key: str, not_before: Optional[datetime], bounded: bool,
        force: bool = False,
    ) -> Optional[Tuple[Optional[ExtQuote], Optional[str]]]:
        """The verdict when no network call is needed (a memoized quote that
        is fresh, or aged out with no refetch allowed), else None."""
        with self._lock:
            entry = self._memo.get(key)
            force_left = force and key not in self._forced
        if entry is None:
            return None
        verdict, aged_out = self._evaluate_for_refetch(entry, not_before)
        if force_left and verdict[0] is None and entry.quote is not None:
            return None
        if not aged_out or not self._refetch_ok(key, entry, bounded):
            return verdict
        return None

    def _get(
        self,
        key: str,
        not_before: Optional[datetime],
        lock_timeout: Optional[float] = None,
        bounded: bool = False,
        force: bool = False,
    ) -> Any:
        """:meth:`get` for a normalized ``key``; with ``lock_timeout`` it waits
        at most that long for the symbol lock and returns ``_LOCK_TIMEOUT``
        when it could not get it. ``bounded`` marks a deadline-bounded prefetch
        (its refetches do not count against ``max_refetches``)."""
        quick = self._quick_verdict(key, not_before, bounded, force)
        if quick is not None:
            return quick
        lock = self._symbol_lock(key)
        if lock_timeout is None:
            lock.acquire()
        elif not lock.acquire(timeout=max(0.0, float(lock_timeout))):
            return _LOCK_TIMEOUT
        try:
            return self._get_locked(key, not_before, bounded, force)
        finally:
            lock.release()

    def _exit_widen(
        self, key: str, verdict: Tuple[Optional[ExtQuote], Optional[str]],
        not_before: Optional[datetime],
    ) -> Tuple[Optional[ExtQuote], Optional[str]]:
        """An exit's verdict: the entry verdict, except that a quote rejected
        ONLY for its spread is re-judged (memo only, same clock rules) against
        the wider exit cap."""
        if verdict[0] is not None or verdict[1] != EXT_SPREAD_TOO_WIDE:
            return verdict
        if self._max_exit_spread <= self._max_spread:
            return verdict
        with self._lock:
            entry = self._memo.get(key)
        if entry is None or entry.quote is None:
            return verdict
        return _verdict(
            entry.quote, now_utc=self._clock(), max_age_seconds=self._max_age,
            max_spread_bps=self._max_exit_spread, not_before=not_before,
        )

    def peek_stop_check(
        self, symbol: str, *, not_before: Optional[datetime] = None
    ) -> Tuple[Optional[ExtQuote], Optional[str]]:
        """Memo only, DETECTION only: the memoized quote judged under the
        stop-check caps (``PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS`` /
        ``PAPER_EXT_STOP_CHECK_MAX_SPREAD_BPS``, never tighter than the fill
        caps; ``not_before`` still applies). Its bid may decide that an ATR
        stop has triggered; it never prices a fill. Never fetches."""
        key = self._key(symbol)
        if not key:
            return None, EXT_NO_QUOTE
        with self._lock:
            entry = self._memo.get(key)
        if entry is None:
            return self.peek(key, not_before=not_before)
        if entry.quote is None:
            return None, entry.reason
        return _verdict(
            entry.quote, now_utc=self._clock(), max_age_seconds=self._stop_check_age,
            max_spread_bps=self._stop_check_spread, not_before=not_before,
        )

    def peek_stop_exit(
        self, symbol: str, *, not_before: Optional[datetime] = None
    ) -> Tuple[Optional[ExtQuote], Optional[str]]:
        """Memo only: the quote a TRIGGERED ATR stop may fill against when it
        is too old for a normal fill (operator 2026-11-25, "Allow old-quote
        exits"; ``PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED``): the session's
        standing quote up to the stop-check age (``not_before`` applies),
        spread within the EXIT cap (not the looser stop-check spread: a stub
        bid never prices a fill). Never fetches."""
        key = self._key(symbol)
        if not key:
            return None, EXT_NO_QUOTE
        with self._lock:
            entry = self._memo.get(key)
        if entry is None:
            return self.peek(key, not_before=not_before)
        if entry.quote is None:
            return None, entry.reason
        return _verdict(
            entry.quote, now_utc=self._clock(), max_age_seconds=self._stop_check_age,
            max_spread_bps=self._max_exit_spread, not_before=not_before,
        )

    def get(
        self, symbol: str, *, not_before: Optional[datetime] = None,
        wait_seconds: Optional[float] = None, exit: bool = False,
        force_refresh: bool = False,
    ) -> Tuple[Optional[ExtQuote], Optional[str]]:
        """See :meth:`_get_entry`; ``exit=True`` (an order that reduces a
        held position) re-judges a quote rejected only for its spread against
        ``PAPER_EXT_EXIT_MAX_SPREAD_BPS`` (memo only, no extra fetch).
        ``force_refresh=True``: a memoized quote that is unusable gets one
        refresh per symbol per book even where the refetch rules refuse it
        (for a stop judged on its stop-check bid)."""
        verdict = self._get_entry(symbol, not_before=not_before, wait_seconds=wait_seconds,
                                  force=force_refresh)
        if not exit:
            return verdict
        return self._exit_widen(self._key(symbol), verdict, not_before)

    def _get_entry(
        self, symbol: str, *, not_before: Optional[datetime] = None,
        wait_seconds: Optional[float] = None, force: bool = False,
    ) -> Tuple[Optional[ExtQuote], Optional[str]]:
        """``(quote, None)`` when usable now, else ``(None, reason)``. Fetches
        a symbol not yet memoized (at most ``max_fetch_attempts`` failed tries;
        an instant ``ext_fmp_unavailable`` skip does not count) and refreshes
        an aged-out quote at most ``max_refetches`` times (this unbounded path
        only; see :meth:`_refetch_ok`). Synchronous.

        ``wait_seconds`` caps the wall-clock wait when the call needs the
        network: past it the call returns ``(None, "ext_get_timeout")`` and the
        fetch finishes in a daemon thread (it still memoizes). A call answered
        from the memo never waits.

        Once a waited get for a symbol has timed out, later waited gets for it
        (the main loop's next order, then each sleeve's) do not wait again in
        this book: while that fetch is still running they return
        ``ext_get_timeout`` at once, and after it finished they read the memo
        only (no new FMP call for the symbol this cycle). Unwaited gets and
        :meth:`prefetch` are unaffected."""
        key = self._key(symbol)
        if not key:
            return None, EXT_NO_QUOTE
        if wait_seconds is None:
            return self._get(key, not_before, force=force)
        with self._lock:
            hung = self._wait_timed_out.get(key)
        if hung is not None:
            if hung.is_alive():
                logger.debug("extended quote get for %s: earlier fetch still running", key)
                return None, EXT_GET_TIMEOUT
            return self._peek_entry(key, not_before=not_before)
        wait = _finite(wait_seconds)
        wait = 0.0 if wait is None or wait < 0 else wait
        quick = self._quick_verdict(key, not_before, False, force)
        if quick is not None:
            return quick
        box: Dict[str, Any] = {}

        def _run() -> None:
            try:
                box["result"] = self._get(key, not_before, force=force)
            except BaseException as exc:  # noqa: BLE001 - re-raised to the caller
                box["error"] = exc

        worker = threading.Thread(target=_run, name=f"extquote-get-{key}", daemon=True)
        worker.start()
        worker.join(wait)
        if worker.is_alive():
            logger.warning("extended quote get for %s exceeded %.1fs", key, wait)
            with self._lock:
                self._wait_timed_out[key] = worker
            return None, EXT_GET_TIMEOUT
        if "error" in box:
            raise box["error"]
        return box["result"]

    def peek(
        self, symbol: str, *, not_before: Optional[datetime] = None, exit: bool = False,
    ) -> Tuple[Optional[ExtQuote], Optional[str]]:
        """Memo-only :meth:`get` (``exit`` as there)."""
        verdict = self._peek_entry(symbol, not_before=not_before)
        if not exit:
            return verdict
        return self._exit_widen(self._key(symbol), verdict, not_before)

    def _peek_entry(
        self, symbol: str, *, not_before: Optional[datetime] = None
    ) -> Tuple[Optional[ExtQuote], Optional[str]]:
        """Like :meth:`get` but memo-only: never fetches or refetches. A symbol
        never tried is ``ext_not_fetched``; one skipped by a prefetch deadline
        is ``ext_prefetch_deadline``; one whose fetches all failed so far is the
        last failure (``ext_fetch_failed`` / ``ext_fmp_unavailable``)."""
        key = self._key(symbol)
        if not key:
            return None, EXT_NO_QUOTE
        with self._lock:
            entry = self._memo.get(key)
            failure = self._last_failure.get(key)
            skipped = key in self._deadline_skipped
        if entry is not None:
            return self._evaluate(entry, not_before)
        if failure is not None:
            return None, failure
        if skipped:
            return None, EXT_PREFETCH_DEADLINE
        return None, EXT_NOT_FETCHED

    def prefetch(
        self,
        symbols: Iterable[str],
        *,
        deadline_seconds: float,
        not_before: Optional[datetime] = None,
        may_continue: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Optional[str]]:
        """Fetch ``symbols`` serially until ``deadline_seconds`` (monotonic)
        have passed. Returns ``{SYMBOL: reason}`` (None = usable now), each
        evaluated against ``not_before``. A symbol not reached in time, or whose
        lock (another caller's in-flight fetch) is not free before the
        deadline, is ``ext_prefetch_deadline`` (not memoized). Symbols are
        fetched in the given order (callers put the most important first).

        ``may_continue`` (e.g. the cycle's ``should_persist``) is checked
        before each symbol; once it returns False (or raises) no further FMP
        call is made and the rest are ``ext_prefetch_deadline`` (an abandoned
        cycle stops fetching).

        Synchronous and blocking: PR-2's async caller runs it via
        ``asyncio.to_thread``. The deadline is checked before each fetch and
        bounds the wait for a symbol lock, but a fetch already in flight is
        never interrupted, so the call can overrun the deadline by one fetch,
        including the FMP client's own timeout and retry backoff."""
        budget = _finite(deadline_seconds)
        if budget is None or budget < 0:
            raise ValueError(f"deadline_seconds must be a finite number >= 0 (got {deadline_seconds!r})")
        cycle_left = self.cycle_remaining_seconds()
        if cycle_left is not None:
            budget = min(budget, cycle_left)  # never past the cycle quote budget
        start = self._monotonic()
        out: Dict[str, Optional[str]] = {}
        stopped = False
        for raw in symbols:
            key = self._key(raw)
            if not key or key in out:
                continue
            if not stopped and may_continue is not None:
                try:
                    stopped = not bool(may_continue())
                except Exception:  # noqa: BLE001 - unknown: stop fetching (fail closed)
                    stopped = True
            remaining = 0.0 if stopped else budget - (self._monotonic() - start)
            result = _LOCK_TIMEOUT
            if remaining > 0:
                result = self._get(key, not_before, lock_timeout=remaining, bounded=True)
            if result is _LOCK_TIMEOUT:
                with self._lock:
                    memoized = key in self._memo
                    if not memoized:
                        self._deadline_skipped.add(key)
                if memoized and remaining > 0:
                    # Timed out waiting for another caller's refresh of it.
                    out[key] = EXT_PREFETCH_DEADLINE
                else:
                    out[key] = (
                        self.peek(key, not_before=not_before)[1] if memoized else EXT_PREFETCH_DEADLINE
                    )
                continue
            out[key] = result[1]
        return out

    def reasons(self, *, not_before: Optional[datetime] = None) -> Dict[str, Optional[str]]:
        """``{SYMBOL: reason}`` for every symbol the book has tried or skipped,
        evaluated now against ``not_before`` (None = usable now). Never fetches."""
        with self._lock:
            keys = (
                set(self._memo) | set(self._attempts) | set(self._last_failure)
                | set(self._deadline_skipped)
            )
        return {k: self.peek(k, not_before=not_before)[1] for k in sorted(keys)}

    def buy_price(self, symbol: str, *, not_before: Optional[datetime] = None) -> Tuple[Optional[float], Optional[str]]:
        q, reason = self.get(symbol, not_before=not_before)
        return (q.ask, None) if q is not None else (None, reason)

    def sell_price(self, symbol: str, *, not_before: Optional[datetime] = None) -> Tuple[Optional[float], Optional[str]]:
        q, reason = self.get(symbol, not_before=not_before)
        return (q.bid, None) if q is not None else (None, reason)

    @staticmethod
    def limit_price(side: str, price: Optional[float], buffer_bps: float) -> Optional[float]:
        p = _finite(price)
        b = _finite(buffer_bps)
        if p is None or b is None:
            return None
        if str(side).strip().upper() == "SELL":
            out = p * (1.0 - b / 1e4)
        else:
            out = p * (1.0 + b / 1e4)
        return out if math.isfinite(out) else None

    def stats(self) -> Dict[str, Any]:
        """``fetches`` = fetch calls made; ``refetches`` = age-out refreshes
        among them (attempted); ``reasons`` = their non-usable outcomes at
        fetch time (fetch failures included); ``symbols`` = symbols memoized."""
        with self._lock:
            return {"fetches": self._fetches, "refetches": sum(self._refetches.values()),
                    "symbols": len(self._memo), "reasons": dict(self._reasons)}


# ---------------------------------------------------------------------------
# PR-2 wiring helpers (shared by main_pipeline, every sleeve and the shadow)
# ---------------------------------------------------------------------------

EXTENDED_SESSIONS = ("pre", "post")

#: Book reasons that mean the vendor did not serve us (S3 quote-outage rule).
#: ``ext_stale_quote`` / ``ext_no_quote`` / ``ext_spread_too_wide`` are a
#: served answer about a thin or quiet name, not an outage.
EXT_OUTAGE_REASONS = frozenset({EXT_FETCH_FAILED, EXT_FMP_UNAVAILABLE})

#: Per-symbol reasons a paper caller records as a skip (book reasons plus the
#: broker's "quote moved past the limit"). Every other broker extended reject
#: (wrong session, no book, clock, window, funds) is a cycle-level failure and
#: keeps the caller's generic reject reason.
EXT_SYMBOL_REASONS = frozenset({
    EXT_NO_QUOTE, EXT_STALE_QUOTE, EXT_SPREAD_TOO_WIDE, EXT_BAD_QUOTE,
    EXT_FETCH_FAILED, EXT_FMP_UNAVAILABLE, EXT_PREFETCH_DEADLINE, EXT_NOT_FETCHED,
    EXT_GET_TIMEOUT, EXT_NOT_MARKETABLE,
})

#: ``context_extras`` key of the cycle's one shared book (pipeline/production_steps.py).
CTX_BOOK_KEY = "ext_quote_book"


def is_extended(session: Any) -> bool:
    return session in EXTENDED_SESSIONS


def resolve_paper_session(
    now_utc: datetime, market_open: Optional[Callable[[datetime], bool]] = None,
) -> Optional[str]:
    """``shared.market_hours.paper_session(now_utc)`` with the regular-session
    reading from ``market_open(now_utc)`` when given (the broker step's one
    clock reading, or a test's), else read live. A raise is the caller's to
    handle (they fail closed: no session = no trading)."""
    from shared.market_hours import paper_session

    regular = None if market_open is None else bool(market_open(now_utc))
    return paper_session(now_utc, regular_open=regular)


def paper_session_or_regular(
    now_utc: datetime, market_open: Optional[Callable[[datetime], bool]] = None,
    *, label: str = "paper",
) -> Optional[str]:
    """:func:`resolve_paper_session`, but a raise (the extended clock or the
    market-hours read failed) falls back to the regular reading: ``"regular"``
    when the market is open, else None (closed). Same rule as the main
    pipeline and the broker step; never raises, never opens an extended
    session on an unknown clock. Blocking (may call FMP market hours)."""
    try:
        return resolve_paper_session(now_utc, market_open)
    except Exception as exc:  # noqa: BLE001 - the regular reading decides
        try:
            if market_open is not None:
                is_open = bool(market_open(now_utc))
            else:
                from shared.market_hours import is_us_market_open_now

                is_open = bool(is_us_market_open_now(now_utc))
        except Exception:  # noqa: BLE001 - unknown: closed
            is_open = False
        session = "regular" if is_open else None
        logger.warning("%s: paper session clock unavailable (%s); using the regular-hours "
                       "reading (%s)", label, exc, session or "closed")
        return session


def session_not_before(now_utc: datetime, session: Any) -> Optional[datetime]:
    """The ``not_before`` floor for ``session``'s quotes (its window start);
    None for a regular session or an unknown window."""
    if not is_extended(session):
        return None
    from shared.market_hours import paper_session_window

    window = paper_session_window(now_utc, session)
    return window[0] if window else None


def ext_limit_price(side: str, touch: Optional[float], *, exit: bool = False) -> Optional[float]:
    """The LIMIT an extended-hours paper order carries: ask x (1 + buffer)
    for a BUY, bid x (1 - buffer) for a SELL (``PAPER_EXT_LIMIT_BUFFER_BPS``;
    a risk-reducing exit, ``exit=True``, uses the wider
    ``PAPER_EXT_EXIT_LIMIT_BUFFER_BPS`` so a falling bid between quote and
    fill still fills). The broker still fills at the touch; the limit only
    bounds it."""
    from settings import settings

    key = "PAPER_EXT_EXIT_LIMIT_BUFFER_BPS" if exit else "PAPER_EXT_LIMIT_BUFFER_BPS"
    default = 50.0 if exit else 10.0
    return ExtendedQuoteBook.limit_price(side, touch, float(getattr(settings, key, default)))


#: Wall-clock caps on the blocking ``book.get`` right before a fresh exit and
#: inside the paper broker's per-fill quote read.
FRESH_EXIT_WAIT_SECONDS = 20.0
FILL_QUOTE_WAIT_SECONDS = 30.0


def call_with_exit(fn: Callable[..., Any], symbol: str, **kwargs: Any) -> Any:
    """``fn(symbol, exit=True, **kwargs)``, or without ``exit`` for a quote
    source that does not take it (a test double, the shadow's main-quote view):
    such a source keeps its own single verdict."""
    if _takes_exit(fn):
        return fn(symbol, exit=True, **kwargs)
    return fn(symbol, **kwargs)


def _takes_exit(fn: Callable[..., Any], name: str = "exit") -> bool:
    """Whether ``fn`` accepts the keyword ``name`` (or ``**kwargs``)."""
    import inspect

    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == name or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def fresh_exit_limit(
    book: Any, symbol: str, *, not_before: Optional[datetime], side: str = "SELL",
    wait_seconds: Optional[float] = FRESH_EXIT_WAIT_SECONDS, force_refresh: bool = False,
    old_quote_ok: bool = False,
) -> Tuple[Optional[float], Optional[float], Optional[str]]:
    """``(limit, touch, reason)`` for a risk-reducing extended-hours order,
    from a FRESH ``book.get`` taken right before submission (refetches a
    quote that aged out since the prefetch): limit = bid x
    (1 - PAPER_EXT_EXIT_LIMIT_BUFFER_BPS) for a SELL (ask x (1 + it) for a BUY
    that covers a short). The get waits at most ``wait_seconds``; on a timeout
    the exit falls back to the book's memoized quote when that is still within
    the age limit (``book.peek``), else returns the book's reason: no usable
    quote -> ``(None, None, reason)``, the exit is not sent this cycle (never a
    guessed price). ``force_refresh=True`` (a stop judged on its stop-check
    bid): when the memoized quote is unusable, the book refreshes it once
    (``ExtendedQuoteBook.get(force_refresh=True)``), so the vendor's current
    print is read even where the normal refetch rules would refuse.
    ``old_quote_ok=True`` (a triggered ATR stop, with
    ``PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED``): when no quote is fill-usable
    after that, the session's standing quote from
    ``ExtendedQuoteBook.peek_stop_exit`` (older, exit spread cap) prices it.
    Synchronous (one symbol; run it off the event loop)."""
    try:
        quote, why = call_with_exit(book.get, symbol, not_before=not_before, wait_seconds=wait_seconds)
        if (force_refresh and quote is None and why != EXT_GET_TIMEOUT
                and _takes_exit(book.get, "force_refresh")):
            quote, why = call_with_exit(book.get, symbol, not_before=not_before,
                                        wait_seconds=wait_seconds, force_refresh=True)
        if quote is None and why == EXT_GET_TIMEOUT:
            peeked, peek_why = call_with_exit(book.peek, symbol, not_before=not_before)
            if peeked is not None:
                quote, why = peeked, None
            else:
                why = peek_why if peek_why not in (None, EXT_NOT_FETCHED) else EXT_GET_TIMEOUT
        if quote is None and old_quote_ok and hasattr(book, "peek_stop_exit"):
            # Whatever the refresh's outcome (stale, too wide, a failed or
            # throttled fetch, or the symbol's one forced refresh already
            # spent by an earlier caller): the memo alone decides, so live and
            # every rule-arm sleeve get the same answer in one cycle.
            old, old_why = book.peek_stop_exit(symbol, not_before=not_before)
            if old is not None:
                quote, why = old, None
    except Exception as exc:  # noqa: BLE001 - fail closed for this order
        logger.warning("extended exit quote for %s failed: %s", symbol, type(exc).__name__)
        return None, None, EXT_FETCH_FAILED
    if quote is None:
        return None, None, why or EXT_NO_QUOTE
    touch = quote.bid if str(side).strip().upper() == "SELL" else quote.ask
    return ext_limit_price(side, touch, exit=True), touch, None


def prefetch_deadline_seconds(book: Any = None) -> float:
    """Wall-clock budget for one prefetch: a quarter of the step timeout, at
    most 120 s (about 460 symbols at the measured 0.26 s per call), capped by
    the ``book``'s remaining cycle quote budget when it has one (floored at
    0.0: an exhausted cycle budget means no further FMP quote call)."""
    from settings import settings

    step = _finite(getattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 1800)) or 1800.0
    per_consumer = max(1.0, min(120.0, 0.25 * step))
    left = None
    if book is not None:
        try:
            left = _finite(book.cycle_remaining_seconds())
        except Exception:  # noqa: BLE001 - a book without a cycle budget
            left = None
    if left is None:
        return per_consumer
    return max(0.0, min(per_consumer, left))


def prefetch_then_peek(
    book: Any, symbols: Iterable[str], *, not_before: Optional[datetime],
    may_continue: Optional[Callable[[], bool]] = None,
) -> Dict[str, Tuple[Optional[ExtQuote], Optional[str]]]:
    """One bounded :meth:`ExtendedQuoteBook.prefetch` of ``symbols`` (in
    order, ``prefetch_deadline_seconds``), then each symbol's memo-only
    verdict (``peek``): no FMP call after the deadline. Synchronous (run it
    off the event loop)."""
    order: list = []
    for raw in symbols:
        k = str(raw or "").strip().upper()
        if k and k not in order:
            order.append(k)
    if order:
        book.prefetch(order, deadline_seconds=prefetch_deadline_seconds(book),
                      not_before=not_before, may_continue=may_continue)
    return {k: book.peek(k, not_before=not_before) for k in order}


def ext_reject_reason(result: Any) -> Optional[str]:
    """The per-symbol extended-hours reason of a broker result
    (``OrderResult.quote_context["reject_reason"]`` in
    :data:`EXT_SYMBOL_REASONS`), else None."""
    qc = getattr(result, "quote_context", None)
    if not isinstance(qc, dict):
        return None
    why = qc.get("reject_reason")
    return why if why in EXT_SYMBOL_REASONS else None


def quote_summary(quote: Optional[ExtQuote]) -> Optional[Dict[str, Any]]:
    """JSON-safe summary of a quote (decision context, report rows)."""
    if quote is None:
        return None
    return {
        "bid": quote.bid, "ask": quote.ask, "bid_size": quote.bid_size,
        "ask_size": quote.ask_size, "quote_ts": quote.ts.isoformat(),
        "spread_bps": round(quote.spread_bps, 3),
    }


def ext_price_rows(
    rows: Any, book: Any, symbols: Iterable[str], *, not_before: Optional[datetime],
    peek: bool = True, exit: bool = False, stop_check: bool = False,
) -> Tuple[Dict[str, Any], Dict[str, Optional[str]]]:
    """``(rows', reasons)``: a copy of ``{SYMBOL: row}`` where each of
    ``symbols`` (held names: exits and stops) has ``Price`` replaced by the
    book's BID (the price a sell gets in an extended session), and the
    dashboard price kept as ``Price_Regular_Close``. A symbol with no usable
    bid gets ``Price`` NaN, so a stop on it is not evaluated and a signal exit
    has no price (never the stale close; CONSTRAINT #4). ``reasons`` maps each
    symbol to its book reason (None = usable). ``peek`` (the default) reads
    the memo only, so it runs after the caller's bounded ``prefetch`` and
    never makes an FMP call of its own; ``peek=False`` uses ``book.get``
    (may fetch: synchronous, run it off the event loop).

    ``exit=True`` (the held names are priced for SELLs) judges the bid with
    the exit spread cap (:meth:`ExtendedQuoteBook.get`). ``stop_check=True``
    also sets ``Price_Stop_Check``: the bid that may decide an ATR stop
    (``Price`` when usable, else the memo's stop-check bid from
    :meth:`ExtendedQuoteBook.peek_stop_check`, else NaN). Detection only:
    ``Price`` stays the only price an order may use."""
    out: Dict[str, Any] = {str(k).strip().upper(): v for k, v in dict(rows or {}).items()}
    reasons: Dict[str, Optional[str]] = {}
    for raw in symbols:
        sym = str(raw or "").strip().upper()
        if not sym or sym in reasons:
            continue
        fn = book.peek if peek else book.get
        try:
            if exit:
                quote, why = call_with_exit(fn, sym, not_before=not_before)
            else:
                quote, why = fn(sym, not_before=not_before)
        except Exception as exc:  # noqa: BLE001 - fail closed for this symbol
            logger.warning("extended quote for %s failed: %s", sym, type(exc).__name__)
            quote, why = None, EXT_FETCH_FAILED
        reasons[sym] = why
        row = out.get(sym)
        if row is None:
            continue
        new = dict(row)
        new["Price_Regular_Close"] = row.get("Price")
        new["Price"] = quote.bid if quote is not None else float("nan")
        if stop_check:
            new["Price_Stop_Check"] = new["Price"]
            new["Stop_Check_Quote"] = None
            if quote is None and hasattr(book, "peek_stop_check"):
                try:
                    sq, _swhy = book.peek_stop_check(sym, not_before=not_before)
                except Exception as exc:  # noqa: BLE001 - detection is best effort
                    logger.warning("stop-check quote for %s failed: %s", sym, type(exc).__name__)
                    sq = None
                if sq is not None:
                    new["Price_Stop_Check"] = sq.bid
                    new["Stop_Check_Quote"] = quote_summary(sq)
        out[sym] = new
    return out, reasons
