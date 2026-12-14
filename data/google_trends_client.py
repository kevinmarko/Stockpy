"""Client for fetching Google Trends data with rate-limiting and overlapping windows."""
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, List, Optional, Tuple

import pandas as pd

from settings import settings

logger = logging.getLogger(__name__)

# Track consecutive failures for the cooldown (process-wide). All reads and
# writes of this shared state are guarded by `_state_lock`, held across every
# access -- including the min-interval sleep -- mirroring
# data/sentiment_sources.py's `_gdelt_throttle_lock` pattern (see
# `_gdelt_throttle`'s own docstring for why the lock spans the sleep).
# `time.monotonic()` (never `time.time()`) is used for every elapsed-time
# computation so a real-clock/NTP step can't make an elapsed gap go negative
# and skip a wait, or make the cooldown-until check misfire.
_state_lock = threading.Lock()
_consecutive_failures = 0
_cooldown_until = 0.0
_last_request_time = 0.0


def plan_windows(
    start_dt: datetime,
    end_dt: datetime,
    window_days: int,
    overlap_days: int,
) -> List[Tuple[datetime, datetime]]:
    """The ``(window_start, window_end)`` pairs ``fetch_overlapping_windows``
    requests for a range, in order.

    Exposed so a caller can tell how many windows a *complete* download has
    (the daemon records ``windows_expected`` per download batch and only
    stitches complete batches). ``fetch_overlapping_windows`` walks this same
    list, so the two cannot drift apart. Returns ``[]`` for an empty or
    inverted range, or when ``window_days <= overlap_days`` (the walk would
    never advance).
    """
    if window_days <= overlap_days or start_dt >= end_dt:
        return []
    windows: List[Tuple[datetime, datetime]] = []
    current_start = start_dt
    while current_start < end_dt:
        current_end = min(current_start + timedelta(days=window_days), end_dt)
        windows.append((current_start, current_end))
        if current_end >= end_dt:
            break
        current_start = current_end - timedelta(days=overlap_days)
    return windows


def is_in_cooldown() -> bool:
    """True while the shared 429 cooldown is open.

    ``fetch_overlapping_windows`` returns ``[]`` both for "no data" and for
    "skipped, cooling down" (``fetch_windows`` reports it as ``cut_short``).
    The daemon checks this before each term so it can stop the pass instead
    of recording every remaining term as a failed download.
    """
    with _state_lock:
        return (
            settings.GOOGLE_TRENDS_COOLDOWN_THRESHOLD > 0
            and _consecutive_failures >= settings.GOOGLE_TRENDS_COOLDOWN_THRESHOLD
            and time.monotonic() < _cooldown_until
        )


def wait_for_request_slot(deadline: Optional[float] = None) -> bool:
    """Take a turn on the shared Google Trends request spacing.

    Every pytrends request in the process -- this module's window fetches and
    ``data.attention_sources``' per-symbol overlay -- waits here so the two
    consumers share one ``GOOGLE_TRENDS_MIN_REQUEST_INTERVAL_SECONDS`` budget
    instead of each pacing itself. The lock is held across the sleep (see the
    module-level comment). Returns ``False`` without sleeping when the wait
    would end past ``deadline`` (a ``time.monotonic()`` value), so a bounded
    caller can skip the request instead of overrunning its budget.
    """
    global _last_request_time
    interval = float(settings.GOOGLE_TRENDS_MIN_REQUEST_INTERVAL_SECONDS)
    with _state_lock:
        now = time.monotonic()
        wait = 0.0
        if interval > 0:
            wait = max(0.0, interval - (now - _last_request_time))
        if deadline is not None and now + wait >= deadline:
            return False
        if wait > 0:
            time.sleep(wait)
        _last_request_time = time.monotonic()
    return True


def note_request_success() -> None:
    """Record a successful pytrends request (closes the failure streak)."""
    global _consecutive_failures
    with _state_lock:
        _consecutive_failures = 0


def note_request_failure() -> bool:
    """Record a failed pytrends request; True when it opened the cooldown."""
    global _consecutive_failures, _cooldown_until
    with _state_lock:
        _consecutive_failures += 1
        threshold = settings.GOOGLE_TRENDS_COOLDOWN_THRESHOLD
        if threshold > 0 and _consecutive_failures >= threshold:
            _cooldown_until = time.monotonic() + settings.GOOGLE_TRENDS_COOLDOWN_SECONDS
            return True
    return False


def _drop_partial_rows(df: pd.DataFrame, query_term: str) -> pd.DataFrame:
    """Remove the rows pytrends flags ``isPartial``.

    Google reports the current, still-accumulating day as partial. Its value
    climbs during the day (the live DB had AAL on 2026-10-05 read as 45, then
    66, then 80, settling at 78). Keeping it would make the dashboard ASVI,
    which reads the *last* stitched value, a downward-biased partial number.
    Older pytrends versions return the flag as the strings "True"/"False",
    hence the string comparison. A frame without the column is returned
    unchanged.
    """
    if "isPartial" not in df.columns:
        return df
    partial = df["isPartial"].astype(str).str.strip().str.lower() == "true"
    n_partial = int(partial.sum())
    if n_partial:
        logger.info(
            "Google Trends: dropped %d partial-day row(s) for %s", n_partial, query_term
        )
    return df.loc[~partial]

# pytrends' TrendReq takes ``timeout=(connect, read)`` and applies it to its
# cookie GET and to every API request (its own default is (2, 5)). CLAUDE.md:
# every external call has an explicit timeout.
_REQUEST_TIMEOUT: Tuple[float, float] = (5.0, 15.0)
# Bounds on the timeout/5xx backoff so a download stays bounded however
# GOOGLE_TRENDS_MAX_RETRIES is set: at most this many retries per window, and
# no single backoff sleep longer than this.
_MAX_RETRIES_CAP = 5
_MAX_BACKOFF_SECONDS = 60.0
_BACKOFF_BASE_SECONDS = 5.0

_RE_429 = re.compile(r"\b429\b|too many requests", re.IGNORECASE)
_RE_5XX = re.compile(r"\bcode 5\d\d\b|\b5\d\d (server|internal|bad gateway|service)", re.IGNORECASE)


@dataclass(frozen=True)
class TrendsFetchResult:
    """What one ``fetch_windows`` call got back.

    ``windows``: every window that came back, in request order; it may be
    partial (a window Google returned nothing for is simply absent, and a
    download that stopped early keeps what it fetched). ``cut_short``: the
    download stopped before walking every planned window because Google
    throttled it (the shared cooldown was open or opened, or a 429 came
    back). ``client_error``: no pytrends client could be built (pytrends not
    importable, or ``TrendReq``'s constructor failed, e.g. network down); the
    shared cooldown has been opened.
    """

    windows: List[pd.Series] = field(default_factory=list)
    cut_short: bool = False
    client_error: Optional[str] = None


def open_cooldown() -> bool:
    """Open the shared cooldown now, whatever the failure streak.

    Equivalent to calling ``note_request_failure()`` until it reports the
    cooldown open, for a failure that says on its own that further requests
    are pointless (a 429, or no client at all). Returns ``False`` (and opens
    nothing) when ``GOOGLE_TRENDS_COOLDOWN_THRESHOLD <= 0`` disables the
    cooldown.
    """
    global _consecutive_failures, _cooldown_until
    with _state_lock:
        threshold = settings.GOOGLE_TRENDS_COOLDOWN_THRESHOLD
        if threshold <= 0:
            return False
        _consecutive_failures = max(_consecutive_failures, threshold)
        _cooldown_until = time.monotonic() + settings.GOOGLE_TRENDS_COOLDOWN_SECONDS
        return True


def _cooldown_remaining() -> Optional[float]:
    """Seconds left on an open cooldown, else ``None``. An expired cooldown
    resets the failure streak (a fresh start after the wait)."""
    global _consecutive_failures
    with _state_lock:
        threshold = settings.GOOGLE_TRENDS_COOLDOWN_THRESHOLD
        if threshold > 0 and _consecutive_failures >= threshold:
            now = time.monotonic()
            if now < _cooldown_until:
                return _cooldown_until - now
            _consecutive_failures = 0
    return None


def _status_code(exc: BaseException) -> Optional[int]:
    code = getattr(getattr(exc, "response", None), "status_code", None)
    return code if isinstance(code, int) else None


def _is_rate_limited(exc: BaseException) -> bool:
    """A 429: pytrends' ``TooManyRequestsError``, a ``ResponseError`` /
    ``HTTPError`` whose response is 429, or the 429 text pytrends puts in a
    generic ``ResponseError`` ("... a response with code 429")."""
    if any(cls.__name__ == "TooManyRequestsError" for cls in type(exc).__mro__):
        return True
    if _status_code(exc) == 429:
        return True
    return bool(_RE_429.search(str(exc)))


def _is_retryable(exc: BaseException) -> bool:
    """Timeouts, dropped connections and 5xx responses: worth one more try
    after a backoff. Anything else (bad payload, 4xx, parse errors) is not."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    try:
        import requests

        if isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
            return True
    except Exception:  # noqa: BLE001, S110 -- requests missing: fall back to the checks below
        pass
    if "timeout" in type(exc).__name__.lower():
        return True
    code = _status_code(exc)
    if code is not None:
        return 500 <= code <= 599
    return bool(_RE_5XX.search(str(exc)))


def build_client() -> Optional[Any]:
    """One pytrends ``TrendReq``, for a caller to reuse across terms.

    ``TrendReq.__init__`` makes a real network call (its ``GetGoogleCookie``
    GET), so construction takes a turn on the shared request spacing first.
    Returns ``None`` and never raises when pytrends cannot be imported or the
    constructor fails (its own handling catches only ``ProxyError``, so a
    timeout, DNS failure or ``ConnectionError`` would otherwise propagate,
    CONSTRAINT #6). A failure is counted with ``note_request_failure()`` and
    then opens the shared cooldown at once (``open_cooldown()``): with no
    client every further term would fail the same way.
    """
    client, _err = _build_client()
    return client


def _build_client() -> Tuple[Optional[Any], Optional[str]]:
    try:
        # Lazy import: pytrends is an OPTIONAL, strictly-supplementary
        # dependency (requirements-optional.txt only -- see that file's
        # comment), matching data/attention_sources.py's convention, so this
        # module never crashes on import for an operator without pytrends.
        from pytrends.request import TrendReq
    except Exception as exc:  # noqa: BLE001
        msg = f"pytrends not installed / import failed: {exc}"
        logger.warning("%s; Google Trends ASVI unavailable.", msg)
        note_request_failure()
        open_cooldown()
        return None, msg

    wait_for_request_slot()
    try:
        client = TrendReq(hl="en-US", tz=360, timeout=_REQUEST_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        msg = f"pytrends TrendReq construction failed: {type(exc).__name__}: {exc}"
        logger.warning("Google Trends: %s; opening the cooldown.", msg)
        note_request_failure()
        open_cooldown()
        return None, msg
    return client, None


def fetch_windows(
    query_term: str,
    start_date: str,
    end_date: str,
    window_days: int = 90,
    overlap_days: int = 30,
    *,
    client: Optional[Any] = None,
) -> TrendsFetchResult:
    """Fetch Google Trends data for ``query_term`` in overlapping windows.

    Walks ``plan_windows(...)``; every request (and every retry) takes a turn
    on ``wait_for_request_slot()``. ``client`` is a ``build_client()`` result
    to reuse (one per daemon pass saves a cookie GET per term); ``None``
    builds one. Never raises.

    - A 429 is never retried: Google asked us to slow down, so the failure is
      counted, the shared cooldown opens at once and the download stops
      (``cut_short=True``, windows fetched so far kept).
    - Timeouts, connection errors and 5xx get up to
      ``min(GOOGLE_TRENDS_MAX_RETRIES, 5)`` retries with exponential backoff
      (5 s, 10 s, ... capped at 60 s).
    - Any other error is counted and that window is skipped.
    - If the cooldown is (or becomes) open before every window was fetched,
      the windows already fetched come back with ``cut_short=True``.
    """
    if not settings.GOOGLE_TRENDS_ENABLED:
        logger.warning("Google Trends ASVI is disabled via settings.")
        return TrendsFetchResult()

    if window_days <= overlap_days:
        logger.warning("window_days must be greater than overlap_days.")
        return TrendsFetchResult()

    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    except (TypeError, ValueError) as exc:
        # CONSTRAINT #6: a malformed date string degrades to an empty result.
        logger.warning(
            "Google Trends fetch given an unparseable date (start=%r, end=%r): %s",
            start_date, end_date, exc,
        )
        return TrendsFetchResult()

    planned = plan_windows(start_dt, end_dt, window_days, overlap_days)
    if not planned:
        return TrendsFetchResult()

    # An open cooldown means no request at all, not even the cookie GET.
    remaining = _cooldown_remaining()
    if remaining is not None:
        logger.warning(
            "Google Trends client is in cooldown for another %.0fs. Skipping fetch for %s.",
            remaining, query_term,
        )
        return TrendsFetchResult(cut_short=True)

    if client is None:
        client, err = _build_client()
        if client is None:
            return TrendsFetchResult(client_error=err or "pytrends client unavailable")

    results: List[pd.Series] = []
    max_retries = min(max(0, int(settings.GOOGLE_TRENDS_MAX_RETRIES)), _MAX_RETRIES_CAP)

    for current_start, current_end in planned:
        timeframe = f"{current_start.strftime('%Y-%m-%d')} {current_end.strftime('%Y-%m-%d')}"

        remaining = _cooldown_remaining()
        if remaining is not None:
            logger.warning(
                "Google Trends cooldown open (%.0fs left); stopping %s after %d window(s).",
                remaining, query_term, len(results),
            )
            return TrendsFetchResult(windows=results, cut_short=True)

        attempt = 0
        while True:
            if attempt > 0:
                time.sleep(min(_MAX_BACKOFF_SECONDS, _BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))))
            # Every request, retries included, takes a turn on the shared
            # spacing (also used by data.attention_sources' overlay).
            wait_for_request_slot()
            try:
                client.build_payload(kw_list=[query_term], timeframe=timeframe)
                df = client.interest_over_time()
            except Exception as exc:  # noqa: BLE001 -- requests and pytrends errors alike
                if _is_rate_limited(exc):
                    note_request_failure()
                    open_cooldown()
                    logger.warning(
                        "Google Trends 429 for %s during %s (%s); not retrying, cooldown "
                        "opened, stopping after %d window(s).",
                        query_term, timeframe, exc, len(results),
                    )
                    return TrendsFetchResult(windows=results, cut_short=True)

                cooldown_opened = note_request_failure()
                retryable = _is_retryable(exc)
                logger.warning(
                    "Google Trends request failed (attempt %d/%d, %s) for %s: %s",
                    attempt + 1, (max_retries + 1) if retryable else 1,
                    "retryable" if retryable else "not retryable", query_term, exc,
                )
                if cooldown_opened:
                    logger.warning("Google Trends cooldown threshold reached. Cooldown activated.")
                    return TrendsFetchResult(windows=results, cut_short=True)
                if retryable and attempt < max_retries:
                    attempt += 1
                    continue
                break  # give up on this window; the next one may still work

            if df is None or df.empty or query_term not in df.columns:
                # No data is not a failure; nothing to keep for this window.
                logger.warning("Google Trends returned empty data for %s during %s", query_term, timeframe)
                note_request_success()
                break

            df = _drop_partial_rows(df, query_term)
            note_request_success()
            if df.empty:
                logger.warning(
                    "Google Trends returned only partial-day data for %s during %s",
                    query_term, timeframe,
                )
                break
            results.append(df[query_term])
            break

    return TrendsFetchResult(windows=results)


def fetch_overlapping_windows(
    query_term: str,
    start_date: str,
    end_date: str,
    window_days: int = 90,
    overlap_days: int = 30
) -> List[pd.Series]:
    """Back-compat wrapper: ``fetch_windows(...).windows``.

    Returns the windows fetched (possibly partial, possibly empty). Callers
    that need to tell "no data" from "cut short by the cooldown" or "no
    client" use ``fetch_windows`` instead.
    """
    return fetch_windows(
        query_term, start_date, end_date,
        window_days=window_days, overlap_days=overlap_days,
    ).windows


def reset_limiter_state():
    """Reset the rate limiter state (useful for tests)."""
    global _consecutive_failures, _cooldown_until, _last_request_time
    with _state_lock:
        _consecutive_failures = 0
        _cooldown_until = 0.0
        _last_request_time = 0.0
