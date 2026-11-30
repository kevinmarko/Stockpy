"""
data/attention_sources.py — Investor Attention Proxy (Wikipedia Pageviews)
============================================================================
Grounded in Da, Engelberg & Gao (2011), "In Search of Attention," Journal of
Finance 66(5):1461-1499 -- the finding that spikes in a stock's Google
Search Volume Index (SVI) predict higher prices over the following ~2 weeks,
with an eventual partial reversal, and that investor-attention proxies more
generally carry real, tradeable signal distinct from price/volume momentum.

Why Wikipedia, not Google Trends, is PRIMARY
---------------------------------------------
Google Trends via the unofficial `pytrends` scraper is the obvious modern
proxy for DEG's SVI, but it is explicitly NOT the primary mechanism here:
`pytrends`'s underlying repo (`GeneralMills/pytrends`) was archived
read-only in April 2025 (no further maintenance, ever) and is well known to
be rate-limit-fragile -- frequent HTTP 429s even under light, single-
operator use, because it scrapes an undocumented, unstable Google endpoint
rather than calling a real public API. That fragility is a genuine
limitation of the very research this feature is grounded in: SVI-based
attention measures are only as good as continued access to Google's data,
and that access has degraded since 2011. Wikipedia's official Pageviews
REST API (`https://wikimedia.org/api/rest_v1/metrics/pageviews/...`) is
free, documented, stable, requires no auth, and is the reliable substitute
recommended in the literature that motivated this feature -- so it is the
PRIMARY mechanism here. `pytrends` is wired in as a strictly OPTIONAL,
best-effort SUPPLEMENTARY path (see `_fetch_pytrends_attention_score()`
below) that is NEVER load-bearing: it is only even attempted when Wikipedia
produced nothing usable for a symbol, it makes exactly one attempt with no
retries, and any failure (429, timeout, missing optional dependency,
malformed response) degrades silently to "no score" -- never raises, never
blocks, never substitutes for a real value (CONSTRAINT #6 / CONSTRAINT #4).

Provider abstraction, NOT a SentimentSource
--------------------------------------------
This module deliberately does NOT subclass `data.sentiment_sources
.SentimentSource` -- that ABC's contract is document ingestion
(`fetch(symbol, since) -> List[SentimentDocument]`), a structurally
different concern from this module's numeric attention/volume score. This
module instead defines its own small, analogous abstraction
(`AttentionSource`), following the same house conventions as
`sentiment_sources.py` / `market_data.py`: lazy imports of `settings` /
`data.historical_store`, `requests`-based HTTP with `timeout=10` +
`raise_for_status()`, and a strict "never raise out of a fetch -- degrade
to `None`/NaN" dead-letter discipline.

Ticker -> Wikipedia article-title resolution (SIMPLE, best-effort)
--------------------------------------------------------------------
Wikipedia article titles are almost always company names, not ticker
symbols -- e.g. the real article for `AAPL` is "Apple Inc.", not "AAPL".
This module does NOT build a dedicated ticker->company-name resolution
service (that would be a new API dependency all its own, out of scope for
this first cut). Instead `resolve_article_title()` tries a `company_name`
string first if the caller supplies one, and the bare ticker only when there
is no company name and it is >= 4 characters and not a common word (a bare
"F"/"T"/"CAT"/"KEY" is an unrelated article). The company name comes e.g.
from `dto_models.FundamentalDataDTO.company_name`, already computed this
cycle by `ProcessingStep` in `pipeline/production_steps.py`. For most symbols with no usable
`company_name` on hand, this will legitimately 404 and degrade to NaN --
that is an accepted, documented limitation of this first cut, not a bug.

Attention-score transform (documented reasoning)
---------------------------------------------------
`_abnormal_attention_score()` computes a Da/Engelberg/Gao-style "abnormal
attention" measure, substituting Wikipedia daily pageviews for Google SVI:

    Attention_Score = log(1 + recent_mean) - log(1 + baseline_median)

where `recent_mean` is the mean of the most recent `_RECENT_WINDOW_DAYS`
(3) days of pageviews and `baseline_median` is the MEDIAN (not mean --
robust to a single earlier spike, matching DEG's own choice of median over
their 8-week baseline) of every earlier day within
`settings.WIKIPEDIA_ATTENTION_LOOKBACK_DAYS`. The log-difference (rather
than a raw ratio) keeps the score symmetric around 0 and comparable across
tickers of very different baseline pageview magnitude (a mega-cap's article
gets orders of magnitude more traffic than a small-cap's) -- this mirrors
DEG's own Abnormal Search Volume Index definition, `log(SVI) -
log(median(SVI, 8 prior weeks))`. Returns NaN (never a fabricated 0.0 --
CONSTRAINT #4) whenever there isn't enough distinct daily history to trust
the recent/baseline split.

No lookahead
------------
`_abnormal_attention_score(daily_series, as_of=...)` explicitly drops any
row dated strictly after `as_of` before computing recent/baseline splits --
defense-in-depth against a malformed or (in tests) deliberately
future-dated response ever leaking into "today's" score. See
`tests/test_attention_pit_lookahead.py`.

Wall-clock ceiling + circuit breaker
--------------------------------------
`compute_attention_scores_for_universe()` loops this module's per-symbol
Wikipedia fetch (each with its own `timeout=10` HTTP call) over the WHOLE
tracked universe with no other bound of its own. This is the identical risk
shape `data.sentiment_sources.CompositeSentimentSource` already had fixed
for it (`SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE` /
`SENTIMENT_CIRCUIT_BREAKER_THRESHOLD`, added in the sentiment-ingestion
pipeline's own wall-clock-ceiling PR): a single slow/unreachable host can
otherwise stack its per-request timeout across every remaining symbol with
no overall ceiling. `settings.ATTENTION_INGESTION_MAX_SECONDS_PER_CYCLE`
(default 60s) bounds the whole loop's wall-clock time, and
`settings.ATTENTION_CIRCUIT_BREAKER_THRESHOLD` (default 3 consecutive
no-score outcomes) skips Wikipedia for the remainder of the cycle once it
looks clearly non-responsive, rather than waiting out the full timeout on
every remaining symbol. Both are dormant no-ops while
`WIKIPEDIA_ATTENTION_ENABLED` is `False` (the default).
"""

from __future__ import annotations

import logging
import math
import re
import statistics
import threading
import time
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

import requests

# GoogleTrendsStitcher is now wired into the daemon via daemon_runtime.maybe_refresh_google_trends()

logger = logging.getLogger(__name__)


# Identifies this platform to the Wikimedia REST API per its API etiquette
# policy (https://meta.wikimedia.org/wiki/User-Agent_policy) -- a generic,
# non-secret string, not fabricated data.
_WIKIMEDIA_USER_AGENT = "InvestYo-QuantPlatform/1.0 (github.com/kevinmarko/stockpy)"

# One module-level throttle for the Wikimedia host (a per-ticker loop issues
# several requests per symbol; Wikimedia answers a burst with HTTP 429). A 429
# is NOT retried inline: it opens the cooldown below at once, because the
# Retry-After sleeps (18-30 s each, measured 2026-11-23) stalled the strategy
# step for a never-load-bearing overlay. The retry loop is kept (and still
# honors Retry-After) so a caller can raise this. Every request keeps its timeout.
_WIKI_MIN_REQUEST_INTERVAL_SECONDS = 0.1
_WIKI_MAX_429_RETRIES = 0
_WIKI_DEFAULT_429_BACKOFF_SECONDS = 2.0
_WIKI_MAX_RETRY_WAIT_SECONDS = 30.0
_wiki_throttle_lock = threading.Lock()
_wiki_last_request_time: float = 0.0


def _wiki_throttle() -> None:
    """Space consecutive Wikimedia requests at least the minimum interval apart."""
    global _wiki_last_request_time
    with _wiki_throttle_lock:
        elapsed = time.monotonic() - _wiki_last_request_time
        if elapsed < _WIKI_MIN_REQUEST_INTERVAL_SECONDS:
            time.sleep(_WIKI_MIN_REQUEST_INTERVAL_SECONDS - elapsed)
        _wiki_last_request_time = time.monotonic()


def _wiki_retry_wait(resp: object, attempt: int) -> float:
    """Seconds to wait before retrying a 429: the server's ``Retry-After``
    (delta-seconds) when parseable, else exponential backoff; always capped."""
    wait = _WIKI_DEFAULT_429_BACKOFF_SECONDS * (2 ** attempt)
    try:
        raw = resp.headers.get("Retry-After")  # type: ignore[attr-defined]
        if raw:
            wait = float(str(raw).strip())
    except Exception:  # noqa: BLE001 -- fall back to the computed backoff
        pass
    if wait != wait or wait < 0:  # NaN / negative
        wait = _WIKI_DEFAULT_429_BACKOFF_SECONDS
    return min(wait, _WIKI_MAX_RETRY_WAIT_SECONDS)


# Module-level 429 cooldown (same pattern as the GDELT limiter in
# data/sentiment_sources.py): after this many CONSECUTIVE fetches that still
# ended in HTTP 429 (after their own retries), skip Wikimedia entirely for the
# cooldown window instead of letting every remaining symbol pay the retry sleeps.
# One is enough: the first 429 means the host is rate-limiting us now.
_WIKI_COOLDOWN_THRESHOLD = 1
_WIKI_COOLDOWN_SECONDS = 300.0
_wiki_state_lock = threading.Lock()
_wiki_consecutive_429s: int = 0
_wiki_cooldown_until: float = 0.0
_wiki_cooldown_logged: bool = False

# Pageview series are DAILY data: cache each fetched series per
# (article_title, lookback_days) for the current UTC calendar day -- the same
# date the request window ends on (fetch_daily_series' ``end``) and the day
# Wikimedia's daily buckets roll over on -- so the
# hourly daemon cycle does not refetch it. Only successful (non-None) results
# are cached; entries from earlier days are dropped on the next access. An
# entry also expires after _WIKI_CACHE_MAX_AGE_SECONDS: a fetch made just after
# UTC midnight can predate Wikimedia publishing the day that just closed.
_WIKI_CACHE_MAX_AGE_SECONDS = 6 * 3600.0
_wiki_series_cache: Dict[Tuple[str, int], Tuple[object, float, Dict[str, float]]] = {}


def _wiki_today() -> object:
    return datetime.now(timezone.utc).date()


def _wiki_cache_get(key: Tuple[str, int]) -> Optional[Dict[str, float]]:
    today = _wiki_today()
    with _wiki_state_lock:
        now = time.monotonic()
        for k in [
            k for k, (d, ts, _) in _wiki_series_cache.items()
            if d != today or now - ts >= _WIKI_CACHE_MAX_AGE_SECONDS
        ]:
            _wiki_series_cache.pop(k, None)
        hit = _wiki_series_cache.get(key)
        return dict(hit[2]) if hit is not None else None


def _wiki_cache_put(key: Tuple[str, int], series: Dict[str, float]) -> None:
    with _wiki_state_lock:
        _wiki_series_cache[key] = (_wiki_today(), time.monotonic(), dict(series))


def _wiki_in_cooldown() -> bool:
    """True while the 429 cooldown is open; logs once when first observed."""
    global _wiki_cooldown_logged
    with _wiki_state_lock:
        if _wiki_cooldown_until <= 0.0:
            return False
        remaining = _wiki_cooldown_until - time.monotonic()
        if remaining <= 0:
            return False
        if not _wiki_cooldown_logged:
            logger.warning(
                "Wikimedia cooldown active for another %.0fs after %d consecutive "
                "HTTP 429 fetches; skipping Wikipedia attention fetches until it expires.",
                remaining, _wiki_consecutive_429s,
            )
            _wiki_cooldown_logged = True
        return True


def _wiki_note_429() -> None:
    global _wiki_consecutive_429s, _wiki_cooldown_until, _wiki_cooldown_logged
    with _wiki_state_lock:
        _wiki_consecutive_429s += 1
        if _wiki_consecutive_429s >= _WIKI_COOLDOWN_THRESHOLD:
            _wiki_cooldown_until = time.monotonic() + _WIKI_COOLDOWN_SECONDS
            _wiki_cooldown_logged = False


def _wiki_note_non_429() -> None:
    global _wiki_consecutive_429s, _wiki_cooldown_until, _wiki_cooldown_logged
    with _wiki_state_lock:
        _wiki_consecutive_429s = 0
        _wiki_cooldown_until = 0.0
        _wiki_cooldown_logged = False


# Titles that returned HTTP 404 (no such English Wikipedia article), remembered
# for the UTC day (``_wiki_today()``) so the hourly cycle does not request the
# same missing title variants again. title -> UTC date of the 404.
_wiki_missing_titles: Dict[str, object] = {}


def _wiki_title_known_missing(title: str) -> bool:
    today = _wiki_today()
    with _wiki_state_lock:
        day = _wiki_missing_titles.get(title)
        if day is None:
            return False
        if day != today:
            _wiki_missing_titles.pop(title, None)
            return False
        return True


def _wiki_note_missing_title(title: str) -> None:
    with _wiki_state_lock:
        _wiki_missing_titles[title] = _wiki_today()


# pytrends overlay's own cooldown: after _PYTRENDS_COOLDOWN_THRESHOLD
# consecutive 429-looking failures, skip the overlay for
# _PYTRENDS_COOLDOWN_SECONDS (each attempt builds a TrendReq and is refused).
_PYTRENDS_COOLDOWN_THRESHOLD = 3
_PYTRENDS_COOLDOWN_SECONDS = 300.0
_pytrends_state_lock = threading.Lock()
_pytrends_consecutive_429s: int = 0
_pytrends_cooldown_until: float = 0.0
_pytrends_cooldown_logged: bool = False


def _looks_like_429(exc: BaseException) -> bool:
    if type(exc).__name__ == "TooManyRequestsError":
        return True
    resp = getattr(exc, "response", None)
    if getattr(resp, "status_code", None) == 429:
        return True
    text = str(exc)
    return "429" in text or "too many requests" in text.lower()


def _pytrends_in_cooldown() -> bool:
    """True while the overlay's own 429 cooldown is open; logs once per opening."""
    global _pytrends_cooldown_logged
    with _pytrends_state_lock:
        if _pytrends_cooldown_until <= 0.0:
            return False
        remaining = _pytrends_cooldown_until - time.monotonic()
        if remaining <= 0:
            return False
        if not _pytrends_cooldown_logged:
            logger.warning(
                "pytrends overlay cooldown active for another %.0fs after %d consecutive "
                "429 failures; skipping the Google Trends overlay until it expires.",
                remaining, _pytrends_consecutive_429s,
            )
            _pytrends_cooldown_logged = True
        return True


def _pytrends_note_failure(exc: BaseException) -> None:
    global _pytrends_consecutive_429s, _pytrends_cooldown_until, _pytrends_cooldown_logged
    with _pytrends_state_lock:
        if not _looks_like_429(exc):
            _pytrends_consecutive_429s = 0
            return
        _pytrends_consecutive_429s += 1
        if _pytrends_consecutive_429s >= _PYTRENDS_COOLDOWN_THRESHOLD:
            _pytrends_cooldown_until = time.monotonic() + _PYTRENDS_COOLDOWN_SECONDS
            _pytrends_cooldown_logged = False


def _pytrends_note_success() -> None:
    global _pytrends_consecutive_429s, _pytrends_cooldown_until, _pytrends_cooldown_logged
    with _pytrends_state_lock:
        _pytrends_consecutive_429s = 0
        _pytrends_cooldown_until = 0.0
        _pytrends_cooldown_logged = False


def reset_attention_caches() -> None:
    """Clear the daily series cache, the 404 title cache and the Wikimedia and
    pytrends 429 cooldown state (tests / fresh start)."""
    global _wiki_consecutive_429s, _wiki_cooldown_until, _wiki_cooldown_logged
    global _wiki_last_request_time
    global _pytrends_consecutive_429s, _pytrends_cooldown_until, _pytrends_cooldown_logged
    with _wiki_state_lock:
        _wiki_series_cache.clear()
        _wiki_missing_titles.clear()
        _wiki_consecutive_429s = 0
        _wiki_cooldown_until = 0.0
        _wiki_cooldown_logged = False
    with _wiki_throttle_lock:
        _wiki_last_request_time = 0.0
    with _pytrends_state_lock:
        _pytrends_consecutive_429s = 0
        _pytrends_cooldown_until = 0.0
        _pytrends_cooldown_logged = False

# "Recent" window for the abnormal-attention transform -- last N days'
# average pageviews vs. the earlier baseline median.
_RECENT_WINDOW_DAYS = 3
# Minimum days of BASELINE (i.e. excluding the recent window) history
# required before the transform is trusted; below this, NaN.
_MIN_BASELINE_DAYS = 7


# ---------------------------------------------------------------------------
# Small provider abstraction (analogous to, but distinct from,
# data.sentiment_sources.SentimentSource -- see module docstring).
# ---------------------------------------------------------------------------

class AttentionSource(ABC):
    """Abstract contract for daily attention/volume proxies.

    Implementations must never raise out of ``fetch_daily_series()`` for
    network/parse/config failures -- catch internally and return ``None``
    (CONSTRAINT #6, dead-letter resilience). ``None`` must never be papered
    over with a fabricated value downstream (CONSTRAINT #4).
    """

    name: str = ""

    @abstractmethod
    def fetch_daily_series(
        self, query: str, lookback_days: int, *, deadline: Optional[float] = None,
    ) -> Optional[Dict[str, float]]:
        """Return ``{"YYYY-MM-DD": value}`` for the trailing ``lookback_days``.

        Must return ``None`` (never raise, never an empty dict standing in
        for "confirmed zero attention") on any failure. ``deadline`` is an
        optional ``time.monotonic()`` instant after which the implementation
        should stop sleeping/retrying (callers only pass it to sources whose
        signature accepts it).
        """


# ---------------------------------------------------------------------------
# Wikipedia Pageviews REST API -- PRIMARY mechanism (free, official, no auth).
# ---------------------------------------------------------------------------

class WikipediaPageviewsSource(AttentionSource):
    """Wikimedia Pageviews REST API, ``per-article`` endpoint -- daily human
    ("user", i.e. excluding bots/spiders) pageview counts for one English
    Wikipedia article.

    See the module docstring for why this (not Google Trends/pytrends) is
    the primary mechanism, and for the ticker->article-title resolution
    limitation.
    """

    name = "wikipedia"
    _BASE_URL = (
        "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/"
        "en.wikipedia/all-access/user/{article}/daily/{start}/{end}"
    )

    def fetch_daily_series(
        self, article_title: str, lookback_days: int, *, deadline: Optional[float] = None,
    ) -> Optional[Dict[str, float]]:
        if not article_title or not str(article_title).strip():
            return None
        cache_key = (str(article_title).strip(), int(lookback_days))
        cached = _wiki_cache_get(cache_key)
        if cached is not None:
            return cached
        if _wiki_title_known_missing(cache_key[0]):
            # Same "unavailable" result the 404 path returns, without a request.
            return None
        if _wiki_in_cooldown():
            return None
        try:
            end = datetime.now(timezone.utc).date()
            start = end - timedelta(days=int(lookback_days))
            url = self._BASE_URL.format(
                article=quote(str(article_title).strip().replace(" ", "_"), safe=""),
                start=start.strftime("%Y%m%d"),
                end=end.strftime("%Y%m%d"),
            )
            resp = None
            for attempt in range(_WIKI_MAX_429_RETRIES + 1):
                _wiki_throttle()
                resp = requests.get(
                    url, headers={"User-Agent": _WIKIMEDIA_USER_AGENT}, timeout=10,
                )
                if getattr(resp, "status_code", None) != 429 or attempt >= _WIKI_MAX_429_RETRIES:
                    break
                wait = _wiki_retry_wait(resp, attempt)
                if deadline is not None and time.monotonic() + wait >= deadline:
                    logger.info(
                        "Wikimedia HTTP 429 for %r -- retry wait %.1fs would pass the "
                        "cycle deadline; giving up on this fetch.", article_title, wait,
                    )
                    break
                logger.info(
                    "Wikimedia HTTP 429 for %r -- retrying in %.1fs (attempt %d/%d).",
                    article_title, wait, attempt + 1, _WIKI_MAX_429_RETRIES,
                )
                time.sleep(wait)
            if getattr(resp, "status_code", None) == 429:
                _wiki_note_429()
            else:
                _wiki_note_non_429()
            if getattr(resp, "status_code", None) == 404:
                _wiki_note_missing_title(cache_key[0])
            resp.raise_for_status()
            payload = resp.json()
            series: Dict[str, float] = {}
            for item in payload.get("items", []):
                ts = item.get("timestamp")  # "YYYYMMDD00" (hourly granularity token, unused)
                views = item.get("views")
                if ts is None or views is None:
                    continue
                try:
                    date_str = datetime.strptime(str(ts)[:8], "%Y%m%d").strftime("%Y-%m-%d")
                    series[date_str] = float(views)
                except (ValueError, TypeError):
                    continue
            if series:
                _wiki_cache_put(cache_key, series)
                return series
            return None
        except Exception as exc:
            logger.warning(
                "WikipediaPageviewsSource.fetch_daily_series(%r) failed: %s",
                article_title, exc,
            )
            return None


_LEGAL_SUFFIX_RE = re.compile(
    r"[\s,]+(?:corporation|corp|incorporated|inc|limited|ltd|plc|llc|l\.p|lp|co|company)\.?$",
    re.IGNORECASE,
)


def _strip_legal_suffix(name: str) -> str:
    """Strip trailing legal-form words (Corp., Inc., Ltd., PLC, ...) from a
    company name, repeatedly ("Foo Co., Ltd." -> "Foo"). Conservative: only
    trailing tokens, never "Holdings"/"Group"/"Financial" (real name words)."""
    out = name.strip()
    while True:
        new = _LEGAL_SUFFIX_RE.sub("", out).strip(" ,")
        if new == out or not new:
            return new or out
        out = new


# Short tickers that are also ordinary English words / unrelated Wikipedia titles.
# Best effort, deliberately conservative: used only when the bare ticker is the
# LAST resort (no company name), where a wrong article's pageviews would be
# silently scored as the symbol's attention.
_AMBIGUOUS_WORD_TICKERS = frozenset({
    "ALSO", "BEST", "CARE", "CASH", "COOL", "DATA", "DEAL", "EASY", "EDIT",
    "FAST", "FREE", "FUND", "GOOD", "HOME", "HOPE", "LIFE", "LOVE", "MAIN",
    "MIND", "NEXT", "OPEN", "PLAY", "REAL", "SAFE", "SAVE", "SEND", "TRUE",
    "UNIT", "VIEW", "WELL", "WORK", "YEAR",
})


def resolve_article_title(symbol: str, company_name: Optional[str] = None) -> List[str]:
    """Ordered, best-effort list of candidate Wikipedia article titles for
    ``symbol`` -- SIMPLE by design, see module docstring. Try order:

    1. ``company_name`` (if supplied and distinct/non-placeholder).
    2. ``company_name`` with trailing legal suffixes stripped ("Medallion
       Financial Corp." -> "Medallion Financial"), because Wikipedia titles
       rarely carry them. Only when at least two words remain: a one-word
       remainder ("Apple") is too likely to be an unrelated article (the
       fruit), and a wrong article's pageviews would be a fabricated attention
       signal.
    3. The bare ticker, ONLY when there is no usable company name AND it
       cannot be a letter or common word (>= 4 characters, not in
       ``_AMBIGUOUS_WORD_TICKERS``). A bare "F", "T", "V", "CAT", "KEY" or
       "NOW" resolves to an unrelated article whose pageviews would otherwise
       become the symbol's attention score. With a company name that fails to
       resolve, the ticker is never tried as a fallback.
    """
    candidates: List[str] = []
    sym = (symbol or "").strip()
    has_company = False
    if company_name:
        cleaned = str(company_name).strip()
        if cleaned and cleaned.upper() not in ("N/A", "UNKNOWN", "UNKNOWN ASSET") and cleaned != sym:
            has_company = True
            candidates.append(cleaned)
            stripped = _strip_legal_suffix(cleaned)
            if stripped and stripped not in candidates and len(stripped.split()) >= 2:
                candidates.append(stripped)
    if not has_company and len(sym) >= 4 and sym.upper() not in _AMBIGUOUS_WORD_TICKERS:
        candidates.append(sym)
    return candidates


# ---------------------------------------------------------------------------
# Abnormal-attention transform (Da/Engelberg/Gao-style) -- no lookahead.
# ---------------------------------------------------------------------------

def _abnormal_attention_score(
    daily_series: Optional[Dict[str, float]], as_of: Optional[datetime] = None,
) -> float:
    """See module docstring's "Attention-score transform" section for the
    full reasoning. Returns NaN (never fabricated) on insufficient history.

    ``as_of`` bounds the computation to rows dated at/before it (defense-in-
    depth against any future-dated row in ``daily_series`` -- see
    ``tests/test_attention_pit_lookahead.py``).
    """
    if not daily_series:
        return float("nan")
    if as_of is None:
        as_of = datetime.now(timezone.utc)
    cutoff = as_of.date() if hasattr(as_of, "date") else as_of

    dated: Dict[object, float] = {}
    for date_str, value in daily_series.items():
        try:
            d = datetime.strptime(str(date_str), "%Y-%m-%d").date()
        except ValueError:
            continue
        if d > cutoff:
            # Never let a future-dated row (malformed response, or a
            # deliberately future-dated fixture in tests) leak into a
            # same-day-or-earlier attention score.
            continue
        dated[d] = value

    if not dated:
        return float("nan")

    ordered_dates = sorted(dated.keys())
    recent_dates = ordered_dates[-_RECENT_WINDOW_DAYS:]
    baseline_dates = ordered_dates[:-_RECENT_WINDOW_DAYS]
    if len(baseline_dates) < _MIN_BASELINE_DAYS or not recent_dates:
        return float("nan")

    recent_mean = sum(dated[d] for d in recent_dates) / len(recent_dates)
    baseline_median = statistics.median(dated[d] for d in baseline_dates)
    return math.log1p(recent_mean) - math.log1p(baseline_median)


# ---------------------------------------------------------------------------
# Optional pytrends (Google Trends) supplementary path -- NEVER load-bearing.
# ---------------------------------------------------------------------------

def _fetch_pytrends_attention_score(
    symbol: str, lookback_days: int, *, deadline: Optional[float] = None,
) -> Optional[float]:
    """Best-effort, strictly supplementary Google Trends overlay.

    Only ever called when Wikipedia produced no usable score for ``symbol``
    (see ``compute_attention_score``) -- pytrends is never preferred over,
    and never required alongside, Wikipedia data. See the module docstring
    for why `pytrends` (archived, rate-limit-fragile) must never be
    load-bearing. This function:

      - makes exactly ONE attempt, no retries -- a 429 is a terminal
        soft-fail for this symbol this cycle, never something to hammer
        again (that would only make the rate-limiting worse);
      - never raises -- any exception (429/`TooManyRequestsError`, timeout,
        the optional `pytrends` package not being installed, a malformed
        response) degrades silently to ``None`` (CONSTRAINT #6);
      - never fabricates a value on failure (CONSTRAINT #4);
      - takes a turn on ``data.google_trends_client``'s shared request
        spacing (``GOOGLE_TRENDS_MIN_REQUEST_INTERVAL_SECONDS``) before its
        request, and reports the outcome to that client's failure counter,
        so both Trends consumers share one budget and one cooldown. When the
        spacing wait would cross ``deadline`` (``time.monotonic()``) the
        overlay is skipped.
    """
    # Skip while Google Trends is rate-limiting us: the shared client's own
    # cooldown (data.google_trends_client) or this overlay's cooldown after
    # repeated 429s. Without this, every symbol paid a TrendReq build + 429.
    try:
        from data import google_trends_client as _gt
        if _gt.is_in_cooldown():
            logger.debug("pytrends overlay skipped for %s: Google Trends client cooldown.", symbol)
            return None
    except Exception as exc:  # pragma: no cover -- defensive
        logger.debug("google_trends_client import / cooldown check failed: %s", exc)
        return None
    if _pytrends_in_cooldown():
        logger.debug("pytrends overlay skipped for %s: overlay 429 cooldown.", symbol)
        return None
    try:
        from pytrends.request import TrendReq  # optional dep -- requirements-optional.txt
    except Exception as exc:
        logger.info(
            "pytrends not installed / import failed (%s); skipping optional overlay.", exc,
        )
        return None
    # One shared Google Trends request budget (CLAUDE.md: one limiter per host).
    if not _gt.wait_for_request_slot(deadline=deadline):
        logger.debug("pytrends overlay skipped for %s: request spacing would cross the deadline.", symbol)
        return None
    try:
        # Built per call on purpose: build_payload() mutates the client's
        # request state, so one shared TrendReq is not safe across threads.
        pytrends = TrendReq(hl="en-US", tz=0)
        months = max(1, int(lookback_days) // 30)
        pytrends.build_payload([symbol], timeframe=f"today {months}-m")
        df = pytrends.interest_over_time()
    except Exception as exc:
        # Deliberately broad and logged at WARNING, not ERROR: a pytrends
        # failure (most commonly an HTTP 429) is routine and expected, not
        # a pipeline-level problem -- see docstring above.
        _pytrends_note_failure(exc)
        _gt.note_request_failure()
        logger.warning(
            "pytrends optional overlay failed for %s (non-fatal, never "
            "load-bearing): %s", symbol, exc,
        )
        return None
    _pytrends_note_success()
    _gt.note_request_success()
    try:
        if df is None or df.empty or symbol not in df.columns:
            return None
        series = df[symbol].astype(float)
        if len(series) < 2:
            return None
        recent = float(series.iloc[-1])
        baseline = float(series.iloc[:-1].median())
        return math.log1p(recent) - math.log1p(baseline)
    except Exception as exc:
        # A malformed response after a successful request: not a Trends
        # failure, so it touches neither cooldown counter.
        logger.warning(
            "pytrends optional overlay got an unusable response for %s "
            "(non-fatal, never load-bearing): %s", symbol, exc,
        )
        return None


# ---------------------------------------------------------------------------
# Public per-symbol / per-cycle entry points.
# ---------------------------------------------------------------------------

_default_source: Optional[WikipediaPageviewsSource] = None
_SINGLETON_INIT_LOCK = threading.Lock()


def get_attention_source() -> WikipediaPageviewsSource:
    """Return the module-level ``WikipediaPageviewsSource`` singleton.

    Constructing on first call so import-time side effects are avoided
    (mirrors ``data.market_data.get_provider()`` /
    ``data.sentiment_sources.get_sentiment_source()``), double-checked under
    ``_SINGLETON_INIT_LOCK`` so concurrent first callers share one instance.
    """
    global _default_source
    source = _default_source
    if source is None:
        with _SINGLETON_INIT_LOCK:
            source = _default_source
            if source is None:
                source = WikipediaPageviewsSource()
                _default_source = source
    return source


def reset_attention_source() -> None:
    """Force-reset the singleton and the daily-series cache / 429 cooldown (useful in tests)."""
    global _default_source
    _default_source = None
    reset_attention_caches()


def _source_accepts_deadline(src: object) -> bool:
    """True when ``src.fetch_daily_series`` takes a ``deadline`` keyword (or **kwargs)."""
    import inspect
    try:
        params = inspect.signature(src.fetch_daily_series).parameters  # type: ignore[attr-defined]
    except (TypeError, ValueError, AttributeError):
        return False
    return "deadline" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def compute_attention_score(
    symbol: str,
    company_name: Optional[str] = None,
    *,
    source: Optional[AttentionSource] = None,
    lookback_days: Optional[int] = None,
    as_of: Optional[datetime] = None,
    deadline: Optional[float] = None,
) -> float:
    """Compute one symbol's ``Attention_Score`` for this cycle.

    Tries Wikipedia first (``resolve_article_title()``'s candidate titles,
    in order); falls back to the optional pytrends overlay ONLY if
    Wikipedia yielded nothing AND ``settings.PYTRENDS_ENABLED`` is True.
    Returns NaN (never fabricated -- CONSTRAINT #4) if neither path
    produces a usable score.

    This function does NOT itself check ``settings.WIKIPEDIA_ATTENTION_ENABLED``
    -- it always attempts a fetch when called directly (useful for tests
    and for callers that already know they want a fetch). Production call
    sites MUST go through ``compute_attention_scores_for_universe()``,
    which enforces the master gate before this is ever reached.
    """
    from settings import settings as _settings

    if lookback_days is None:
        lookback_days = int(_settings.WIKIPEDIA_ATTENTION_LOOKBACK_DAYS)
    src = source or get_attention_source()

    pass_deadline = deadline is not None and _source_accepts_deadline(src)
    for title in resolve_article_title(symbol, company_name):
        if deadline is not None and time.monotonic() >= deadline:
            break
        if pass_deadline:
            series = src.fetch_daily_series(title, lookback_days, deadline=deadline)
        else:
            series = src.fetch_daily_series(title, lookback_days)
        if not series:
            continue
        score = _abnormal_attention_score(series, as_of=as_of)
        if not math.isnan(score):
            return score

    if _settings.PYTRENDS_ENABLED:
        pytrends_score = _fetch_pytrends_attention_score(symbol, lookback_days, deadline=deadline)
        if pytrends_score is not None and not math.isnan(pytrends_score):
            return pytrends_score

    return float("nan")


def compute_attention_scores_for_universe(
    symbols: Sequence[str],
    company_names: Optional[Dict[str, str]] = None,
) -> Dict[str, float]:
    """Batch entry point for ``pipeline/production_steps.py``.

    Complete no-op -- returns ``{}``, makes ZERO network calls -- when
    ``settings.WIKIPEDIA_ATTENTION_ENABLED`` is False. This is the single
    master gate for the whole attention feature (Wikipedia AND the optional
    pytrends overlay both live behind it -- see
    ``settings.WIKIPEDIA_ATTENTION_ENABLED``'s docstring: "nothing activates
    unless explicitly set").

    Per-symbol failures are caught individually so one bad symbol can never
    abort the batch (CONSTRAINT #6, matching this codebase's per-ticker
    try/except convention in ``data_engine.py``/orchestrator loops); a
    failed symbol's score is NaN, never fabricated.

    Bounded by two independent per-cycle guards -- see the module
    docstring's "Wall-clock ceiling + circuit breaker" section:

    * ``settings.ATTENTION_INGESTION_MAX_SECONDS_PER_CYCLE`` (default 60s)
      -- once elapsed, every symbol not yet processed degrades to NaN
      immediately instead of attempting a fetch.
    * ``settings.ATTENTION_CIRCUIT_BREAKER_THRESHOLD`` (default 3
      consecutive no-score outcomes) -- once tripped, Wikipedia (and the
      optional pytrends overlay) is skipped for the rest of this cycle's
      symbols, each degrading straight to NaN.
    """
    from settings import settings as _settings

    if not _settings.WIKIPEDIA_ATTENTION_ENABLED:
        return {}

    company_names = company_names or {}
    source = get_attention_source()
    lookback_days = int(_settings.WIKIPEDIA_ATTENTION_LOOKBACK_DAYS)

    max_seconds = float(
        getattr(_settings, "ATTENTION_INGESTION_MAX_SECONDS_PER_CYCLE", 60.0) or 60.0
    )
    breaker_threshold = int(
        getattr(_settings, "ATTENTION_CIRCUIT_BREAKER_THRESHOLD", 3) or 3
    )
    deadline = time.monotonic() + max_seconds
    consecutive_failures = 0
    breaker_tripped = False

    scores: Dict[str, float] = {}
    for sym in symbols:
        if time.monotonic() >= deadline:
            logger.warning(
                "compute_attention_scores_for_universe: wall-clock ceiling "
                "(%.0fs) reached; degrading remaining symbols to NaN this cycle.",
                max_seconds,
            )
            for remaining in symbols:
                if remaining not in scores:
                    scores[remaining] = float("nan")
            break

        if breaker_tripped:
            scores[sym] = float("nan")
            continue

        try:
            score = compute_attention_score(
                sym, company_names.get(sym), source=source, lookback_days=lookback_days,
                deadline=deadline,
            )
        except Exception as exc:
            logger.warning(
                "compute_attention_scores_for_universe: %s failed: %s", sym, exc,
            )
            score = float("nan")

        scores[sym] = score
        if math.isnan(score):
            consecutive_failures += 1
            if consecutive_failures >= breaker_threshold:
                breaker_tripped = True
                logger.warning(
                    "compute_attention_scores_for_universe: circuit breaker "
                    "tripped after %d consecutive no-score outcomes; skipping "
                    "Wikipedia/pytrends for the remainder of this cycle.",
                    consecutive_failures,
                )
        else:
            consecutive_failures = 0
    return scores
