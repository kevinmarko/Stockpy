"""Client for fetching Google Trends data with rate-limiting and overlapping windows."""
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import List, Optional, Tuple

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
    "skipped, cooling down". The daemon uses this to tell the two apart, so it
    can stop the pass instead of recording every remaining term as a failed
    download.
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

def fetch_overlapping_windows(
    query_term: str,
    start_date: str,
    end_date: str,
    window_days: int = 90,
    overlap_days: int = 30
) -> List[pd.Series]:
    """
    Fetch Google Trends data for a query term over a date range, breaking the range
    into overlapping windows.

    Args:
        query_term: The search term to query.
        start_date: Start date string in 'YYYY-MM-DD' format.
        end_date: End date string in 'YYYY-MM-DD' format.
        window_days: The size of each fetch window in days.
        overlap_days: The number of days consecutive windows should overlap.

    Returns:
        A list of pandas Series objects containing the trend data for each window,
        or an empty list if a failure or cooldown prevents fetching.
    """
    global _consecutive_failures, _cooldown_until, _last_request_time

    if not settings.GOOGLE_TRENDS_ENABLED:
        logger.warning("Google Trends ASVI is disabled via settings.")
        return []

    if window_days <= overlap_days:
        logger.warning("window_days must be greater than overlap_days.")
        return []

    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    except (TypeError, ValueError) as exc:
        # CONSTRAINT #6: a malformed date string must degrade to an empty
        # result, never raise out to the caller, exactly like every other
        # failure mode in this function.
        logger.warning(
            "Google Trends fetch given an unparseable date (start=%r, end=%r): %s",
            start_date, end_date, exc,
        )
        return []

    if start_dt > end_dt:
        return []

    try:
        # Lazy import: pytrends is an OPTIONAL, strictly-supplementary
        # dependency (requirements-optional.txt only -- see that file's
        # comment) -- matching data/attention_sources.py's
        # `_fetch_pytrends_attention_score()` convention exactly, so this
        # module never crashes on import for an operator without pytrends
        # installed, regardless of GOOGLE_TRENDS_ENABLED.
        from pytrends.request import TrendReq
    except Exception as exc:
        logger.warning(
            "pytrends not installed / import failed (%s); Google Trends ASVI unavailable.",
            exc,
        )
        return []

    try:
        # `TrendReq.__init__` (in the real installed pytrends package)
        # unconditionally makes a real synchronous network call
        # (GetGoogleCookie), whose own exception handling only catches
        # requests.exceptions.ProxyError -- any other network failure
        # (timeout, DNS failure, a generic ConnectionError) would otherwise
        # propagate straight out of this function. CONSTRAINT #6: degrade to
        # an empty result instead, exactly like every other failure mode
        # here.
        pytrends = TrendReq(hl='en-US', tz=360)
    except Exception as exc:
        logger.warning("Failed to construct pytrends TrendReq client: %s", exc)
        return []

    results: List[pd.Series] = []

    for current_start, current_end in plan_windows(start_dt, end_dt, window_days, overlap_days):
        timeframe = f"{current_start.strftime('%Y-%m-%d')} {current_end.strftime('%Y-%m-%d')}"

        # Enforce shared rate limiter / cooldown.
        in_cooldown = False
        cooldown_remaining = 0.0
        with _state_lock:
            now = time.monotonic()
            if settings.GOOGLE_TRENDS_COOLDOWN_THRESHOLD > 0 and _consecutive_failures >= settings.GOOGLE_TRENDS_COOLDOWN_THRESHOLD:
                if now < _cooldown_until:
                    in_cooldown = True
                    cooldown_remaining = _cooldown_until - now
                else:
                    # Cooldown expired, tentatively reset
                    _consecutive_failures = 0

        if in_cooldown:
            logger.warning(
                "Google Trends client is in cooldown for another %.0fs. Skipping fetch for %s.",
                cooldown_remaining,
                query_term
            )
            return []

        # Enforce minimum request interval (shared with the attention
        # overlay; the lock is held across the sleep).
        wait_for_request_slot()

        attempt = 0
        success = False
        series: pd.Series = pd.Series(dtype='float64')
        max_retries = max(0, settings.GOOGLE_TRENDS_MAX_RETRIES)

        while attempt <= max_retries and not success:
            with _state_lock:
                _last_request_time = time.monotonic()
            try:
                pytrends.build_payload(kw_list=[query_term], timeframe=timeframe)
                df = pytrends.interest_over_time()

                # Check if empty
                if df.empty or query_term not in df.columns:
                    # Sometimes empty responses happen if no data
                    logger.warning("Google Trends returned empty data for %s during %s", query_term, timeframe)
                    break # Not a failure per se, just no data, so break retry loop

                df = _drop_partial_rows(df, query_term)
                if df.empty:
                    logger.warning(
                        "Google Trends returned only partial-day data for %s during %s",
                        query_term, timeframe,
                    )
                    break  # nothing complete to keep; same handling as an empty response

                series = df[query_term]
                success = True
                note_request_success()

            except Exception as e: # Catch all, including requests and pytrends exceptions
                attempt += 1
                cooldown_triggered = note_request_failure()

                logger.warning(
                    "Google Trends request failed (attempt %d/%d) for %s: %s",
                    attempt, max_retries + 1, query_term, e
                )

                if cooldown_triggered:
                    logger.warning("Google Trends cooldown threshold reached. Cooldown activated.")
                    return []

                if attempt <= max_retries:
                    # Simple backoff (pytrends doesn't expose headers easily, so we just do exponential)
                    time.sleep(5.0 * (2 ** (attempt - 1)))

        if success:
            results.append(series)

    return results

def reset_limiter_state():
    """Reset the rate limiter state (useful for tests)."""
    global _consecutive_failures, _cooldown_until, _last_request_time
    with _state_lock:
        _consecutive_failures = 0
        _cooldown_until = 0.0
        _last_request_time = 0.0
