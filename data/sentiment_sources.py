"""
data/sentiment_sources.py — Multi-Source Sentiment Ingestion (Phase 3)
=======================================================================
Provider abstraction for the sentiment-ingestion pipeline, structurally
mirroring ``data/market_data.py``'s ``MarketDataProvider`` ABC /
``CompositeProvider`` pattern -- with one key difference: market data
selects ONE backend, but sentiment FANS OUT across every enabled source,
since each source contributes independent documents rather than competing
answers to the same question.

Free-first by design
---------------------
Default sources (``settings.SENTIMENT_SOURCES``): Yahoo Finance RSS, GDELT,
SEC/EDGAR (Reddit and Finnhub were removed 2026-09). This runs locally on the platform's usual
Mac-mini / free-tier footprint -- no paid feed is wired up. A future paid
source (e.g. a licensed X/Twitter tier) can be added later as a new
``SentimentSource`` subclass with zero changes to ``CompositeSentimentSource``
or the signal that consumes it -- the same seam ``MarketDataProvider`` leaves
open for FMP vs. yfinance today.

``GoogleNewsRSSSource`` (``"google_news"``) is registered but deliberately
NOT in the ``SENTIMENT_SOURCES`` default -- it's free/no-auth like the
others, but opt-in only (add ``"google_news"`` to ``SENTIMENT_SOURCES`` in
``.env`` to enable it), consistent with ``SENTIMENT_INGESTION_ENABLED``
also defaulting to ``False``. See its class docstring for the query
simplification and opaque-redirect-link caveats.

``EdgarSource`` (already registered under ``"edgar"``, on by default) gained
an opt-in EDGAR full-text-search (EFTS) extension -- ``settings.
EDGAR_FULLTEXT_ENABLED`` (default ``False``) additionally ingests 10-K/10-Q
filing BODY text (chunked to ``EDGAR_FULLTEXT_CHUNK_TOKENS`` per FinBERT's
context window), not just the always-on 8-K submissions-feed headlines. See
its class docstring for the form-filtering, chunking, and shared-throttle
details.

No execution surface
---------------------
This module does ONLY data ingestion. It has no import of, or reference to,
``OrderManager``/``BrokerBase``/any execution module, and must never gain
one -- rate-limit or backpressure handling here sheds or defers DATA WORK
only (lower-priority sources skipped for the rest of a cycle), never touches
orders. This is the fix for the reviewed plan's most severe finding
(execution code inside an ingestion component).

Backpressure
------------
``CompositeSentimentSource`` runs a bounded, in-process (not distributed)
per-cycle document budget (``settings.SENTIMENT_MAX_DOCUMENTS_PER_CYCLE``).
Sources are polled in priority order (``_SOURCE_PRIORITY`` -- regulatory/
established feeds first, noisier social feeds last); once the budget is
exhausted, remaining lower-priority sources are skipped for the rest of the
cycle. Call ``CompositeSentimentSource.reset_cycle()`` once per orchestrator
cycle before iterating symbols.

Two more bounds close the gap a per-request ``timeout`` alone leaves open --
a per-request timeout bounds ONE call, but nothing previously bounded the
whole cycle if a source kept timing out symbol after symbol:

- **Wall-clock ceiling** (``settings.SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE``,
  default 60s): once elapsed (tracked from ``reset_cycle()``), ``fetch_all()``
  returns immediately for every remaining symbol this cycle -- fails fast and
  moves on rather than stalling the whole pipeline refresh.
- **Per-source circuit breaker** (``settings.SENTIMENT_CIRCUIT_BREAKER_THRESHOLD``,
  default 3): after that many consecutive failures for one source within a
  cycle, that source is skipped for the rest of the cycle instead of being
  re-attempted (and re-timing-out) for every remaining symbol.

Credibility-field honesty
--------------------------
``SentimentDocument`` carries optional credibility-relevant raw inputs
(``author_followers``, ``account_age_days``, ``posts_per_minute``). Sources
that don't carry this metadata (FMP headlines, Yahoo RSS, GDELT, EDGAR
filings) leave these ``None`` -- never fabricated (CONSTRAINT #4). Only
Only comment-class sources (e.g. StockTwits) can plausibly populate
``posts_per_minute``-adjacent signals; full author-account lookups (follower counts, account age) are
deferred to Phase 4's credibility engine, which may make additional batched
calls rather than one-per-document in the hot path (see signals/credibility.py).

Trading-day roll
-----------------
Every document is stamped with a resolved ``trading_day`` via
``HistoricalStore.resolve_trading_day()`` (imported lazily per this
codebase's existing convention for avoiding circular imports with
``data/historical_store.py``) -- the leakage-critical UTC->ET post-close
roll, computed once, shared by every source, rather than each provider
reimplementing it.

Cross-source dedup
--------------------
``_dedup_key()`` alone only catches a duplicate WITHIN one source (the same
document returned by two overlapping fetch windows of the same feed) --
its hash includes ``source_name``, so it cannot catch a widely-syndicated
story picked up by two DIFFERENT sources (e.g. Yahoo RSS and Google News
both carrying an identical wire headline), which would otherwise
double-count in the credibility-weighted sentiment aggregate.
``CompositeSentimentSource.fetch_all()`` runs a second pass on top of the
exact-hash check: a Jaccard token-overlap fuzzy-title comparison (the same
technique/threshold ``GoogleNewsRSSSource._fuzzy_dedup`` already uses for
its own within-source dedup), applied across ALL sources' combined
per-symbol candidate list and scoped per ``trading_day`` (the same story
reported on two different days is real, distinct coverage, not a
duplicate). Sources are polled in ``_SOURCE_PRIORITY`` order, so when two
sources carry the same story, the higher-priority source's copy is the one
kept.

Sector Heat Factor (attention, not sentiment)
-----------------------------------------------
This module also hosts ``GDELTVolumeSource``/``compute_sector_heat_factors()``
-- a GDELT article-VOLUME (not tone) proxy aggregated per SECTOR, Gaussian-
smoothed, and gated behind ``settings.SECTOR_HEAT_ENABLED``. It deliberately
lives outside the ``SentimentSource`` ABC hierarchy above (it produces a
count time series, not ``SentimentDocument``s) -- see that section's own
docstring and ``docs/signals/sector_heat_factor.md`` for the full design.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import time as _wall_clock_time
from typing import Any, Dict, Iterable, List, Optional, Tuple, Type
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

# Sources polled first when the per-cycle document budget is under pressure --
# established/regulatory feeds outrank noisier social feeds (never orders).
# "fmp_news" is the opt-in PRIMARY company-news feed per FMP_NEWS_ENABLED (see
# settings.py's description), so it wins the budget first once enabled.
# "google_news" sits alongside yahoo_rss/gdelt (a news-aggregator tier,
# noisier than the regulatory/single-publisher feeds ahead of it). Any source
# not listed here (e.g. stocktwits) is appended last.
_SOURCE_PRIORITY: List[str] = [
    "fmp_news", "edgar", "yahoo_rss", "gdelt", "google_news",
]


# ---------------------------------------------------------------------------
# Document dataclass
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SentimentDocument:
    """One ingested headline/post/filing, prior to credibility scoring.

    Attributes
    ----------
    as_of : datetime
        Raw publish/post timestamp (UTC-aware; naive is treated as UTC by
        downstream trading-day resolution).
    symbol : str
        Ticker this document is about.
    source_name : str
        One of ``_SOURCE_PRIORITY``'s names.
    text_content : str
        Headline/title or post body text.
    raw_sentiment_score : float
        FinBERT/lexicon score in [-1, 1] -- pre-credibility.
    author_handle : Optional[str]
        Author/username where the source carries one; ``None`` otherwise.
    author_followers : Optional[int]
        Follower count where the source exposes it; ``None`` when unknown
        (never fabricated -- CONSTRAINT #4).
    account_age_days : Optional[float]
        Author account age in days where known; ``None`` otherwise.
    """

    as_of: datetime
    symbol: str
    source_name: str
    text_content: str
    raw_sentiment_score: float
    author_handle: Optional[str] = None
    author_followers: Optional[int] = None
    account_age_days: Optional[float] = None

    def to_audit_row(self) -> Dict[str, Any]:
        """Shape this document for ``HistoricalStore.save_sentiment_documents()``."""
        return {
            "as_of": self.as_of,
            "symbol": self.symbol,
            "source_name": self.source_name,
            "author_handle": self.author_handle,
            "text_content": self.text_content,
            "raw_sentiment_score": self.raw_sentiment_score,
        }


# ---------------------------------------------------------------------------
# Dedup + optional desentencize preprocessing
# ---------------------------------------------------------------------------

def _dedup_key(doc: SentimentDocument, trading_day: str) -> str:
    """Rolling dedup hash: same source+symbol+trading_day+text is one document,
    even if two overlapping fetch windows both return it.

    This is a WITHIN-SOURCE check only (``source_name`` is part of the hash)
    -- it does not catch the same underlying story reported by two DIFFERENT
    sources (e.g. Yahoo RSS and Google News both carrying an identical wire
    headline). ``CompositeSentimentSource.fetch_all()`` runs a SECOND,
    cross-source near-duplicate pass after this exact-hash check -- see its
    own docstring."""
    raw = f"{doc.source_name}|{doc.symbol.upper()}|{trading_day}|{doc.text_content}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# Known abbreviations whose internal period must NOT become a semicolon.
_PROTECTED_ABBREVIATIONS: List[str] = [
    "U.S.", "U.K.", "Inc.", "Corp.", "Co.", "Ltd.", "Mr.", "Mrs.", "Dr.", "vs.", "etc.",
]
# Decimal-number periods (e.g. the "." in "$4.50") must also survive.
_DECIMAL_PATTERN = re.compile(r"\d\.\d")
_SENTINEL = ""  # private-use codepoint; never appears in real ingested text


def desentencize(text: str) -> str:
    """Replace sentence-ending periods with semicolons, protecting decimal
    numbers (``$4.50``) and known abbreviations (``U.S.``) from corruption.

    Gated behind ``settings.SENTIMENT_DESENTENCIZE_ENABLED`` (default False)
    -- see the review finding this addresses (M7): a real but marginal
    FinBERT trick that must not mangle numerics or abbreviations.
    """
    protected = _DECIMAL_PATTERN.sub(lambda m: m.group(0).replace(".", _SENTINEL), text)
    for abbr in _PROTECTED_ABBREVIATIONS:
        protected = protected.replace(abbr, abbr.replace(".", _SENTINEL))
    protected = protected.replace(".", ";")
    return protected.replace(_SENTINEL, ".")


# ---------------------------------------------------------------------------
# Abstract provider interface
# ---------------------------------------------------------------------------

class SentimentSource(ABC):
    """Abstract contract for all sentiment-ingestion backends.

    Implementations must never raise out of ``fetch()`` for network/parse
    failures -- catch internally and return ``[]`` (CONSTRAINT #6, dead-letter
    resilience: one source's outage never blocks the others).
    """

    name: str = ""

    # Monotonic timestamp (``time.monotonic()`` scale) after which this source
    # should stop issuing work and return what it already has, or ``None`` for
    # "unbounded". Set by ``CompositeSentimentSource`` before each ``fetch``
    # from its own per-cycle deadline.
    #
    # Why this seam exists: the composite checks its wall-clock budget BETWEEN
    # sources, which is sufficient only while every source is one request. It
    # is not sufficient for a source that internally loops (``GDELTSource``
    # issues one request per 7-day window, so a 6-month backfill is ~26 of
    # them, and with request throttling those add up to minutes inside a
    # single ``fetch`` call the composite cannot interrupt). Sources that
    # loop are expected to consult ``deadline_exceeded()``; single-request
    # sources correctly ignore it.
    deadline: Optional[float] = None
    # Earlier, source-specific cut-off (``time.monotonic()`` scale) after which a
    # source stops starting NEW network work that is optional for the symbol
    # while still serving what costs no network (EdgarSource: submissions
    # downloads vs. cache hits). Assigned per cycle by
    # ``CompositeSentimentSource`` (``SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE``);
    # ``None`` = no early cut-off.
    download_deadline: Optional[float] = None

    def deadline_exceeded(self) -> bool:
        """True when ``deadline`` is set and has passed. Always False when no
        deadline was assigned, so an unbounded caller behaves as before."""
        return self.deadline is not None and time.monotonic() >= self.deadline

    @abstractmethod
    def fetch(self, symbol: str, since: datetime) -> List[SentimentDocument]:
        """Return documents for ``symbol`` published at/after ``since``.

        Must return ``[]`` (never raise) on any network/parse/config failure.
        """

    # Fetch coverage (2026-11-24). ``fetch()`` returns ``[]`` both for "no
    # news" and for "the request failed", so the composite cannot tell a
    # complete fetch from a truncated one. A source whose server honours an
    # explicit ``[since, until]`` window and that walks it newest-first sets
    # ``reports_coverage = True`` and implements ``fetch_range``; the composite
    # then keeps a durable per-(symbol, source) fetched-through interval for it
    # (``sentiment_fetch_coverage``) instead of the newest-archived-document
    # high-water mark. Single-request feeds (RSS, StockTwits, ...) leave it
    # False: they cannot return older items anyway, so the document mark
    # cannot open a gap for them.
    reports_coverage: bool = False

    def fetch_range(
        self, symbol: str, since: datetime, until: datetime,
    ) -> Tuple[List[SentimentDocument], Optional[datetime]]:
        """Documents published in ``[since, until]``, plus how much of that
        range was fetched completely.

        The second value is the oldest instant ``c`` such that ``[c, until]``
        was fetched with no skipped or failed part (``c == since`` means the
        whole range), or ``None`` when not even the newest part completed.
        An EMPTY result that completed is complete: it reports ``since``.
        Never raises for network/parse failures (same contract as ``fetch``).
        Only sources with ``reports_coverage = True`` implement it.
        """
        raise NotImplementedError(f"{type(self).__name__} does not report fetch coverage")

    # Fetch pacing (2026-12-01). A source whose host rate-limits a per-symbol
    # request every cycle can ask the composite to request each symbol at most
    # once per ``min_refetch_interval()`` and at most ``max_symbols_per_cycle()``
    # symbols per ingestion cycle. ``None`` (the default) = every cycle, as
    # before. ``fetch_checked`` is ``fetch`` that can tell a failed request
    # (``None``: the symbol stays due) from a genuinely empty feed (``[]``).
    def min_refetch_interval(self) -> Optional[timedelta]:
        return None

    def max_symbols_per_cycle(self) -> int:
        return 0

    def fetch_checked(self, symbol: str, since: datetime) -> Optional[List[SentimentDocument]]:
        return self.fetch(symbol, since)

    def covered_through(self, symbol: str, until: datetime) -> datetime:
        """The newest instant the LAST ``fetch_range(symbol, ..., until)`` call
        actually covered: ``until`` unless the source served coverage that
        ends a little before it. The composite persists this, not ``until``, as
        the fetched-through mark, so what lies between is asked again next time
        and never skipped (batch review 14, br010)."""
        return until


# ---------------------------------------------------------------------------
# Financial Modeling Prep (FMP) — company news, opt-in primary source.
# ---------------------------------------------------------------------------
# ``publishedDate`` parsing (a naive US-Eastern-Time string, verified live
# 2026-08 -- see data/fmp_client.py::parse_news_published_date's docstring
# for the full cross-reference evidence) lives in data/fmp_client.py, not
# here: both this module and signals/news_catalyst.py need it, and
# sentiment_sources.py already imports FROM news_catalyst.py, so a copy
# living in either consumer risks a circular import via the other.


class FMPNewsSource(SentimentSource):
    """Wraps ``data.fmp_client.stock_news`` (``/news/stock``). Opt-in --
    only registered here, never active in ``SENTIMENT_SOURCES`` by default;
    an operator must both add ``"fmp_news"`` to ``SENTIMENT_SOURCES`` and set
    ``settings.FMP_NEWS_ENABLED=True`` (the ``FMP_API_KEY`` two-gate
    convention every other FMP feed in this codebase follows). No
    credibility metadata (FMP headlines carry no author/
    follower data) -- ``author_followers``/``account_age_days`` stay
    ``None``.

    Articles come from the persisted per-symbol news store
    (``data/fmp_news_store.py``) that the news catalyst signal shares: the
    store pages ``/news/stock`` only for what can have changed (bounded by
    ``FMP_NEWS_MAX_PAGES``), checking ``deadline_exceeded()`` before every
    page so a ``CompositeSentimentSource``-assigned wall-clock budget is
    respected (same seam ``GDELTSource`` uses), and each article is checked
    against ``[since, until]`` individually.
    Scoring goes through the batched ``score_headlines()`` path (one FinBERT
    forward pass for the whole page, not one call per headline), matching
    ``NewsCatalystSignal.pre_compute()``'s convention.
    """

    name = "fmp_news"
    # FMP serves ``from``/``to`` windows newest-first, so a pagination run cut
    # short (deadline, page cap, vendor error) still leaves a complete
    # ``[oldest article seen, until]``: the composite keeps a fetched-through
    # interval for this source and re-requests the older remainder later,
    # instead of the newest-archived-document mark skipping it for good.
    reports_coverage = True

    def __init__(self) -> None:
        self._through: Dict[str, datetime] = {}
        self._through_lock = threading.Lock()

    def covered_through(self, symbol: str, until: datetime) -> datetime:
        with self._through_lock:
            through = self._through.get(str(symbol).strip().upper())
        return until if through is None else min(until, through)

    def _note_through(self, symbol: str, through: Optional[datetime]) -> None:
        with self._through_lock:
            if through is None:
                self._through.pop(str(symbol).strip().upper(), None)
            else:
                self._through[str(symbol).strip().upper()] = through

    def fetch(self, symbol: str, since: datetime) -> List[SentimentDocument]:
        docs, _ = self.fetch_range(symbol, since, datetime.now(timezone.utc))
        return docs

    def fetch_range(
        self, symbol: str, since: datetime, until: datetime,
    ) -> Tuple[List[SentimentDocument], Optional[datetime]]:
        """Articles published in ``[since, until]`` plus fetch coverage (see
        ``SentimentSource.fetch_range``), served from the persisted per-symbol
        news store (``data/fmp_news_store.py``, FMP PR 3) that the news
        catalyst signal shares.

        The store first fetches only what can have changed since its stored
        coverage (one small newest-gap page once the window is stored, or
        nothing at all when the news catalyst fetched the symbol this cycle),
        so the composite's 24 h re-ask overlap costs nothing on the network.
        The reported coverage is the store's: its complete interval when that
        is current (``since`` itself when it reaches ``since``, as a complete
        walk did before), the part a walk cut by the deadline, the page cap or
        an FMP error reached, or ``None`` when nothing completed (FMP
        unavailable with nothing stored, no FMP key). The part older than
        ``NEWS_LOOKBACK_DAYS`` is not served on this plan and counts as
        covered (GDELT's floor rule).
        """
        try:
            from settings import settings as _settings

            if not getattr(_settings, "FMP_NEWS_ENABLED", False):
                return [], None
            if not getattr(_settings, "FMP_API_KEY", None):
                return [], None

            from data.fmp_news_store import get_news_store
            from signals.news_catalyst import (
                _distribution_to_signed,
                _get_finbert_pipeline,
                score_headlines,
            )

            now = datetime.now(timezone.utc)
            until = min(until, now)
            # Never ask further back than the headline signal's own window
            # (NEWS_LOOKBACK_DAYS), which FMP serves on this plan. A longer
            # ingestion window (SENTIMENT_INGESTION_LOOKBACK_DAYS=400 live)
            # made FMP refuse the `from` value for every symbol, so this
            # source returned nothing at all (review 2026-11-23).
            requested_since = since
            news_days = int(getattr(_settings, "NEWS_LOOKBACK_DAYS", 0) or 0)
            if news_days > 0:
                since = max(since, now - timedelta(days=news_days))
            if since > until:
                return [], requested_since

            # Coverage that ends within RECENT_FETCH_SECONDS of ``until`` (the
            # batched refresh a minute earlier) is served as it is, instead of
            # one incremental request per symbol every cycle (batch review 14,
            # br010). Nothing is lost: the stretch up to ``until`` is reported
            # through ``covered_through``, so the composite persists the
            # actually covered time and the next ingestion asks from there.
            from data import fmp_news_store as _fns

            grace = timedelta(seconds=float(_fns.RECENT_FETCH_SECONDS))
            required = until - grace
            self._note_through(symbol, None)
            window = get_news_store().ensure_fresh(
                symbol, since, now=now, deadline_exceeded=self.deadline_exceeded,
                require_through=required,
            )
            # [window.reached, window.complete_through] is complete in what the
            # store served; the contract here is [reached, covered_through].
            if (
                window.reached is None
                or window.complete_through is None
                or window.complete_through.timestamp() < int(required.timestamp())
            ):
                reached: Optional[datetime] = None
            elif window.reached <= since:
                reached = requested_since
            else:
                reached = min(window.reached, until)
            if reached is not None and window.complete_through is not None:
                self._note_through(symbol, min(window.complete_through, until))

            until_ts = until.timestamp()
            articles = [
                a for a in window.articles
                if isinstance(a.get("datetime"), (int, float)) and a["datetime"] <= until_ts
            ]
            if not articles:
                return [], reached

            pipeline = _get_finbert_pipeline() if _settings.FINBERT_ENABLED else None
            headlines = [str(a.get("headline", "")) for a in articles]
            scored = score_headlines(headlines, pipeline=pipeline)

            docs: List[SentimentDocument] = []
            for article, dist in zip(articles, scored):
                title = str(article.get("headline", ""))
                if not title:
                    continue
                as_of = datetime.fromtimestamp(float(article["datetime"]), tz=timezone.utc)
                if as_of < since:
                    continue
                score = max(-1.0, min(1.0, _distribution_to_signed(dist)))
                docs.append(SentimentDocument(
                    as_of=as_of, symbol=symbol.upper(), source_name=self.name,
                    text_content=title, raw_sentiment_score=score,
                ))
            return docs, reached
        except Exception as exc:
            logger.warning("FMPNewsSource.fetch(%s) failed: %s", symbol, exc)
            return [], None


# ---------------------------------------------------------------------------
# Yahoo Finance RSS — free, no auth.
# ---------------------------------------------------------------------------

# One module-level throttle + 429 cooldown for the Yahoo RSS host. Yahoo answers
# a per-symbol burst with HTTP 429 for every symbol; after N consecutive 429s we
# skip the host for a cooldown window (one WARNING, not one per symbol).
_YAHOO_RSS_MIN_INTERVAL_SECONDS = 0.25
_YAHOO_RSS_COOLDOWN_THRESHOLD = 3
_YAHOO_RSS_COOLDOWN_SECONDS = 300.0
_yahoo_rss_lock = threading.Lock()
_yahoo_rss_last_request_time: float = 0.0
_yahoo_rss_consecutive_429s: int = 0
_yahoo_rss_cooldown_until: float = 0.0
# How many times in a row the 429 cooldown has opened without Yahoo serving a
# request in between. The nth opening lasts ``300 * factor**(n-1)`` seconds
# capped at ``YAHOO_RSS_COOLDOWN_MAX_SECONDS``. While it is non-zero the host is
# on PROBATION once a cooldown expires: ONE probe request goes out, and a 429
# on it re-opens the (longer) cooldown at once instead of needing
# ``_YAHOO_RSS_COOLDOWN_THRESHOLD`` fresh 429s. In-memory only: the daemon is
# one long-lived process, so it outlives the hourly gaps between cycles.
_yahoo_rss_cooldown_trips: int = 0
_yahoo_rss_probe_in_flight: bool = False


def reset_yahoo_rss_limiter() -> None:
    """Clear the Yahoo RSS throttle clock and 429 cooldown (tests / fresh start)."""
    global _yahoo_rss_last_request_time, _yahoo_rss_consecutive_429s
    global _yahoo_rss_cooldown_until, _yahoo_rss_cooldown_trips
    global _yahoo_rss_probe_in_flight
    with _yahoo_rss_lock:
        _yahoo_rss_last_request_time = 0.0
        _yahoo_rss_consecutive_429s = 0
        _yahoo_rss_cooldown_until = 0.0
        _yahoo_rss_cooldown_trips = 0
        _yahoo_rss_probe_in_flight = False


def _yahoo_rss_acquire() -> Tuple[bool, bool]:
    """Return ``(admitted, claimed_probe)``. ``admitted`` False when the
    cooldown is open or a probation probe is already in flight (caller must
    skip the request); otherwise space this request at least the minimum
    interval after the last. ``claimed_probe`` True means the caller owns the
    probe slot and must call ``_yahoo_rss_release_probe`` when done."""
    global _yahoo_rss_last_request_time, _yahoo_rss_probe_in_flight
    with _yahoo_rss_lock:
        if _yahoo_rss_cooldown_until > time.monotonic():
            return False, False
        claimed = False
        if _yahoo_rss_cooldown_trips > 0:  # probation: a single probe at a time
            if _yahoo_rss_probe_in_flight:
                return False, False
            _yahoo_rss_probe_in_flight = True
            claimed = True
        elapsed = time.monotonic() - _yahoo_rss_last_request_time
        if elapsed < _YAHOO_RSS_MIN_INTERVAL_SECONDS:
            time.sleep(_YAHOO_RSS_MIN_INTERVAL_SECONDS - elapsed)
        _yahoo_rss_last_request_time = time.monotonic()
        return True, claimed


def _yahoo_rss_release_probe() -> None:
    global _yahoo_rss_probe_in_flight
    with _yahoo_rss_lock:
        _yahoo_rss_probe_in_flight = False


def _yahoo_rss_note_status(status: object) -> None:
    global _yahoo_rss_consecutive_429s, _yahoo_rss_cooldown_until
    global _yahoo_rss_cooldown_trips
    with _yahoo_rss_lock:
        if status == 429:
            if _yahoo_rss_cooldown_until > time.monotonic():
                return  # straggler that was in flight when the cooldown opened
            _yahoo_rss_consecutive_429s += 1
            on_probation = _yahoo_rss_cooldown_trips > 0
            if on_probation or _yahoo_rss_consecutive_429s >= _YAHOO_RSS_COOLDOWN_THRESHOLD:
                from settings import settings as _settings
                _yahoo_rss_cooldown_trips += 1
                seconds = _backoff_cooldown_seconds(
                    _YAHOO_RSS_COOLDOWN_SECONDS,
                    float(getattr(_settings, "YAHOO_RSS_COOLDOWN_BACKOFF_FACTOR", 2.0)),
                    float(getattr(_settings, "YAHOO_RSS_COOLDOWN_MAX_SECONDS", 21600.0)),
                    _yahoo_rss_cooldown_trips,
                )
                _yahoo_rss_cooldown_until = time.monotonic() + seconds
                logger.warning(
                    "Yahoo RSS returned HTTP 429 %d times in a row; skipping Yahoo "
                    "RSS for %.0fs (cooldown #%d in a row; other sentiment sources "
                    "are unaffected).",
                    _yahoo_rss_consecutive_429s, seconds, _yahoo_rss_cooldown_trips,
                )
                _yahoo_rss_consecutive_429s = 0
        else:
            _yahoo_rss_consecutive_429s = 0
            if isinstance(status, int) and 200 <= status < 400:
                # Yahoo served a request: trusted again, escalation restarts.
                _yahoo_rss_cooldown_trips = 0


class YahooRSSSource(SentimentSource):
    """Yahoo Finance per-symbol headline RSS feed. No credibility metadata."""

    name = "yahoo_rss"
    _FEED_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline"

    def min_refetch_interval(self) -> Optional[timedelta]:
        """``YAHOO_RSS_MIN_REFETCH_HOURS`` (default 24), ``None`` when 0 or
        unreadable (= fetch every cycle, the pre-2026-12 behaviour)."""
        try:
            from settings import settings as _settings
            hours = float(_settings.YAHOO_RSS_MIN_REFETCH_HOURS)
        except Exception:  # noqa: BLE001 - CONSTRAINT #6
            return None
        if not (hours > 0.0) or math.isinf(hours):
            return None
        return timedelta(hours=hours)

    def max_symbols_per_cycle(self) -> int:
        try:
            from settings import settings as _settings
            return max(0, int(_settings.YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE))
        except Exception:  # noqa: BLE001 - CONSTRAINT #6
            return 0

    def fetch(self, symbol: str, since: datetime) -> List[SentimentDocument]:
        return self.fetch_checked(symbol, since) or []

    def fetch_checked(self, symbol: str, since: datetime) -> Optional[List[SentimentDocument]]:
        """Documents for ``symbol``, ``[]`` for a feed with nothing new, ``None``
        when the request did not happen or failed (429 cooldown, HTTP error,
        parse error): the composite then leaves the symbol due."""
        try:
            from bs4 import BeautifulSoup
            admitted, probe = _yahoo_rss_acquire()
            if not admitted:
                logger.debug("YahooRSSSource.fetch(%s) skipped: 429 cooldown open.", symbol)
                return None
            try:
                resp = requests.get(
                    self._FEED_URL,
                    params={"s": symbol, "region": "US", "lang": "en-US"},
                    timeout=10,
                )
                _yahoo_rss_note_status(getattr(resp, "status_code", None))
            finally:
                if probe:
                    _yahoo_rss_release_probe()
            resp.raise_for_status()
            soup = BeautifulSoup(resp.content, "xml")
            docs: List[SentimentDocument] = []
            for item in soup.find_all("item"):
                title = item.title.get_text(strip=True) if item.title else ""
                if not title:
                    continue
                as_of = self._parse_pubdate(item.pubDate.get_text(strip=True) if item.pubDate else "")
                if as_of is None or as_of < since:
                    continue
                docs.append(SentimentDocument(
                    as_of=as_of, symbol=symbol.upper(), source_name=self.name,
                    text_content=title, raw_sentiment_score=self._score(title),
                ))
            return docs
        except Exception as exc:
            logger.warning("YahooRSSSource.fetch(%s) failed: %s", symbol, exc)
            return None

    @staticmethod
    def _parse_pubdate(raw: str) -> Optional[datetime]:
        if not raw:
            return None
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(raw)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None

    @staticmethod
    def _score(headline: str) -> float:
        from signals.news_catalyst import _score_headline
        return _score_headline(headline, None)  # lexicon fallback (no FinBERT here)


# ---------------------------------------------------------------------------
# GDELT shared rate limiter — ONE budget for BOTH GDELT consumers
# ---------------------------------------------------------------------------
# ``GDELTSource`` (mode=artlist, per-symbol tone documents) and
# ``GDELTVolumeSource`` (mode=timelinevol, per-sector article counts) hit the
# SAME host with the SAME undocumented courtesy budget. Two independently
# unthrottled clients in one process is exactly how a 429 storm starts, so
# both go through this single module-level limiter — mirroring the reason
# ``legacy/data/etf_holdings.py`` is required to reuse
# ``data/edgar_fundamentals.py``'s ``_throttle`` rather than open a second SEC
# client.
#
# Why this exists at all (the failure it fixes)
# ----------------------------------------------
# ``GDELTSource.fetch`` chunks a historical ``since`` into ``_CHUNK_DAYS``
# windows, so a LIVE per-cycle fetch (``since`` = yesterday) is one request
# and never revealed a problem — but a real multi-month backfill
# (``scripts/backfill_sentiment_history.py --months 6``) is ~26 windows per
# symbol fired back-to-back with no spacing. Across an operator universe that
# is hundreds of requests in a few minutes. Measured 2026-07-29 against a
# 33-symbol universe: GDELT answered HTTP 429 to substantially all of them, so
# the backfill burned wall-clock and archived essentially nothing while
# logging one warning per window.
#
# Measured again minutes later, after the throttle was added: GDELT had
# stopped 429-ing this host and started READ-TIMING-OUT instead, and a single
# 6-month symbol still took 262 s to archive zero documents — 26 windows x a
# 10 s timeout each. That is why bound 3 below counts consecutive FAILURES of
# any kind rather than 429s alone: from the caller's side "the host is
# refusing us" and "the host is not answering us" have identical cost and
# identical remedy, and a breaker that only recognised one of them fixed only
# half the outage.
#
# Three bounds, not one:
#   1. **Minimum spacing** (``GDELT_MIN_REQUEST_INTERVAL_SECONDS``) between
#      request ISSUANCE, lock held across the sleep — the same serialization
#      argument documented on ``edgar_fundamentals._throttle``: releasing
#      before sleeping lets every waiting thread compute the same gap and wake
#      together, which breaks the limit precisely when concurrency is added.
#   2. **Retry with exponential backoff** on a 429/5xx ONLY, honouring a
#      ``Retry-After`` header when the server sends one. A transport error is
#      deliberately not retried (an immediate retry of a read timeout just
#      times out again at full cost) and a 404 is a bad query, not an
#      overloaded host.
#   3. **Cooldown circuit breaker** — after ``GDELT_COOLDOWN_THRESHOLD``
#      CONSECUTIVE failed requests (429, 5xx, or transport error alike),
#      GDELT calls are SKIPPED outright (no sleep, no request) for
#      ``GDELT_COOLDOWN_SECONDS``. Without this, a host that is refusing or
#      ignoring us turns a long backfill into hours of guaranteed-failing
#      requests. Skipping fast is what lets the other sources
#      (EDGAR etc.) actually get their share of the wall-clock
#      budget. Requiring CONSECUTIVE failures is what keeps a single flaky
#      socket from opening it. Clearing is stricter than tripping: once the
#      cooldown expires by time, requests resume on PROBATION, where a single
#      failure re-opens it at once and only ``GDELT_COOLDOWN_CLEAR_SUCCESSES``
#      consecutive successes restore normal trust (see
#      ``_gdelt_note_success``).
#   4. **Cycle deadline** -- ``_gdelt_get(deadline=...)`` refuses to start a
#      throttle wait or retry sleep that would end past the caller's
#      wall-clock deadline (``GDELTDeadlineReached``), so the limiter's own
#      sleeps cannot overrun the sentiment-ingestion budget.
#
# Honesty note: GDELT publishes no hard rate-limit number, so the defaults
# below are a conservative choice, not a documented contract. They are
# settings precisely so an operator can tune them against observed behaviour.
# Setting ``GDELT_MIN_REQUEST_INTERVAL_SECONDS=0``, ``GDELT_MAX_RETRIES=0``
# and ``GDELT_COOLDOWN_THRESHOLD=0`` reproduces the pre-fix behaviour exactly.

# One URL constant for both consumers — the shared budget is per-HOST, so the
# endpoint they share is stated once rather than duplicated per class.
_GDELT_API_URL = "https://api.gdeltproject.org/api/v2/doc/doc"

# Two locks, never nested the wrong way round. ``_gdelt_throttle_lock`` is held
# ACROSS the min-interval sleep (it serializes request issuance), so nothing
# that must answer "is the breaker open?" may take it: that is
# ``_gdelt_state_lock``'s job (breaker state only, held for microseconds, never
# across a sleep, a request or a network wait; the small state-file write is
# the only I/O under it). Order when both are needed: throttle, then state.
_gdelt_throttle_lock = threading.Lock()
_gdelt_state_lock = threading.Lock()
_gdelt_last_request_time: float = 0.0
_gdelt_consecutive_failures: int = 0
_gdelt_cooldown_until: float = 0.0
_gdelt_cooldown_logged: bool = False
# Consecutive served responses since the last failure; only consulted while a
# tripped cooldown is on probation (see ``_gdelt_note_success``).
_gdelt_consecutive_successes: int = 0
# Escalation level: how many times in a row the cooldown has OPENED without the
# host being trusted again in between (cleared only when a probation ends by
# ``GDELT_COOLDOWN_CLEAR_SUCCESSES`` successes). The nth opening lasts
# ``base * factor**(n-1)`` capped at ``GDELT_COOLDOWN_MAX_SECONDS``
# (``_backoff_cooldown_seconds``). The daemon is one long-lived process, so
# this in-memory value outlives the hourly gaps between cycles.
_gdelt_cooldown_trips: int = 0
# True while one request is in flight on probation (cooldown expired, host not
# yet trusted): only that single probe may go out, the rest skip.
_gdelt_probe_in_flight: bool = False
# True once this process has read (or deliberately skipped reading) the
# persisted dead-host state; see ``_gdelt_load_persisted_locked``.
_gdelt_state_loaded: bool = False

# Fixed connect timeout for GDELT requests; the read timeout is the setting
# GDELT_REQUEST_TIMEOUT_SECONDS. urllib3 applies the CONNECT timeout to the TLS
# handshake as well as the TCP connect, and a handshake that runs out raises
# "Read timed out. (read timeout=<connect>)". Measured 2026-12-20 from the
# operator's Mac: TCP connect ~0.05 s but GDELT's TLS handshake 10-12.7 s, so
# the old 3 s cut off every request before a byte of the reply arrived (every
# GDELT failure logged since 2026-11-23 said "read timeout=3.0"). 20 s covers
# the measured handshake with room; the cooldown breaker, not this value, is
# what bounds the cost of a host that is not serving us (one probe per
# cooldown expiry; docs/known_issues/gdelt_persistent_429_cycle_budget_2026_12.md).
_GDELT_CONNECT_TIMEOUT_SECONDS = 20.0


def _gdelt_request_timeout() -> Tuple[float, float]:
    """``(connect, read)`` timeout tuple for one GDELT request."""
    from settings import settings as _settings
    try:
        read = float(getattr(_settings, "GDELT_REQUEST_TIMEOUT_SECONDS", 5.0))
    except (TypeError, ValueError):
        read = 5.0
    if not math.isfinite(read) or read <= 0:
        read = 5.0
    return (_GDELT_CONNECT_TIMEOUT_SECONDS, read)


# Connection reuse (2026-12-20). A bare ``requests.get`` opens a new TCP + TLS
# connection per call, and GDELT's TLS handshake takes 10-12 s, so a symbol's
# ~13 window requests spent minutes on handshakes. One ``requests.Session`` PER
# THREAD (a Session is not guaranteed thread-safe) keeps the connection alive
# between calls, the same pattern as ``data/fmp_client.py::_http_get``. Requests
# still pass the shared ``_gdelt_throttle`` limiter first.
_gdelt_http_local = threading.local()

# ``requests.get`` as captured at import. Many tests patch
# ``sentiment_sources.requests.get``; while it is not this original function the
# helper calls ``requests.get`` exactly as before, so those patches see every
# request and the session path is taken only for real traffic.
_ORIGINAL_REQUESTS_GET = requests.get


def _gdelt_http_get(params: Dict[str, Any], timeout: Any, deadline: Optional[float] = None) -> Any:
    """GET the GDELT DOC API over this thread's keep-alive Session. ``deadline``
    re-bounds the one stale-connection replay (batch review 31)."""
    if requests.get is not _ORIGINAL_REQUESTS_GET:
        return requests.get(_GDELT_API_URL, params=params, timeout=timeout)
    session = getattr(_gdelt_http_local, "session", None)
    reused = session is not None
    if session is None:
        session = _gdelt_http_local.session = requests.Session()
    try:
        return session.get(_GDELT_API_URL, params=params, timeout=timeout)
    except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout):
        raise
    except requests.exceptions.ConnectionError:
        # A pooled connection GDELT closed while idle fails on first reuse:
        # drop the session and replay ONCE on a fresh connection. A failure on
        # a brand-new session is a real connection problem and propagates.
        _gdelt_http_local.session = None
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass
        if not reused:
            raise
        # The replay re-clamps to the time left now (the first try used some of
        # it): it raises GDELTDeadlineReached rather than run past the deadline.
        timeout = _gdelt_timeout_within_deadline(timeout, deadline)
        session = _gdelt_http_local.session = requests.Session()
        return session.get(_GDELT_API_URL, params=params, timeout=timeout)


def _gdelt_timeout_within_deadline(timeout: Any, deadline: Optional[float]) -> Any:
    """``timeout`` with each part clamped to the time left before ``deadline``
    (monotonic; ``None`` = unbounded, returned unchanged). Raises
    ``GDELTDeadlineReached`` when less than the connect timeout is left: a
    request that cannot even finish its handshake in time is not started."""
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if isinstance(timeout, tuple) and len(timeout) == 2:
        connect, read = float(timeout[0]), float(timeout[1])
    else:
        connect = read = float(timeout)
    if not math.isfinite(remaining) or remaining < connect:
        raise GDELTDeadlineReached(
            f"GDELT request not started: {max(0.0, remaining):.1f}s left before the "
            f"deadline, under the {connect:.0f}s connect timeout"
        )
    # connect + read is capped at what is left (a zero read timeout is rejected
    # by urllib3, hence the 1 ms floor). urllib3 applies the connect timeout to
    # the TCP connect and the TLS handshake separately and the read timeout per
    # recv, so a request can still overrun by about one connect timeout.
    return (connect, max(0.001, min(read, remaining - connect)))


class GDELTUnavailable(Exception):
    """Raised internally when a GDELT request was skipped because the
    cooldown is open, or exhausted its retries against a 429/5xx.

    Named for the CONDITION (the host is not serving us) rather than for one
    cause of it: a run of read timeouts opens the same cooldown a run of 429s
    does, and callers take the same action either way. Callers convert this to
    ``[]``/``{}`` (CONSTRAINT #6) -- it never escapes this module."""


class GDELTCooldownOpen(GDELTUnavailable):
    """The request was skipped because the cooldown breaker is open. The one
    "cooldown active" WARNING already told the operator; the per-ticker
    consequence of it is logged at INFO so a cooldown does not emit one
    WARNING per symbol."""


class GDELTDeadlineReached(GDELTUnavailable):
    """The request (or its retry) was not attempted because the throttle wait
    or retry sleep would end at/after the caller's wall-clock deadline. Our
    own budget, not a host failure: it never counts toward the cooldown, and
    callers log it at INFO."""


def _backoff_cooldown_seconds(base: float, factor: float, cap: float, trips: int) -> float:
    """Length of the ``trips``-th consecutive cooldown: ``base * factor**(trips-1)``
    capped at ``cap``. A non-finite or non-positive ``base`` gives 0 (no
    cooldown); a ``factor`` below 1 is treated as 1 (no growth); the exponent
    is bounded so a long streak cannot overflow. A ``cap`` below ``base``
    never shortens the first cooldown below ``base``."""
    if not math.isfinite(base) or base <= 0.0:
        return 0.0
    if not math.isfinite(factor) or factor < 1.0:
        factor = 1.0
    if not math.isfinite(cap) or cap < base:
        cap = base
    exponent = min(max(0, int(trips) - 1), 64)
    try:
        value = base * (factor ** exponent)
    except OverflowError:
        return cap
    return min(cap, value)


def reset_gdelt_rate_limiter(*, keep_persisted: bool = False) -> None:
    """Clear the shared limiter's state (spacing clock, consecutive-429 count,
    cooldown, escalation level) AND the persisted dead-host state file. For
    tests and for a long-lived process that wants a fresh budget; never needed
    on the normal path.

    ``keep_persisted=True`` clears only the in-memory state and leaves the
    file, so the next call reloads it: exactly what a daemon restart does
    (used by the restart tests)."""
    global _gdelt_last_request_time, _gdelt_consecutive_failures
    global _gdelt_cooldown_until, _gdelt_cooldown_logged
    global _gdelt_consecutive_successes, _gdelt_cooldown_trips, _gdelt_probe_in_flight
    global _gdelt_state_loaded
    with _gdelt_throttle_lock:
        _gdelt_last_request_time = 0.0
    with _gdelt_state_lock:
        _gdelt_consecutive_failures = 0
        _gdelt_cooldown_until = 0.0
        _gdelt_cooldown_logged = False
        _gdelt_consecutive_successes = 0
        _gdelt_cooldown_trips = 0
        _gdelt_probe_in_flight = False
        if keep_persisted:
            _gdelt_state_loaded = False
        else:
            _gdelt_state_loaded = True  # nothing left to restore
            _gdelt_clear_persisted_locked()


# ---------------------------------------------------------------------------
# Persisted dead-host state (survives daemon restarts)
# ---------------------------------------------------------------------------
# The breaker's cooldown deadline and escalation level are in memory, so a
# daemon restart (a deploy, a crash, a launchd bounce) used to forget that the
# host had been dead for days: the first cycle after it re-discovered the
# outage the expensive way (``GDELT_COOLDOWN_THRESHOLD`` failed requests at up
# to 8 s each, plus retries) and the escalation started again from the base
# 300 s. The state is now mirrored to a small JSON file under
# ``settings.OUTPUT_DIR`` whenever the breaker opens, and read back once per
# process. It stores a WALL-CLOCK deadline (``time.time``): the in-memory
# deadline is ``time.monotonic``, which is meaningless in another process.
# Every failure here (unreadable, corrupt, wrong shape, unwritable) degrades to
# the in-memory behaviour: CONSTRAINT #6, the limiter must never crash a cycle.
_GDELT_STATE_FILENAME = "gdelt_cooldown_state.json"
_GDELT_STATE_VERSION = 1
# Test seam (``None`` = ``settings.OUTPUT_DIR``), same pattern as
# ``_gdelt_throttle_state_path_override``.
_gdelt_cooldown_state_path_override: Optional[Path] = None


def _gdelt_wall_time() -> float:
    """Wall-clock seconds (epoch). A function so tests can drive it."""
    return float(_wall_clock_time())


def _gdelt_cooldown_state_path() -> Path:
    if _gdelt_cooldown_state_path_override is not None:
        return _gdelt_cooldown_state_path_override
    from settings import settings as _settings
    return Path(str(_settings.OUTPUT_DIR)) / _GDELT_STATE_FILENAME


def _gdelt_clear_persisted_locked() -> None:
    """Remove the state file (breaker cleared). Never raises."""
    try:
        _gdelt_cooldown_state_path().unlink()
    except FileNotFoundError:
        pass
    except Exception as exc:  # unwritable dir, bad settings, ...
        logger.warning("GDELT cooldown state file could not be removed: %s", exc)


def _gdelt_persist_locked() -> None:
    """Mirror the breaker to the state file: written while it is tripped,
    removed when it is not. Atomic (temp + ``os.replace``). Never raises."""
    try:
        if _gdelt_cooldown_until <= 0.0:
            _gdelt_clear_persisted_locked()
            return
        remaining = _gdelt_cooldown_until - time.monotonic()
        now = _gdelt_wall_time()
        payload = {
            "version": _GDELT_STATE_VERSION,
            "cooldown_until_epoch": now + remaining,
            "trips": int(_gdelt_cooldown_trips),
            "consecutive_failures": int(_gdelt_consecutive_failures),
            "saved_at_epoch": now,
        }
        path = _gdelt_cooldown_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    except Exception as exc:
        logger.warning(
            "GDELT cooldown state could not be persisted (a restart will "
            "forget it): %s", exc,
        )


def _gdelt_load_persisted_locked() -> None:
    """Restore the persisted breaker once per process (first use). A missing,
    corrupt or implausible file leaves the in-memory state untouched. An
    already-expired deadline is restored as a tripped breaker ON PROBATION
    (one probe, escalation level kept): the host has not shown it recovered."""
    global _gdelt_state_loaded, _gdelt_cooldown_until, _gdelt_cooldown_trips
    global _gdelt_consecutive_failures
    if _gdelt_state_loaded:
        return
    _gdelt_state_loaded = True
    try:
        from settings import settings as _settings
        base = float(getattr(_settings, "GDELT_COOLDOWN_SECONDS", 300.0))
        cap = float(getattr(_settings, "GDELT_COOLDOWN_MAX_SECONDS", 21600.0))
        if int(getattr(_settings, "GDELT_COOLDOWN_THRESHOLD", 3)) <= 0 or not (
            math.isfinite(base) and base > 0.0
        ):
            return  # the breaker is switched off: nothing to restore
        try:
            raw = _gdelt_cooldown_state_path().read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != _GDELT_STATE_VERSION:
            raise ValueError("unrecognised state file layout")
        until_epoch = float(data["cooldown_until_epoch"])
        trips = int(data["trips"])
        failures = int(data.get("consecutive_failures", 0))
        if not math.isfinite(until_epoch) or trips < 1 or failures < 0:
            raise ValueError("implausible values in the state file")
        remaining = until_epoch - _gdelt_wall_time()
        if not math.isfinite(cap) or cap < base:
            cap = base
        # A deadline further out than the longest possible cooldown means the
        # wall clock moved (or the file is not ours): never park GDELT longer
        # than the configured cap because of it.
        remaining = min(remaining, cap)
        # ``> 0`` is what "tripped" means in memory, so an expired deadline is
        # kept as a tiny positive value, never 0.0 / negative.
        _gdelt_cooldown_until = max(time.monotonic() + remaining, 1e-6)
        _gdelt_cooldown_trips = min(trips, 64)
        _gdelt_consecutive_failures = failures
        logger.warning(
            "GDELT cooldown restored from %s: escalation level %d, %s. A "
            "restart does not reset a dead host's backoff.",
            _GDELT_STATE_FILENAME, _gdelt_cooldown_trips,
            f"{remaining:.0f}s left" if remaining > 0 else "expired (one probe next)",
        )
    except Exception as exc:
        logger.warning(
            "GDELT cooldown state file ignored (starting from the in-memory "
            "default): %s", exc,
        )


def _gdelt_breaker_tripped() -> bool:
    """True while the breaker is open OR on probation (tripped, not cleared).
    Takes only the short state lock, so it never waits behind a throttle sleep."""
    with _gdelt_state_lock:
        _gdelt_load_persisted_locked()
        return _gdelt_cooldown_until > 0.0


# Cross-process state-file path, monkeypatchable so tests never touch the real
# machine-shared LOCAL_DATA_ROOT (mirrors data/fmp_client.py's
# `_fmp_throttle_state_path_override` / data/edgar_fundamentals.py's
# `_edgar_throttle_state_path_override` -- see tests/test_fmp_client.py's
# `client_settings` fixture for the pattern this one mirrors exactly).
# `None` (the default) means "resolve from settings at call time".
_gdelt_throttle_state_path_override: Optional[Path] = None


def _gdelt_throttle_state_path() -> Path:
    if _gdelt_throttle_state_path_override is not None:
        return _gdelt_throttle_state_path_override
    from settings import settings as _settings
    return _settings.LOCAL_DATA_ROOT / "rate_limits" / "gdelt.state"


def _gdelt_throttle(
    min_interval: float,
    deadline: Optional[float] = None,
    skip_if_tripped: bool = False,
) -> None:
    """Space request ISSUANCE by at least ``min_interval`` seconds.

    ``deadline`` (``time.monotonic()`` scale, or ``None`` for unbounded):
    raises ``GDELTDeadlineReached`` -- without sleeping and without claiming
    a request slot -- when the in-process wait would end at/after it, or when
    it has already passed before the cross-process wait (whose length this
    process cannot know in advance).

    The lock is deliberately held across the sleep (see the section comment
    above). ``time.monotonic`` — not ``time.time`` — so an NTP step cannot
    make the elapsed gap go negative and skip the delay.

    This is the in-process layer only (threads within THIS process). A
    second, cross-process layer follows -- see
    data/cross_process_throttle.py's module docstring for why GDELT's
    courtesy budget is per-account (i.e. per SOURCE IP), not per-process,
    and why this repo's many concurrent git worktrees need both layers, not
    just this one -- the same reasoning data/fmp_client.py and
    data/edgar_fundamentals.py already apply to their own throttles
    (docs/module_efficiency_redundancy_audit.md's F8: this GDELT throttle
    was the one of the three missing this second layer).

    ``skip_if_tripped`` (callers that are NOT the probation probe): raise
    ``GDELTCooldownOpen`` instead of waiting for / sleeping through the slot
    when the breaker is, or becomes while this thread waits, tripped. A caller
    that was admitted before the breaker opened must not then sleep its
    spacing slot and issue a request the breaker would have refused: a skipped
    request costs ~0 s.
    """
    global _gdelt_last_request_time
    if min_interval <= 0:
        if skip_if_tripped and _gdelt_breaker_tripped():
            raise GDELTCooldownOpen("GDELT cooldown opened before the request")
        return
    with _gdelt_throttle_lock:
        if skip_if_tripped and _gdelt_breaker_tripped():
            raise GDELTCooldownOpen("GDELT cooldown opened while waiting for a request slot")
        now = time.monotonic()
        elapsed = now - _gdelt_last_request_time
        wait = min_interval - elapsed if elapsed < min_interval else 0.0
        if deadline is not None and now + wait >= deadline:
            raise GDELTDeadlineReached(
                f"GDELT throttle wait of {wait:.1f}s would pass the cycle deadline"
            )
        if wait > 0:
            time.sleep(wait)
        _gdelt_last_request_time = time.monotonic()

    if skip_if_tripped and _gdelt_breaker_tripped():
        raise GDELTCooldownOpen("GDELT cooldown opened while waiting for a request slot")
    if deadline is not None and time.monotonic() >= deadline:
        raise GDELTDeadlineReached("cycle deadline reached before the GDELT request")
    from data.cross_process_throttle import wait_turn
    wait_turn(_gdelt_throttle_state_path(), min_interval)
    if skip_if_tripped and _gdelt_breaker_tripped():
        raise GDELTCooldownOpen("GDELT cooldown opened while waiting for a request slot")


def _gdelt_in_cooldown() -> bool:
    """True when the limiter is inside a post-failure cooldown, so the caller
    must skip the request entirely rather than issue one that will almost
    certainly fail."""
    global _gdelt_cooldown_logged
    with _gdelt_state_lock:
        _gdelt_load_persisted_locked()
        if _gdelt_cooldown_until <= 0.0:
            return False
        remaining = _gdelt_cooldown_until - time.monotonic()
        if remaining <= 0:
            return False
        if not _gdelt_cooldown_logged:
            logger.warning(
                "GDELT cooldown active for another %.0fs after %d "
                "consecutive failed requests (429/5xx/transport); skipping "
                "GDELT calls until it expires (other sentiment sources are "
                "unaffected). Cooldown #%d in a row: each one that follows a "
                "failed probe lasts longer, up to GDELT_COOLDOWN_MAX_SECONDS.",
                remaining, _gdelt_consecutive_failures, _gdelt_cooldown_trips,
            )
            _gdelt_cooldown_logged = True
        return True


def _gdelt_note_failure(
    threshold: int,
    cooldown_seconds: float,
    backoff_factor: float = 1.0,
    max_cooldown_seconds: float = 0.0,
) -> None:
    """Record one failed request -- a 429, a 5xx, or a transport error, all
    of which mean the host is not serving us. Opens the cooldown once
    ``threshold`` CONSECUTIVE ones have been seen. Each opening that follows
    a previous one without the host being trusted in between lasts
    ``backoff_factor`` times longer (``cooldown_seconds`` is the first), up to
    ``max_cooldown_seconds`` (0 = no cap beyond the first duration)."""
    global _gdelt_consecutive_failures, _gdelt_cooldown_until, _gdelt_cooldown_logged
    global _gdelt_consecutive_successes, _gdelt_cooldown_trips
    with _gdelt_state_lock:
        _gdelt_load_persisted_locked()
        _gdelt_consecutive_failures += 1
        _gdelt_consecutive_successes = 0
        # ``_gdelt_cooldown_until > 0`` means the breaker has tripped and has
        # not yet been cleared -- either still open, or expired by time and on
        # probation. A failure on probation re-opens it immediately: the host
        # has not shown it is serving us again.
        now = time.monotonic()
        if _gdelt_cooldown_until > now:
            # A straggler: a request that was already in flight when the
            # cooldown opened and failed after it. It counts (above) but never
            # re-trips or extends: one burst of concurrent timeouts is ONE
            # failure episode, not an escalation 300 -> 600 -> 1200 in seconds.
            return
        on_probation = _gdelt_cooldown_until > 0.0
        if threshold > 0 and (_gdelt_consecutive_failures >= threshold or on_probation):
            _gdelt_cooldown_trips += 1
            _gdelt_cooldown_until = time.monotonic() + _backoff_cooldown_seconds(
                cooldown_seconds, backoff_factor, max_cooldown_seconds,
                _gdelt_cooldown_trips,
            )
            _gdelt_cooldown_logged = False
            _gdelt_persist_locked()


def _gdelt_note_success() -> None:
    """Record one served response.

    Always resets the consecutive-failure count. A tripped cooldown
    (``_gdelt_cooldown_until > 0``) is cleared only after
    ``GDELT_COOLDOWN_CLEAR_SUCCESSES`` consecutive successes:

    * While the cooldown is OPEN, requests are skipped, so a success can only
      come from a request already in flight when it opened (another thread);
      it counts toward clearing but does not shorten the open period unless
      the full count is reached.
    * Expiry stays by TIME (``_gdelt_in_cooldown`` returns False once
      ``GDELT_COOLDOWN_SECONDS`` pass). Requests then resume on probation:
      each success counts toward clearing, and any failure re-opens the
      cooldown at once (``_gdelt_note_failure``). Before this rule one lucky
      response in a 429 storm reset everything, and the storm then needed
      ``GDELT_COOLDOWN_THRESHOLD`` fresh failures -- each a full timeout or
      retry cycle -- to trip again.

    With the setting at 1 a single success clears, the old behaviour.
    """
    global _gdelt_consecutive_failures, _gdelt_cooldown_until, _gdelt_cooldown_logged
    global _gdelt_consecutive_successes, _gdelt_cooldown_trips
    from settings import settings as _settings
    try:
        needed = int(getattr(_settings, "GDELT_COOLDOWN_CLEAR_SUCCESSES", 2))
    except (TypeError, ValueError):
        needed = 2
    needed = max(1, needed)
    with _gdelt_state_lock:
        _gdelt_load_persisted_locked()
        _gdelt_consecutive_failures = 0
        _gdelt_consecutive_successes += 1
        if _gdelt_cooldown_until > 0.0 and _gdelt_consecutive_successes >= needed:
            _gdelt_cooldown_until = 0.0
            _gdelt_cooldown_logged = False
            _gdelt_persist_locked()  # cleared: removes the state file
        if _gdelt_cooldown_until <= 0.0:
            # Trusted again (no tripped cooldown, or this success just cleared
            # it): the escalation starts over from the base cooldown. A lone
            # success on probation does NOT reset it -- a flapping host that
            # answers once and then fails again must keep backing off.
            _gdelt_cooldown_trips = 0


def _gdelt_claim_probe() -> Tuple[bool, bool]:
    """Admit one request through a tripped breaker's PROBATION.

    Probation = the cooldown has expired by time but the host has not yet
    answered ``GDELT_COOLDOWN_CLEAR_SUCCESSES`` requests in a row. While one
    request is in flight on probation every other caller is refused (so a
    recovering-or-dead host costs ONE timeout per cooldown expiry, not one per
    concurrent worker). Returns ``(admitted, claimed)``: ``admitted`` False
    means a probe is already in flight (skip the request); ``claimed`` True
    means this caller now owns the probe slot and must call
    ``_gdelt_release_probe`` when its call ends. With no tripped breaker,
    ``(True, False)``: nothing is claimed.
    """
    global _gdelt_probe_in_flight
    with _gdelt_state_lock:
        _gdelt_load_persisted_locked()
        if _gdelt_cooldown_until <= 0.0:
            return True, False
        if _gdelt_probe_in_flight:
            return False, False
        # Re-check the cooldown under this lock (batch review 21 br005): the
        # caller's ``_gdelt_in_cooldown()`` ran under a separate acquisition,
        # and a probe that failed in between has re-opened the cooldown.
        if _gdelt_cooldown_until > time.monotonic():
            return False, False
        _gdelt_probe_in_flight = True
        return True, True


def _gdelt_release_probe() -> None:
    global _gdelt_probe_in_flight
    with _gdelt_state_lock:
        _gdelt_probe_in_flight = False


# Longest GDELT Retry-After wait honored per retry, in seconds.
_RETRY_AFTER_CAP_SECONDS = 30.0


def _gdelt_retry_after_seconds(resp: Any, fallback: float) -> float:
    """Seconds to wait before retrying, preferring the server's own
    ``Retry-After`` header over our computed backoff when it is present and
    parseable as a delta-seconds integer (the form GDELT/its CDN emits)."""
    try:
        raw = resp.headers.get("Retry-After")
    except Exception:
        return fallback
    if not raw:
        return fallback
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(value):
        return fallback
    # Capped: the retry sleep cannot be interrupted, and an uncapped server
    # value (e.g. Retry-After: 3600) would park this worker -- and the fetch
    # batch that joins it -- for that long (codebase review 2026-11-22).
    return min(_RETRY_AFTER_CAP_SECONDS, max(0.0, value))


def _gdelt_get(
    params: Dict[str, Any],
    *,
    timeout: Any = None,
    deadline: Optional[float] = None,
) -> Any:
    """Issue one throttled, retrying GET against the GDELT DOC API.

    Returns a successful ``requests.Response``. Raises ``GDELTUnavailable``
    when the request was skipped (cooldown open) or every retry was rate
    limited, and re-raises any other transport error for the caller's own
    try/except to convert into the empty result the ABC requires.

    ``timeout`` defaults to ``_gdelt_request_timeout()`` (20 s connect,
    ``GDELT_REQUEST_TIMEOUT_SECONDS`` read). ``deadline`` (monotonic scale;
    ``None`` = unbounded) makes the call raise ``GDELTDeadlineReached``
    instead of starting a throttle wait or retry sleep that would end at or
    past it.
    """
    if timeout is None:
        timeout = _gdelt_request_timeout()
    from settings import settings as _settings

    min_interval = float(getattr(_settings, "GDELT_MIN_REQUEST_INTERVAL_SECONDS", 5.0))
    max_retries = int(getattr(_settings, "GDELT_MAX_RETRIES", 2))
    backoff = float(getattr(_settings, "GDELT_RETRY_BACKOFF_SECONDS", 5.0))
    threshold = int(getattr(_settings, "GDELT_COOLDOWN_THRESHOLD", 3))
    cooldown = float(getattr(_settings, "GDELT_COOLDOWN_SECONDS", 300.0))
    backoff_factor = float(getattr(_settings, "GDELT_COOLDOWN_BACKOFF_FACTOR", 2.0))
    max_cooldown = float(getattr(_settings, "GDELT_COOLDOWN_MAX_SECONDS", 21600.0))

    if _gdelt_in_cooldown():
        raise GDELTCooldownOpen("GDELT cooldown is open; request skipped")
    admitted, claimed = _gdelt_claim_probe()
    if not admitted:
        raise GDELTCooldownOpen(
            "GDELT cooldown expired but a probe request is already in flight; "
            "request skipped"
        )
    try:
        return _gdelt_get_admitted(
            params, timeout, deadline, min_interval,
            # A probation probe is ONE request: its failure re-opens the
            # breaker, so a retry (and its backoff sleep) would only ever
            # extend the cost of asking a host that is still dead.
            0 if claimed else max_retries,
            backoff, threshold, cooldown, backoff_factor, max_cooldown,
            probe=claimed,
        )
    finally:
        if claimed:
            _gdelt_release_probe()


def _gdelt_get_admitted(
    params: Dict[str, Any],
    timeout: Any,
    deadline: Optional[float],
    min_interval: float,
    max_retries: int,
    backoff: float,
    threshold: int,
    cooldown: float,
    backoff_factor: float,
    max_cooldown: float,
    probe: bool = False,
) -> Any:
    """The request/retry loop of ``_gdelt_get`` once the breaker admitted it.

    ``probe`` = this caller owns the probation probe slot. Every other caller
    was admitted while the breaker was untripped and re-checks it once it has
    its spacing slot (``skip_if_tripped``): if it opened meanwhile the request
    is skipped, not issued."""
    last_exc: Optional[Exception] = None
    for attempt in range(max(0, max_retries) + 1):
        _gdelt_throttle(min_interval, deadline, skip_if_tripped=not probe)
        # The deadline also bounds the request itself, not only the waits.
        req_timeout = _gdelt_timeout_within_deadline(timeout, deadline)
        try:
            resp = _gdelt_http_get(params, req_timeout, deadline)
        except GDELTDeadlineReached:
            raise  # out of cycle time, not a GDELT failure: the breaker does not count it
        except Exception:
            # A transport error (read timeout / DNS / connection reset) is NOT
            # retried here -- an immediate retry of a timeout just times out
            # again at full cost -- but it DOES count toward the cooldown.
            # Measured 2026-07-29: GDELT stopped answering this host with 429s
            # and started read-timing-out instead, and a cooldown that only
            # counted 429s let a 26-window backfill grind through every window
            # at 10 s apiece for the same net-zero result the 429 storm gave.
            # The breaker's job is "stop asking a host that is not serving
            # us"; a RUN of consecutive timeouts satisfies that as squarely as
            # a run of 429s does. Requiring `threshold` CONSECUTIVE failures
            # is what keeps one flaky socket from opening it.
            _gdelt_note_failure(threshold, cooldown, backoff_factor, max_cooldown)
            raise
        # Only a DEFINITE 429/5xx is retried. A transport that exposes no
        # integer status (or none at all) falls through to raise_for_status(),
        # which stays the authority for every other error -- a 404 is a bad
        # query, not an overloaded host, and must not be retried into one.
        try:
            status = int(getattr(resp, "status_code", 200))
        except (TypeError, ValueError):
            status = 200
        if status == 429 or 500 <= status < 600:
            _gdelt_note_failure(threshold, cooldown, backoff_factor, max_cooldown)
            last_exc = GDELTUnavailable(f"GDELT returned HTTP {status}")
            if attempt >= max_retries or _gdelt_in_cooldown():
                break
            wait = _gdelt_retry_after_seconds(resp, backoff * (2 ** attempt))
            # The next attempt needs its connect timeout too: sleeping into a
            # window it would then refuse buys nothing (batch review 31).
            next_connect = float(timeout[0]) if isinstance(timeout, tuple) and len(timeout) == 2 else float(timeout)
            if deadline is not None and time.monotonic() + wait + next_connect >= deadline:
                logger.info(
                    "GDELT HTTP %d -- not retrying: the %.0fs backoff would "
                    "pass the cycle deadline.", status, wait,
                )
                raise GDELTDeadlineReached(
                    f"GDELT returned HTTP {status}; retry backoff would pass the deadline"
                )
            logger.info(
                "GDELT HTTP %d — retrying in %.0fs (attempt %d/%d).",
                status, wait, attempt + 1, max_retries,
            )
            if wait > 0:
                time.sleep(wait)
            continue
        resp.raise_for_status()
        _gdelt_note_success()
        return resp

    raise last_exc or GDELTUnavailable("GDELT request failed")


# ---------------------------------------------------------------------------
# GDELT — free, no auth, global news-tone database.
# ---------------------------------------------------------------------------

class GDELTSource(SentimentSource):
    """GDELT 2.0 DOC API -- free, no auth. Article-level tone as a proxy score.

    Historical backfill: GDELT's DOC API caps at ``_MAX_RECORDS_PER_CALL``
    (250) results per call, so a ``since`` more than a few days in the past
    is queried in ``_CHUNK_DAYS``-wide date-bounded windows
    (``startdatetime``/``enddatetime``) rather than one "most recent" call
    client-side-filtered by ``since`` -- that approach would silently return
    only today's newest articles for any backfill request, never genuine
    historical ones, since GDELT always sorts/caps before any date filtering
    happens on our end. Windows run NEWEST FIRST, from now back to
    ``max(since, now - _MAX_LOOKBACK_DAYS)``: when the budget, the deadline
    or the cooldown cuts a fetch short, what was collected is the most recent
    coverage (the part scoring actually reads), not the oldest. Each window
    is independently try/excepted (CONSTRAINT #6): one failed window is
    skipped, not fatal to the rest of the range. Capped at ``_MAX_WINDOWS``
    chunks as a safety bound against an unreasonably distant ``since``.

    Every request goes through the shared GDELT rate limiter above (throttle +
    retry + cooldown). Two consequences worth stating plainly: once the
    cooldown opens, the remaining windows of this call are ABANDONED rather
    than attempted -- a partial range is the honest outcome of a throttled
    backfill, and grinding through 20 more certain-429 windows would only
    starve the other sources of the cycle's wall-clock budget. And the
    throttle's sleeps count against that same budget, so ``fetch`` also
    honours ``self.deadline`` between windows (set by
    ``CompositeSentimentSource``) instead of overrunning it inside one source,
    and hands it to ``_gdelt_get`` so a throttle wait or retry sleep that
    would pass it is not started (``GDELTDeadlineReached``).
    """

    name = "gdelt"
    _MAX_RECORDS_PER_CALL = 250  # GDELT DOC API's own per-call ceiling
    _CHUNK_DAYS = 7
    _MAX_WINDOWS = 60  # safety bound (~14 months at 7-day chunks)
    # The GDELT DOC 2.0 API searches a rolling ~3-month window, so windows
    # older than this cannot return articles. A 400-day ingestion lookback
    # asked for ~57 windows per symbol, oldest first, so a slow host timed
    # out on windows that could never answer (review 2026-11-23).
    _MAX_LOOKBACK_DAYS = 90

    reports_coverage = True

    def fetch(self, symbol: str, since: datetime) -> List[SentimentDocument]:
        docs, _ = self.fetch_range(symbol, since, datetime.now(timezone.utc))
        return docs

    def fetch_range(
        self, symbol: str, since: datetime, until: datetime,
    ) -> Tuple[List[SentimentDocument], Optional[datetime]]:
        """Walk ``[since, until]`` in ``_CHUNK_DAYS`` windows, newest first.

        Coverage (see ``SentimentSource.fetch_range``): starts at ``until``
        and moves down to each window's start while every window so far
        completed. It stops moving at the first window that failed
        (``_fetch_window_checked`` -> ``None``; later windows are still
        fetched and their documents returned, but not claimed as covered)
        and at a deadline, cooldown or ``GDELTUnavailable`` break. A walk that
        reached the floor with no gap reports ``since``: the part of the range
        older than ``_MAX_LOOKBACK_DAYS`` is beyond what GDELT serves, so
        there is nothing more to fetch there. A window that returned the
        250-record cap counts as complete: GDELT serves no more for that
        query, and asking again returns the same cap.
        """
        now = datetime.now(timezone.utc)
        until = min(until, now)
        docs: List[SentimentDocument] = []
        floor = max(since, now - timedelta(days=self._MAX_LOOKBACK_DAYS))
        window_end = until
        covered_from = until
        contiguous = True
        windows = 0
        while window_end > floor and windows < self._MAX_WINDOWS:
            if self.deadline_exceeded():
                logger.warning(
                    "GDELTSource.fetch(%s): wall-clock budget reached after %d "
                    "window(s); returning the %d document(s) already collected "
                    "rather than overrunning the cycle budget.",
                    symbol, windows, len(docs),
                )
                break
            window_start = max(window_end - timedelta(days=self._CHUNK_DAYS), floor)
            try:
                window_docs = self._fetch_window_checked(symbol, window_start, window_end)
            except GDELTUnavailable as exc:
                logger.log(
                    logging.INFO
                    if isinstance(exc, (GDELTCooldownOpen, GDELTDeadlineReached))
                    else logging.WARNING,
                    "GDELTSource.fetch(%s): abandoning the remaining windows "
                    "after %d of them -- %s. %d document(s) collected from the "
                    "windows that completed.",
                    symbol, windows, exc, len(docs),
                )
                break
            if window_docs is None:
                contiguous = False
            else:
                docs.extend(window_docs)
                if contiguous:
                    covered_from = window_start
            window_end = window_start
            windows += 1
        if contiguous and window_end <= floor:
            return docs, since
        if covered_from < until:
            return docs, covered_from
        return docs, None

    def _fetch_window(
        self, symbol: str, window_start: datetime, window_end: datetime,
    ) -> List[SentimentDocument]:
        """Fetch one date-bounded window.

        Raises ``GDELTUnavailable`` -- and only that -- so ``fetch`` can
        abandon the rest of the range; every other failure is swallowed and
        returns ``[]`` (one bad window is not fatal to the others).
        """
        return self._fetch_window_checked(symbol, window_start, window_end) or []

    def _fetch_window_checked(
        self, symbol: str, window_start: datetime, window_end: datetime,
    ) -> Optional[List[SentimentDocument]]:
        """``_fetch_window`` that returns ``None`` instead of ``[]`` when a
        swallowed failure (bad JSON, HTTP 4xx, ...) means the window was NOT
        fetched, so ``fetch_range`` never claims it as covered."""
        try:
            resp = _gdelt_get(
                {
                    "query": symbol,
                    "mode": "artlist",
                    "format": "json",
                    "maxrecords": self._MAX_RECORDS_PER_CALL,
                    "sort": "datedesc",
                    "startdatetime": window_start.strftime("%Y%m%d%H%M%S"),
                    "enddatetime": window_end.strftime("%Y%m%d%H%M%S"),
                },
                timeout=_gdelt_request_timeout(),
                deadline=self.deadline,
            )
            payload = resp.json()
            docs: List[SentimentDocument] = []
            for article in payload.get("articles", []):
                title = article.get("title", "")
                if not title:
                    continue
                as_of = self._parse_seendate(article.get("seendate", ""))
                if as_of is None:
                    continue
                tone = article.get("tone")
                score = self._tone_to_score(tone) if tone is not None else None
                if score is None:
                    # Missing, non-finite or unparseable tone: score the headline
                    # instead of inventing a value (CONSTRAINT #4).
                    score = self._score(title)
                docs.append(SentimentDocument(
                    as_of=as_of, symbol=symbol.upper(), source_name=self.name,
                    text_content=title, raw_sentiment_score=score,
                ))
            return docs
        except GDELTUnavailable:
            # Deliberately NOT swallowed: `fetch` needs to distinguish "this
            # one window was malformed" from "the host is not serving us",
            # because only the latter makes the remaining windows pointless.
            raise
        except Exception as exc:
            logger.warning(
                "GDELTSource.fetch(%s) window [%s, %s] failed: %s",
                symbol, window_start.isoformat(), window_end.isoformat(), exc,
            )
            return None

    @staticmethod
    def _parse_seendate(raw: str) -> Optional[datetime]:
        # GDELT seendate format: "YYYYMMDDTHHMMSSZ"
        if not raw:
            return None
        try:
            return datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except Exception:
            return None

    @staticmethod
    def _tone_to_score(tone: Any) -> Optional[float]:
        """Scale a GDELT tone (roughly [-100, 100]) to [-1, 1], or ``None``.

        ``None`` means "no usable tone" (unparseable or non-finite), and the
        caller falls back to headline scoring. Finiteness is checked before
        the clamp because ``max(-1, min(1, nan))`` is ``1.0``.
        """
        try:
            value = float(tone)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        return max(-1.0, min(1.0, value / 10.0))

    @staticmethod
    def _score(text: str) -> float:
        from signals.news_catalyst import _score_headline
        return _score_headline(text, None)


# ---------------------------------------------------------------------------
# GDELT article-VOLUME (attention) proxy -- "Sector Heat Factor"
# ---------------------------------------------------------------------------
# Deliberately NOT a SentimentSource subclass: this produces a per-SECTOR
# daily article-COUNT time series, not per-document SentimentDocuments, so it
# sits outside the SentimentSource ABC hierarchy entirely -- a different KIND
# of feature (an aggregate attention proxy) rather than another fan-out
# document provider CompositeSentimentSource merges together.
#
# Rationale (Fu & Zhang 2024): abnormal news/comment VOLUME -- independent of
# tone/sentiment -- is itself a leading attention signal; a sector attracting
# unusually heavy coverage tends to see elevated retail/institutional
# attention shortly after, regardless of whether that coverage is bullish or
# bearish. Gaussian-smoothing the raw daily count series separates a genuine
# attention-regime shift from single-day news noise before it's used as
# "today's" heat value (see docs/signals/sector_heat_factor.md).
#
# Master gate: settings.SECTOR_HEAT_ENABLED (default False). The feature
# entry point below (compute_sector_heat_factors) checks the flag FIRST,
# before any network call is attempted -- False is a complete no-op.

class GDELTVolumeSource:
    """GDELT DOC 2.0 API `mode=timelinevol` -- article-volume time series for
    a free-text query, aggregated to one point per calendar day (UTC).

    One HTTP call per `fetch_daily_counts()` invocation (NOT one call per
    day in the window) -- `mode=timelinevol` returns the whole requested
    date range's series in a single response, unlike `GDELTSource`'s
    `mode=artlist` (which needs the windowed-backfill pattern in this file
    because `artlist` caps at 250 records/call). This keeps the per-cycle
    call count at exactly one call per distinct SECTOR
    (see `compute_sector_heat_factors()`), never per ticker -- an 11-GICS-
    sector universe costs at most 11 GDELT calls/cycle regardless of how
    many tickers are being tracked.

    Never raises (CONSTRAINT #6) -- any network/parse failure degrades to an
    empty series (``{}``), same dead-letter shape ``GDELTSource.fetch()``
    already uses for its own failure paths.
    """

    name = "gdelt_timelinevol"
    # Same host, same courtesy budget, same limiter as GDELTSource -- see the
    # "GDELT shared rate limiter" section above for why these two consumers
    # must not throttle independently. mode=timelinevol, not artlist.
    _API_URL = _GDELT_API_URL

    def fetch_daily_counts(
        self, query: str, since: datetime, until: Optional[datetime] = None,
        *, deadline: Optional[float] = None,
    ) -> Dict[str, float]:
        """Return ``{"YYYY-MM-DD": volume}`` for ``[since, until]`` (UTC),
        sorted ascending by date. ``until`` defaults to now.

        ``deadline`` (``time.monotonic()`` scale, ``None`` = unbounded) is
        passed to ``_gdelt_get``: a throttle wait, retry sleep or request
        that would run past it is not started, and the call returns ``{}``
        (batch review 31, br018).

        Causal by construction: ``until`` is the query's ``enddatetime`` sent
        to GDELT, so the API itself is never asked for anything past that
        instant -- no client-side filtering is relied on as the primary
        causality guarantee (see tests/test_sector_heat_lookahead.py). Any
        timeline point GDELT might still return dated after ``until`` (a
        malformed/buggy response) is defensively dropped -- belt-and-
        suspenders, not the primary guarantee.
        """
        _until = until or datetime.now(timezone.utc)
        try:
            resp = _gdelt_get(
                {
                    "query": query,
                    "mode": "timelinevol",
                    "format": "json",
                    "startdatetime": since.strftime("%Y%m%d%H%M%S"),
                    "enddatetime": _until.strftime("%Y%m%d%H%M%S"),
                },
                timeout=_gdelt_request_timeout(),
                deadline=deadline,
            )
            payload = resp.json()
        except Exception as exc:
            logger.log(
                logging.INFO if isinstance(exc, (GDELTCooldownOpen, GDELTDeadlineReached))
                else logging.WARNING,
                "GDELTVolumeSource.fetch_daily_counts(%r) failed: %s", query, exc,
            )
            return {}

        try:
            timeline = payload.get("timeline", [])
            points = timeline[0].get("data", []) if timeline else []
        except Exception as exc:
            logger.warning(
                "GDELTVolumeSource.fetch_daily_counts(%r) malformed response: %s", query, exc,
            )
            return {}

        daily: Dict[str, float] = {}
        incomplete: set[str] = set()
        for point in points:
            try:
                raw_date = str(point.get("date", ""))
            except AttributeError:
                continue
            as_of = self._parse_timeline_date(raw_date)
            if as_of is None or as_of > _until:
                continue  # defensive: never let a future-dated point leak in
            day_key = as_of.strftime("%Y-%m-%d")
            try:
                # A point with no value is malformed, not zero volume
                # (CONSTRAINT #4; batch review 21 br009).
                value = float(point["value"])
            except (TypeError, ValueError, KeyError):
                value = math.nan
            if not math.isfinite(value):
                # Any bad point makes its day a gap, never a partial sum
                # (batch review 22 br-A4).
                incomplete.add(day_key)
                continue
            # Sub-daily-resolution points (short spans return finer-grained
            # buckets than one/day) are summed into their calendar day.
            daily[day_key] = daily.get(day_key, 0.0) + value
        for day_key in incomplete:
            daily.pop(day_key, None)
        return dict(sorted(daily.items()))

    @staticmethod
    def _parse_timeline_date(raw: str) -> Optional[datetime]:
        # GDELT's timelinevol "date" field is undocumented-precise across
        # API versions; accept the formats actually observed (GDELT's own
        # dense YYYYMMDDHHMMSS, this module's YYYYMMDDTHHMMSSZ convention
        # used elsewhere, and a bare calendar date) rather than assume one.
        if not raw:
            return None
        for fmt in ("%Y%m%d%H%M%S", "%Y%m%dT%H%M%SZ", "%Y-%m-%d"):
            try:
                return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        return None


def _sector_gdelt_query(sector: str) -> str:
    """Free-text GDELT query representative of one GICS sector's financial
    news coverage. The quoted sector name plus 'sector stocks' framing keeps
    the match scoped to financial-news coverage of that sector rather than
    matching the bare word across all of GDELT's global-news index (e.g.
    "Energy" alone over-matches non-market world news)."""
    return f'"{sector}" sector stocks'


# Per-sector heat memo: (sector, lookback_days, sigma, ET date) ->
# (monotonic expiry, value). One GDELT timelinevol call per sector per cycle
# is the cost this saves: the smoothed daily-volume value barely moves within
# a day. Only finite computed values are stored, so a failed or empty sector
# is retried on the next call. Cleared by ``reset_sector_heat_cache()``.
_sector_heat_cache: Dict[Tuple[str, int, float, str], Tuple[float, float]] = {}
_sector_heat_cache_lock = threading.Lock()


def reset_sector_heat_cache() -> None:
    """Drop every memoized sector-heat value (tests; never needed in prod)."""
    with _sector_heat_cache_lock:
        _sector_heat_cache.clear()


def _sector_heat_cache_get(key: Tuple[str, int, float, str]) -> Optional[float]:
    with _sector_heat_cache_lock:
        entry = _sector_heat_cache.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if time.monotonic() >= expires_at:
            _sector_heat_cache.pop(key, None)
            return None
        return value


def _sector_heat_cache_put(
    key: Tuple[str, int, float, str], value: float, ttl_seconds: float,
) -> None:
    if ttl_seconds <= 0 or not math.isfinite(value):
        return
    with _sector_heat_cache_lock:
        _sector_heat_cache[key] = (time.monotonic() + ttl_seconds, value)


def compute_sector_heat_factors(
    sectors: List[str], *, now: Optional[datetime] = None,
    deadline: Optional[float] = None,
) -> Dict[str, float]:
    """Compute one Gaussian-smoothed "Sector Heat Factor" per distinct
    sector in ``sectors`` -- a GDELT article-volume attention proxy (Fu &
    Zhang 2024's news/comment-volume "heat" concept), aggregated per SECTOR
    (never per ticker -- see the module-section docstring's rate-limit
    framing above).

    Exactly ONE GDELT ``timelinevol`` call per distinct, non-empty,
    non-"Unknown" sector in ``sectors`` -- bounded by the small number of
    GICS sectors (single digits to ~11) typically present in a universe,
    never by ticker count.

    Wall-clock note: those calls now go through the shared GDELT limiter, so
    at the default ``GDELT_MIN_REQUEST_INTERVAL_SECONDS`` (5 s) a full
    11-sector universe adds ~55 s of throttle to a cycle that has
    ``SECTOR_HEAT_ENABLED`` turned on. No separate budget is imposed here
    because the loop is bounded at ~11 by construction (and the master gate
    defaults off); if the host is unresponsive the limiter's cooldown short-
    circuits the remaining sectors anyway, each returning ``{}``.

    ``deadline`` (``time.monotonic()`` scale, ``None`` = unbounded): once it
    has passed, no further GDELT call is started; a sector not reached is
    simply absent (NaN for the cycle). Each call also gets the deadline, so
    its throttle wait and request are clamped to it. Cache hits are served
    whatever the time. The pipeline passes
    ``SECTOR_HEAT_MAX_SECONDS_PER_CYCLE`` from the start of the block
    (batch review 31, br018: before, a slow GDELT could hold the step).

    Returns ``{}`` immediately, with NO network call, when
    ``settings.SECTOR_HEAT_ENABLED`` is False (master gate) or ``sectors``
    is empty -- this is the function every caller (pipeline/production_steps.py)
    must gate through; nothing upstream of this call makes a network request.

    A sector's absence from the returned dict (failed GDELT call, empty
    series, or an unsmoothable series) means "unavailable this cycle" --
    callers MUST map that to NaN, never a fabricated fallback value
    (CONSTRAINT #4). Never raises (CONSTRAINT #6) -- one sector's failure
    never blocks the others.

    Memoized per sector for ``SECTOR_HEAT_CACHE_TTL_SECONDS`` under
    ``(sector, lookback_days, sigma, US/Eastern date of now)`` -- ``now``
    when given, so a caller replaying a past date never reads today's value.
    A cache hit makes no GDELT call. Only real finite values are cached.
    """
    from settings import settings as _settings

    if not _settings.SECTOR_HEAT_ENABLED or not sectors:
        return {}

    import numpy as np
    from scipy.ndimage import gaussian_filter1d

    _now = now or datetime.now(timezone.utc)
    lookback_days = max(1, int(_settings.SECTOR_HEAT_LOOKBACK_DAYS))
    sigma = float(_settings.SECTOR_HEAT_SMOOTHING_SIGMA)
    since = _now - timedelta(days=lookback_days)

    try:
        cache_ttl = float(getattr(_settings, "SECTOR_HEAT_CACHE_TTL_SECONDS", 0.0))
    except (TypeError, ValueError):
        cache_ttl = 0.0
    if not math.isfinite(cache_ttl):
        cache_ttl = 0.0
    _now_utc = _now if _now.tzinfo is not None else _now.replace(tzinfo=timezone.utc)
    et_date = _now_utc.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")

    source = GDELTVolumeSource()
    heat: Dict[str, float] = {}
    distinct_sectors = sorted({
        str(s).strip() for s in sectors
        if s and str(s).strip() and str(s).strip().lower() != "unknown"
    })
    skipped_by_deadline: List[str] = []
    for sector in distinct_sectors:
        cache_key = (sector, lookback_days, sigma, et_date)
        if cache_ttl > 0:
            cached = _sector_heat_cache_get(cache_key)
            if cached is not None:
                heat[sector] = cached
                continue
        if deadline is not None and time.monotonic() >= deadline:
            skipped_by_deadline.append(sector)
            continue
        try:
            daily_counts = source.fetch_daily_counts(
                _sector_gdelt_query(sector), since, _now, deadline=deadline,
            )
            if not daily_counts:
                continue
            series = np.asarray(list(daily_counts.values()), dtype=float)
            if series.size == 0 or not np.all(np.isfinite(series)):
                continue
            smoothed = gaussian_filter1d(series, sigma=sigma)
            value = float(smoothed[-1])
            if not math.isfinite(value):
                continue
            heat[sector] = value
            _sector_heat_cache_put(cache_key, value, cache_ttl)
        except Exception as exc:
            logger.warning(
                "compute_sector_heat_factors: sector %r failed: %s", sector, exc,
            )
            continue
    if skipped_by_deadline:
        logger.info(
            "compute_sector_heat_factors: budget spent; %d sector(s) not queried "
            "this cycle (NaN): %s", len(skipped_by_deadline), ", ".join(skipped_by_deadline),
        )
    return heat
# Google News RSS — free, no auth, aggregator of many publishers' headlines.
# ---------------------------------------------------------------------------

class GoogleNewsRSSSource(SentimentSource):
    """Google News RSS search feed -- free, no auth.

    Query simplification (documented, not hidden): a bare ticker symbol
    (e.g. ``"AAPL"``) makes for a poor Google News search query on its own
    (ticker collisions, thin results). Rather than adding a symbol -> company
    -name resolution dependency (a new API call or lookup table) just to
    disambiguate, this source queries as ``f"{symbol} stock"`` -- a simple,
    dependency-free disambiguator that is good enough for headline-level
    sentiment, per the research that motivated this feature. This means
    results skew toward whatever Google's own relevance ranking considers
    "<TICKER> stock" news, not a precise company-name match.

    Time window: ``settings.GOOGLE_NEWS_LOOKBACK_WINDOW`` (default ``"7d"``)
    is appended to the query as Google News' own ``when:`` search operator
    (e.g. ``"AAPL stock when:7d"``) -- narrows the feed server-side, on top
    of (not instead of) this method's own client-side ``since`` filter.

    Opaque redirect links: every ``<link>`` in a Google News RSS response is
    an opaque ``news.google.com/rss/articles/...`` redirect token, NOT the
    publisher's real URL -- this defeats URL-based dedup entirely (there is
    no publisher URL to dedup on). The same story run by multiple outlets
    would otherwise be double-counted, so this source performs its own
    fuzzy-title dedup (``_normalize_title`` + Jaccard token-overlap
    similarity, see ``_fuzzy_dedup``) on the titles it parses, BEFORE
    documents are even returned from ``fetch()`` -- on top of (not instead
    of) the composite's own exact-text dedup in ``CompositeSentimentSource``.

    Capped at ``_MAX_ITEMS`` (~100) -- Google's own feed limit; there is no
    pagination parameter to request more than one page.

    No credibility metadata (Google News headlines carry no author/follower
    data) -- ``author_followers``/``account_age_days`` stay ``None``.
    """

    name = "google_news"
    _FEED_URL = "https://news.google.com/rss/search"
    _MAX_ITEMS = 100  # Google's own feed cap; no pagination exists
    _SIMILARITY_THRESHOLD = 0.8  # Jaccard token-overlap treated as "same story"

    def fetch(self, symbol: str, since: datetime) -> List[SentimentDocument]:
        try:
            from bs4 import BeautifulSoup
            from settings import settings as _settings

            window = (_settings.GOOGLE_NEWS_LOOKBACK_WINDOW or "7d").strip()
            query = f"{symbol} stock when:{window}" if window else f"{symbol} stock"
            resp = requests.get(
                self._FEED_URL,
                params={"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"},
                timeout=10,
            )
            resp.raise_for_status()
            soup = BeautifulSoup(resp.content, "xml")

            candidates: List[Dict[str, Any]] = []
            for item in soup.find_all("item")[: self._MAX_ITEMS]:
                title = item.title.get_text(strip=True) if item.title else ""
                if not title:
                    continue
                as_of = self._parse_pubdate(
                    item.pubDate.get_text(strip=True) if item.pubDate else ""
                )
                if as_of is None or as_of < since:
                    continue
                candidates.append({"title": title, "as_of": as_of})

            deduped = self._fuzzy_dedup(candidates)
            if not deduped:
                return []

            scores = self._score_batch([c["title"] for c in deduped])
            docs: List[SentimentDocument] = []
            for candidate, score in zip(deduped, scores):
                docs.append(SentimentDocument(
                    as_of=candidate["as_of"], symbol=symbol.upper(), source_name=self.name,
                    text_content=candidate["title"], raw_sentiment_score=score,
                ))
            return docs
        except Exception as exc:
            logger.warning("GoogleNewsRSSSource.fetch(%s) failed: %s", symbol, exc)
            return []

    @staticmethod
    def _parse_pubdate(raw: str) -> Optional[datetime]:
        if not raw:
            return None
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(raw)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None

    @staticmethod
    def _normalize_title(title: str) -> str:
        """Lowercase + collapse whitespace so trivial formatting differences
        between outlets (extra spaces, casing) don't defeat the similarity
        check below."""
        return re.sub(r"\s+", " ", title.strip().lower())

    @classmethod
    def _fuzzy_dedup(cls, candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Collapse near-duplicate titles (the same story syndicated/rewritten
        by multiple outlets) using Jaccard token-overlap similarity on
        normalized titles -- see the class docstring for why URL-based dedup
        cannot work here (every ``<link>`` is an opaque redirect token).
        Keeps the first occurrence of each cluster (candidates arrive in the
        feed's own order); O(n^2) over at most ``_MAX_ITEMS`` items, so this
        stays cheap.
        """
        kept: List[Dict[str, Any]] = []
        kept_token_sets: List[set] = []
        for candidate in candidates:
            tokens = set(cls._normalize_title(candidate["title"]).split())
            if not tokens:
                continue
            is_duplicate = False
            for existing_tokens in kept_token_sets:
                union = tokens | existing_tokens
                if not union:
                    continue
                jaccard = len(tokens & existing_tokens) / len(union)
                if jaccard >= cls._SIMILARITY_THRESHOLD:
                    is_duplicate = True
                    break
            if not is_duplicate:
                kept.append(candidate)
                kept_token_sets.append(tokens)
        return kept

    @staticmethod
    def _score_batch(titles: List[str]) -> List[float]:
        """Batch-score every headline from one ``fetch()`` call through
        ``signals.news_catalyst.score_headlines()`` -- PR417's batched entry
        point -- in a single call, rather than looping single-headline
        scoring, mirroring ``GDELTSource._score()``'s lazy import of
        ``signals.news_catalyst`` but calling the batched function directly
        since batching one fetch() call's headlines together is the whole
        point of the newly available path. Returns ``[]`` (never raises --
        CONSTRAINT #6) if scoring itself fails -- NOT a fabricated all-zero
        ("neutral") score list, which would be indistinguishable from a
        genuine neutral read (CONSTRAINT #4). ``fetch()``'s
        ``zip(deduped, scores)`` naturally drops the whole batch when this
        returns ``[]``, matching ``EdgarSource._fetch_fulltext``'s identical
        drop-the-batch-on-scoring-failure pattern.
        """
        if not titles:
            return []
        try:
            from signals.news_catalyst import (
                _distribution_to_signed,
                _get_finbert_pipeline,
                score_headlines,
            )
            from settings import settings as _settings

            pipeline = _get_finbert_pipeline() if _settings.FINBERT_ENABLED else None
            distributions = score_headlines(titles, pipeline=pipeline)
            return [
                max(-1.0, min(1.0, _distribution_to_signed(dist)))
                for dist in distributions
            ]
        except Exception as exc:
            logger.warning("GoogleNewsRSSSource: batch scoring failed: %s", exc)
            return []


# ---------------------------------------------------------------------------
# StockTwits — free, UNCREDENTIALED (no OAuth registration required).
# Comment-class source feeding the Review term's coverage.
# ---------------------------------------------------------------------------

class StockTwitsSource(SentimentSource):
    """StockTwits public per-symbol message-stream endpoint -- free, no
    credentials.

    Requires ``settings.STOCKTWITS_ENABLED`` (default ``False``) -- unlike
    EDGAR, there's no credential absence to gate on, so this
    is the source's own explicit opt-in. NOT in ``SENTIMENT_SOURCES``'s
    default fan-out list even when this flag is on -- an operator must add
    ``"stocktwits"`` to ``SENTIMENT_SOURCES`` themselves. Deliberately
    absent from ``_SOURCE_PRIORITY``: ``CompositeSentimentSource`` appends
    any unlisted source after the prioritized ones, correctly placing this
    noisier, least-established source last under budget pressure.

    Endpoint stability caveat (documented, not hidden): StockTwits has
    progressively tightened its public JSON endpoint over the past several
    years and may rate-limit or require authentication in some
    deployments. A 401/403/429/timeout/malformed-response degrades to
    ``[]`` -- this source is never load-bearing on its own. Verified against a
    captured fixture in tests, never a live call.

    Only ``author_handle``/``author_followers`` are populated when the
    response carries them; ``account_age_days`` stays ``None`` (StockTwits'
    stream response carries no account-age field) -- never fabricated
    (CONSTRAINT #4).
    """

    name = "stocktwits"
    _STREAM_URL = "https://api.stocktwits.com/api/2/streams/symbol/{symbol}.json"

    def fetch(self, symbol: str, since: datetime) -> List[SentimentDocument]:
        try:
            from settings import settings as _settings
            if not _settings.STOCKTWITS_ENABLED:
                return []
            resp = requests.get(
                self._STREAM_URL.format(symbol=symbol.upper()),
                headers={"Accept": "application/json"},
                timeout=10,
            )
            resp.raise_for_status()
            payload = resp.json()
            messages = payload.get("messages") or []
            docs: List[SentimentDocument] = []
            for msg in messages:
                body = msg.get("body", "")
                if not body:
                    continue
                as_of = self._parse_created_at(msg.get("created_at"))
                if as_of is None or as_of < since:
                    continue
                user = msg.get("user") or {}
                docs.append(SentimentDocument(
                    as_of=as_of, symbol=symbol.upper(), source_name=self.name,
                    text_content=body, raw_sentiment_score=self._score(body),
                    author_handle=user.get("username"),
                    author_followers=user.get("followers"),
                ))
            return docs
        except Exception as exc:
            logger.warning("StockTwitsSource.fetch(%s) failed: %s", symbol, exc)
            return []

    @staticmethod
    def _parse_created_at(raw: Optional[str]) -> Optional[datetime]:
        if not raw:
            return None
        try:
            # StockTwits timestamps, e.g. "2026-07-21T14:00:00Z".
            dt = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ")
            return dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None

    @staticmethod
    def _score(text: str) -> float:
        from signals.news_catalyst import _score_headline
        return _score_headline(text, None)


# ---------------------------------------------------------------------------
# SEC EDGAR — free, no auth, requires a compliant User-Agent.
# ---------------------------------------------------------------------------

_EDGAR_DATE_ONLY_STAMP_HOUR_ET = 20  # after the 16:00 close and the 17:30 EDGAR cutoff


def _edgar_filing_stamp(date_str: Any, acceptance: Any = None) -> Optional[datetime]:
    """UTC as-of timestamp for an EDGAR filing, never earlier than it was public.

    ``acceptance`` (the submissions feed's ``acceptanceDateTime``, e.g.
    ``2026-11-02T16:05:33.000Z``) is the moment the filing became public and is
    used when present. Its timezone is not verified: SEC index pages show
    acceptance times in Eastern time, and the feed may append ``Z`` to an ET
    wall clock. The wall clock is therefore read both as America/New_York and
    as UTC and the LATER instant is used, so the stamp can never precede
    publication whichever convention the feed uses (an ET reading is the later
    one for any US offset; batch review 13, br001). A date-only ``filingDate`` / EFTS ``file_date`` is
    stamped 20:00 America/New_York ON that date, not 00:00 UTC: midnight UTC is
    19:00/20:00 ET on the PREVIOUS day, i.e. before the filing existed, which
    leaks it into the prior session. Returns None when neither parses.
    """
    if isinstance(acceptance, str) and acceptance.strip():
        try:
            wall = datetime.strptime(acceptance.strip()[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            wall = None
        if wall is not None:
            as_utc = wall.replace(tzinfo=timezone.utc)
            as_et = wall.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
            return max(as_utc, as_et)
    if not date_str or not isinstance(date_str, str):
        return None
    try:
        day = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return None
    return day.replace(
        hour=_EDGAR_DATE_ONLY_STAMP_HOUR_ET, tzinfo=ZoneInfo("America/New_York")
    ).astimezone(timezone.utc)


class _EdgarDownloadSkipped(Exception):
    """Internal: a submissions download was not started (deadline / share)."""


class EdgarSource(SentimentSource):
    """SEC EDGAR recent-filings feed (8-K current reports) for a ticker, plus
    an opt-in full-text-search (EFTS) extension that also ingests 10-K/10-Q
    filing BODY text, not just 8-K headline descriptions.

    Requires ``EDGAR_USER_AGENT`` (SEC's fair-access policy); degrades to an
    empty result rather than send a non-compliant request. No credibility
    metadata -- filings have no author/follower concept.

    Full-text search additions (``settings.EDGAR_FULLTEXT_ENABLED``, default
    ``False``) -- completely inert until an operator opts in; the 8-K
    submissions-feed path above is byte-identical either way:

    * ``EDGAR_FULLTEXT_FORMS`` (default ``"8-K,10-K,10-Q"``) drives EFTS's
      own ``forms=`` filter, mirroring the ``SENTIMENT_SOURCES`` comma-
      separated fan-out convention.
    * ``EDGAR_FULLTEXT_CHUNK_TOKENS`` (default 512) bounds how many
      whitespace tokens land in one chunk of 10-K/10-Q body text before it
      is handed to FinBERT (whose own context window is 512 tokens --
      see ``signals/news_catalyst.py``'s pipeline construction).
    * Every document is stamped off the filing's OFFICIAL ``file_date``
      (EFTS response field) or ``filingDate`` (submissions feed) --
      never off wall-clock fetch time -- so a filing can never be
      attributed to the wrong trading day regardless of when this process
      happened to run (see the lookahead-safety test in
      ``tests/test_sentiment_sources.py``, mirroring
      ``tests/test_sentiment_pit_lookahead.py``'s style).
    * Chunks (and 8-K/other-form headline-style entries) from one
      ``fetch()`` call are scored together via
      ``signals.news_catalyst.score_headlines()``'s batched entry point
      (PR417) rather than one call per chunk.
    * Rate limiting reuses ``data/edgar_fundamentals.py``'s exact
      process-wide ``_throttle()`` (monotonic-clock sliding gap under a
      lock, ~10 req/s) rather than a second, independent throttle --
      SEC's fair-access limit is per-IP and aggregate across every EDGAR
      endpoint this process calls, so sharing one throttle keeps both
      modules' EDGAR traffic under the same budget instead of each
      independently believing it has the full 10 req/s to itself.
    * Every failure (EFTS network/HTTP error, malformed JSON, a filing
      whose body text can't be fetched, a throttle/import error) degrades
      to skipping just that piece of work -- never raises, never aborts
      the always-on 8-K path above it (CONSTRAINT #6).
    """

    name = "edgar"
    _TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
    _SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:0>10}.json"
    # Path casing matters: SEC's full-text search index is served ONLY at
    # the uppercase "/LATEST/" path -- lowercase 404s.
    _FULLTEXT_URL = "https://efts.sec.gov/LATEST/search-index"
    _MAX_FULLTEXT_HITS = 20        # safety bound on EFTS hits processed per fetch()
    _MAX_CHUNKS_PER_FILING = 20    # safety bound on chunks scored per filing

    def __init__(self) -> None:
        self._ticker_to_cik: Optional[Dict[str, str]] = None
        # NewsCatalyst fans fetch_and_archive out over a thread pool; the lazy
        # ticker->CIK map is built once under this lock, not once per worker.
        self._ticker_to_cik_lock = threading.Lock()
        # Per-cycle submissions-cache counters (summary line, see
        # ``CompositeSentimentSource.log_cycle_summary``). ``lookups`` minus
        # ``misses`` is the cache hits; a miss is then either downloaded or
        # skipped because the cycle deadline / the EDGAR share was spent.
        self._stats_lock = threading.Lock()
        self.reset_cycle_stats()

    def reset_cycle_stats(self) -> None:
        with self._stats_lock:
            self._stat_lookups = 0
            self._stat_misses = 0
            self._stat_downloads = 0
            self._stat_skipped = 0
            self._stat_errors = 0

    def cycle_stats(self) -> Dict[str, int]:
        with self._stats_lock:
            return {
                "hits": self._stat_lookups - self._stat_misses,
                "misses": self._stat_misses,
                "downloads": self._stat_downloads,
                "skipped": self._stat_skipped,
                "errors": self._stat_errors,
            }

    def _bump(self, attr: str) -> None:
        with self._stats_lock:
            setattr(self, attr, getattr(self, attr) + 1)

    def _download_skip_reason(self) -> Optional[str]:
        """Why a submissions download must not start now, or ``None``."""
        if self.deadline_exceeded():
            return "cycle deadline"
        if self.download_deadline is not None and time.monotonic() >= self.download_deadline:
            return "EDGAR download share"
        return None

    def fetch(self, symbol: str, since: datetime) -> List[SentimentDocument]:
        try:
            from data.edgar_fundamentals import _throttle
            from settings import settings as _settings
            if not _settings.EDGAR_USER_AGENT:
                return []
            headers = {"User-Agent": _settings.EDGAR_USER_AGENT}
            cik = self._lookup_cik(symbol, headers)
            if cik is None:
                return []
            # The submissions index is read through the on-disk cache shared with
            # the companyfacts filing check (data/edgar_disk_cache.py): one
            # download per symbol per SUBMISSIONS_SENTIMENT_TTL_SECONDS (4 h),
            # not one per hourly cycle. Every SEC request still takes a turn on
            # the one process-wide (and cross-process) EDGAR throttle; this
            # always-on path used to skip it
            # (docs/known_issues/edgar_sentiment_source_unthrottled_requests_2026_11.md).
            from data import edgar_disk_cache

            def _download(cik10: str) -> Any:
                # Cache miss. Past the cycle deadline or the EDGAR share of it
                # the download is not started (before the shared SEC throttle,
                # so the lock is never taken): the symbol gets no EDGAR
                # documents this cycle, an honest gap, and the next cycle
                # retries it. A cache HIT never reaches here.
                self._bump("_stat_misses")
                if self._download_skip_reason() is not None:
                    self._bump("_stat_skipped")
                    raise _EdgarDownloadSkipped()
                _throttle()
                # Checked again after the wait (batch review 23 br004): the
                # shared SEC throttle queues every worker, so a worker that
                # passed the check above can reach the front after the
                # deadline. It gives up its slot instead of downloading late.
                if self._download_skip_reason() is not None:
                    self._bump("_stat_skipped")
                    raise _EdgarDownloadSkipped()
                try:
                    resp = requests.get(
                        self._SUBMISSIONS_URL.format(cik=cik10), headers=headers, timeout=10,
                    )
                    resp.raise_for_status()
                    data = resp.json()
                except Exception:
                    # Counted so misses = downloaded + skipped + errors (br005);
                    # the failure itself is handled by the caller as before.
                    self._bump("_stat_errors")
                    raise
                self._bump("_stat_downloads")
                return data

            self._bump("_stat_lookups")
            try:
                payload = edgar_disk_cache.get_submissions(
                    cik, _download, edgar_disk_cache.SUBMISSIONS_SENTIMENT_TTL_SECONDS,
                )
            except _EdgarDownloadSkipped:
                return []
            if payload is None:
                return []
            recent = payload.get("filings", {}).get("recent", {})
            forms = recent.get("form", [])
            dates = recent.get("filingDate", [])
            descriptions = recent.get("primaryDocDescription", [])
            acceptances = recent.get("acceptanceDateTime", []) or []
            docs: List[SentimentDocument] = []
            for i, (form, date_str, desc) in enumerate(zip(forms, dates, descriptions)):
                if form != "8-K":
                    continue
                as_of = _edgar_filing_stamp(
                    date_str, acceptances[i] if i < len(acceptances) else None
                )
                if as_of is None:
                    continue
                if as_of < since:
                    continue
                # A blank description carries no text to score: skip the filing
                # rather than archive a made-up "<SYM> 8-K filing" string whose
                # lexicon score would count with institutional weight
                # (CONSTRAINT #4).
                text = desc.strip() if isinstance(desc, str) else ""
                if not text:
                    continue
                docs.append(SentimentDocument(
                    as_of=as_of, symbol=symbol.upper(), source_name=self.name,
                    text_content=text, raw_sentiment_score=self._score(text),
                ))
            # Opt-in EFTS full-text-search additions -- byte-identical
            # behavior above when EDGAR_FULLTEXT_ENABLED is False (the
            # default). Wrapped in its own try/except so a broken full-text
            # call degrades to "just the 8-K docs already collected", never
            # discards work the always-on path already did.
            if _settings.EDGAR_FULLTEXT_ENABLED:
                try:
                    docs.extend(self._fetch_fulltext(symbol, since, cik, headers, _settings))
                except Exception as exc:
                    logger.warning(
                        "EdgarSource: full-text search additions failed for %s: %s",
                        symbol, exc,
                    )
            return docs
        except Exception as exc:
            logger.warning("EdgarSource.fetch(%s) failed: %s", symbol, exc)
            return []

    def _lookup_cik(self, symbol: str, headers: Dict[str, str]) -> Optional[str]:
        mapping = self._ticker_to_cik
        if mapping is None:
            # Double-checked: the first thread downloads the multi-MB file; the
            # others wait and read the result instead of each downloading it.
            with self._ticker_to_cik_lock:
                mapping = self._ticker_to_cik
                if mapping is None:
                    from data import edgar_disk_cache
                    from data.edgar_fundamentals import _throttle
                    # One ticker map per day for the whole platform: a copy on
                    # disk (written by get_cik or by an earlier call here)
                    # replaces the multi-MB download.
                    disk_map = edgar_disk_cache.read_cik_map()
                    if disk_map:
                        mapping = {t: str(int(c)) for t, c in disk_map.items()}
                        self._ticker_to_cik = mapping
                        return mapping.get(symbol.upper())
                    try:
                        _throttle()
                        resp = requests.get(self._TICKERS_URL, headers=headers, timeout=10)
                        resp.raise_for_status()
                        payload = resp.json()
                        mapping = {
                            entry["ticker"].upper(): str(entry["cik_str"])
                            for entry in payload.values()
                        }
                    except Exception as exc:
                        logger.warning("EdgarSource: Failed to fetch CIK mapping: %s", exc)
                        stale_map = edgar_disk_cache.read_cik_map(allow_stale=True)
                        if not stale_map:
                            return None
                        mapping = {t: str(int(c)) for t, c in stale_map.items()}
                    else:
                        edgar_disk_cache.write_cik_map(edgar_disk_cache.cik_map_from_payload(payload))
                    self._ticker_to_cik = mapping
        return mapping.get(symbol.upper())

    @staticmethod
    def _score(text: str) -> float:
        from signals.news_catalyst import _score_headline
        return _score_headline(text, None)

    # -- Full-text search (EFTS) additions -----------------------------

    def _fetch_fulltext(
        self,
        symbol: str,
        since: datetime,
        cik: str,
        headers: Dict[str, str],
        settings_obj: Any,
    ) -> List[SentimentDocument]:
        """EFTS keyword/form/date-filtered search, plus 10-K/10-Q body-text
        ingestion for matched filings of those form types. Other matched
        form types (e.g. 8-K, when included in ``EDGAR_FULLTEXT_FORMS``) and
        10-K/10-Q hits whose body cannot be fetched are skipped: no
        synthesized text is ever scored, and the always-on submissions-feed
        path already covers 8-K text.
        """
        forms = [f.strip().upper() for f in settings_obj.EDGAR_FULLTEXT_FORMS.split(",") if f.strip()]
        if not forms:
            return []
        try:
            hits = self._efts_search(symbol, cik, since, forms, headers)
        except Exception as exc:
            logger.warning("EdgarSource: EFTS search failed for %s: %s", symbol, exc)
            return []
        if not hits:
            return []

        chunk_tokens = max(1, int(settings_obj.EDGAR_FULLTEXT_CHUNK_TOKENS))
        texts: List[str] = []
        stamps: List[datetime] = []

        for hit in hits[: self._MAX_FULLTEXT_HITS]:
            form = (hit.get("form") or "").upper()
            # Leakage-safe timestamping: derived from EFTS's own official
            # `file_date` field -- never from wall-clock fetch time.
            as_of = self._parse_filing_date(hit.get("file_date"))
            if as_of is None or as_of < since:
                continue
            entity_name = hit.get("entity_name") or symbol
            if form in ("10-K", "10-Q"):
                body_text = ""
                try:
                    body_text = self._fetch_filing_text(cik, hit, headers)
                except Exception as exc:
                    logger.warning(
                        "EdgarSource: filing text fetch failed for %s %s: %s",
                        symbol, form, exc,
                    )
                if not body_text:
                    # No body text -> nothing real to score: skip the filing
                    # rather than score a synthesized "<entity> <form> filing"
                    # string (CONSTRAINT #4; the 8-K path refuses this too).
                    continue
                for chunk in self._chunk_text(body_text, chunk_tokens)[: self._MAX_CHUNKS_PER_FILING]:
                    texts.append(chunk)
                    stamps.append(as_of)
            # Other forms (e.g. 8-K) have no body fetched here and the always-on
            # submissions-feed path already covers 8-K text; a synthesized
            # "<entity> <form> filing" headline would be scored as if real, so
            # they are skipped.

        if not texts:
            return []

        try:
            from signals.news_catalyst import (
                _distribution_to_signed,
                _get_finbert_pipeline,
                score_headlines,
            )
            pipeline = _get_finbert_pipeline() if settings_obj.FINBERT_ENABLED else None
            scored = score_headlines(texts, pipeline=pipeline)
        except Exception as exc:
            logger.warning("EdgarSource: batch scoring failed for %s: %s", symbol, exc)
            return []

        docs: List[SentimentDocument] = []
        for text, as_of, dist in zip(texts, stamps, scored):
            signed = max(-1.0, min(1.0, _distribution_to_signed(dist)))
            docs.append(SentimentDocument(
                as_of=as_of, symbol=symbol.upper(), source_name=self.name,
                text_content=text, raw_sentiment_score=signed,
            ))
        return docs

    def _efts_search(
        self,
        symbol: str,
        cik: str,
        since: datetime,
        forms: List[str],
        headers: Dict[str, str],
    ) -> List[Dict[str, Any]]:
        """One EFTS full-text-search call, form/date/CIK-filtered.

        Reuses ``data/edgar_fundamentals.py``'s exact ``_throttle()`` (see
        that module -- monotonic sliding gap held across a lock, ~10 req/s)
        so this endpoint shares the same process-wide SEC rate budget as
        the fundamentals backfill, instead of each independently assuming
        it owns the full 10 req/s.
        """
        from data.edgar_fundamentals import _throttle

        now = datetime.now(timezone.utc)
        params = {
            "q": symbol,
            "forms": ",".join(forms),
            "ciks": cik,
            "dateRange": "custom",
            "startdt": since.strftime("%Y-%m-%d"),
            "enddt": now.strftime("%Y-%m-%d"),
        }
        _throttle()
        try:
            resp = requests.get(self._FULLTEXT_URL, headers=headers, params=params, timeout=10)
            resp.raise_for_status()
            payload = resp.json()
            return self._parse_fulltext_hits(payload)
        except Exception as exc:
            logger.warning("EdgarSource: EFTS search request failed: %s", exc)
            return []

    @staticmethod
    def _parse_fulltext_hits(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Parse EFTS's ElasticSearch-shaped response into a flat list of
        ``{form, file_date, entity_name, doc_id}`` dicts. Any single
        malformed hit is skipped rather than aborting the whole batch."""
        hits = (payload.get("hits") or {}).get("hits") or []
        parsed: List[Dict[str, Any]] = []
        for h in hits:
            try:
                src = h.get("_source", {}) or {}
                form = src.get("form") or next(iter(src.get("root_forms") or []), None)
                display_names = src.get("display_names") or []
                parsed.append({
                    "form": form,
                    "file_date": src.get("file_date"),
                    "entity_name": display_names[0] if display_names else "",
                    "doc_id": h.get("_id", ""),
                })
            except Exception:
                continue
        return parsed

    @staticmethod
    def _parse_filing_date(date_str: Optional[str]) -> Optional[datetime]:
        # EFTS gives a date only: stamp it after the ET close (lookahead-safe).
        return _edgar_filing_stamp(date_str)

    @staticmethod
    def _filing_document_url(cik: str, hit: Dict[str, Any]) -> Optional[str]:
        """Build the filing document URL from an EFTS hit's ``_id``, which
        is shaped ``"{accession-no-dashes-included}:{primary-doc-filename}"``.
        """
        doc_id = hit.get("doc_id", "") or ""
        if ":" not in doc_id:
            return None
        adsh, filename = doc_id.split(":", 1)
        if not adsh or not filename:
            return None
        accession_no_dashes = adsh.replace("-", "")
        try:
            cik_no_leading_zeros = str(int(cik))
        except (TypeError, ValueError):
            return None
        return (
            f"https://www.sec.gov/Archives/edgar/data/"
            f"{cik_no_leading_zeros}/{accession_no_dashes}/{filename}"
        )

    def _fetch_filing_text(self, cik: str, hit: Dict[str, Any], headers: Dict[str, str]) -> str:
        """Fetch one filing's primary document and return plain text.
        Empty string (never raises) when the URL can't be built or the
        request fails -- the caller degrades to a headline-style stand-in.
        """
        from data.edgar_fundamentals import _throttle

        url = self._filing_document_url(cik, hit)
        if not url:
            return ""
        _throttle()
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            resp.raise_for_status()
            return self._extract_filing_text(resp.text)
        except Exception as exc:
            logger.warning("EdgarSource: Document text fetch failed: %s", exc)
            return ""

    @staticmethod
    def _extract_filing_text(html: str) -> str:
        """Strip HTML to plain text for scoring.

        Tradeoff (documented, not hidden): cheaply and robustly isolating
        MD&A (Item 7) / Risk Factors (Item 1A) sections across the wide
        variety of 10-K/10-Q HTML structures filers use is fragile --
        section headers are inconsistently marked up (bold text, table
        cells, plain paragraphs with no anchor), and a broken extraction
        would silently DROP real content rather than fail loudly. This
        method therefore falls back to the filing's FULL text as an
        always-available baseline, and only opportunistically narrows to
        Item 7/1A via a permissive regex (``_narrow_to_key_sections``) when
        those markers ARE cleanly present -- narrowing is a bonus, never a
        requirement for the pipeline to produce a result.
        """
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(["script", "style"]):
                tag.decompose()
            text = soup.get_text(separator=" ", strip=True)
        except Exception:
            text = html
        narrowed = EdgarSource._narrow_to_key_sections(text)
        return narrowed or text

    @staticmethod
    def _narrow_to_key_sections(text: str) -> str:
        """Best-effort MD&A / Risk Factors isolation via a permissive regex
        search for "Item 1A"/"Item 7" markers. Returns ``""`` (NOT the full
        text) when neither marker is found cleanly, so the caller's
        fallback-to-full-text path stays the honest default rather than a
        silently truncated/wrong slice."""
        starts = []
        for pattern in (r"Item\s*1A[.\s]", r"Item\s*7[.\s]"):
            m = re.search(pattern, text, flags=re.IGNORECASE)
            if m:
                starts.append(m.start())
        if not starts:
            return ""
        start = min(starts)
        # MD&A/Risk Factors sections run pages, not the whole filing;
        # chunking happens downstream regardless of this cap.
        return text[start:start + 50000]

    @staticmethod
    def _chunk_text(text: str, chunk_tokens: int) -> List[str]:
        """Split ``text`` into whitespace-token chunks of at most
        ``chunk_tokens`` tokens each -- a simple, dependency-free
        approximation of FinBERT's wordpiece tokenizer, good enough to stay
        comfortably under the model's 512-token context window. The
        pipeline's own ``truncation=True, max_length=512`` (see
        ``signals/news_catalyst.py``'s ``_get_finbert_pipeline``) is a
        second line of defense against any undercount."""
        if not text:
            return []
        words = text.split()
        if not words:
            return []
        return [
            " ".join(words[i:i + chunk_tokens])
            for i in range(0, len(words), chunk_tokens)
        ]


# ---------------------------------------------------------------------------
# Composite fan-out
# ---------------------------------------------------------------------------

# Unknown SENTIMENT_SOURCES names already warned about in this process.
_UNKNOWN_SOURCES_WARNED: set = set()

_SOURCE_REGISTRY: Dict[str, Type[SentimentSource]] = {
    "fmp_news": FMPNewsSource,
    "yahoo_rss": YahooRSSSource,
    "gdelt": GDELTSource,
    "google_news": GoogleNewsRSSSource,
    "edgar": EdgarSource,
    "stocktwits": StockTwitsSource,
}


def _covered_through(source: Any, symbol: str, now: datetime) -> datetime:
    """What the source's last ``fetch_range`` covered, never later than ``now``
    and never missing: a source without the hook (or a failing one) covered
    through ``now`` as before."""
    try:
        through = source.covered_through(symbol, now)
        if isinstance(through, datetime) and through.tzinfo is not None:
            return min(through, now)
    except Exception:  # noqa: BLE001
        pass
    return now


class CompositeSentimentSource:
    """Fans out to every enabled source (``settings.SENTIMENT_SOURCES``),
    applies shared preprocessing (trading-day roll, dedup, optional
    desentencize), and archives to ``sentiment_ingestion_audit`` when
    ``settings.SENTIMENT_AUDIT_ENABLED``.

    Unlike ``data.market_data.CompositeProvider`` (selects ONE backend), this
    fans OUT -- every enabled source's documents are merged (deduplicated),
    not compared/selected between.
    """

    def __init__(self, sources: Optional[Dict[str, SentimentSource]] = None) -> None:
        self._sources = sources if sources is not None else self._build_enabled_sources()
        # Guards the per-cycle counters below: news_catalyst fetches symbols
        # in parallel, and these are read-modify-write.
        self._state_lock = threading.Lock()
        self._documents_this_cycle = 0
        self._consecutive_failures: Dict[str, int] = {}
        self._tripped_sources: set = set()
        self._cycle_deadline: Optional[float] = None
        self._deadline_logged = False
        self._edgar_download_deadline: Optional[float] = None
        self._cycle_started: Optional[float] = None
        self._summary_logged = False
        self._attempted: Dict[str, int] = {}
        self._docs_by_source: Dict[str, int] = {}
        self._deadline_skipped_symbols = 0
        # Per-(SYMBOL, source_name) newest archived as_of, loaded lazily once
        # per cycle (``reset_cycle`` clears it). ``None`` = not loaded yet.
        self._high_water_marks: Optional[Dict[Tuple[str, str], datetime]] = None
        # Per-(SYMBOL, source_name) fetched-through interval for sources with
        # ``reports_coverage`` (``sentiment_fetch_coverage``), loaded lazily
        # once per cycle; updated in place when ``fetch_and_archive`` persists
        # a new interval. ``None`` = not loaded yet.
        self._fetch_coverage: Optional[Dict[Tuple[str, str], Tuple[datetime, datetime]]] = None
        # Per-cycle pacing state of the sources that ask for it
        # (``SentimentSource.min_refetch_interval``): requests started this
        # cycle per source, and the symbols ``plan_cycle`` allowed (stalest
        # first). Cleared by ``reset_cycle``.
        self._paced_attempts: Dict[str, int] = {}
        self._paced_plan: Dict[str, set] = {}
        # br15-003: when a paced request last FAILED per (symbol, source), kept
        # across cycles (not cleared by ``reset_cycle``). Ordering only: a name
        # that keeps failing stays due but sorts behind never-fetched and older
        # names, so it cannot take every capped slot forever.
        self._paced_failed_at: Dict[Tuple[str, str], datetime] = {}

    @staticmethod
    def _build_enabled_sources() -> Dict[str, SentimentSource]:
        from settings import settings as _settings
        enabled_names = [
            n.strip().lower() for n in _settings.SENTIMENT_SOURCES.split(",") if n.strip()
        ]
        sources: Dict[str, SentimentSource] = {}
        for name in enabled_names:
            cls = _SOURCE_REGISTRY.get(name)
            if cls is None:
                # Once per process per name, naming the valid ones, so a typo
                # or a source this build has no client for (the live .env
                # listed `reddit`) is obvious instead of repeating each cycle.
                if name not in _UNKNOWN_SOURCES_WARNED:
                    _UNKNOWN_SOURCES_WARNED.add(name)
                    logger.warning(
                        "CompositeSentimentSource: unknown source %r in "
                        "SENTIMENT_SOURCES is ignored (no such source; valid: %s). "
                        "Remove it from SENTIMENT_SOURCES.",
                        name, ", ".join(sorted(_SOURCE_REGISTRY)),
                    )
                continue
            try:
                sources[name] = cls()
            except Exception as exc:
                logger.warning(
                    "CompositeSentimentSource: failed to construct source %r: %s",
                    name, exc,
                )
        return sources

    def reset_cycle(self) -> None:
        """Reset the per-cycle document budget, circuit breaker, and
        wall-clock ceiling. Call once per orchestrator cycle before
        iterating symbols."""
        from settings import settings as _settings
        self._documents_this_cycle = 0
        self._consecutive_failures = {}
        self._tripped_sources = set()
        self._deadline_logged = False
        self._cycle_started = time.monotonic()
        budget_seconds = float(_settings.SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE)
        self._cycle_deadline = self._cycle_started + budget_seconds
        try:
            share = float(_settings.SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE)
        except (TypeError, ValueError):
            share = 0.5
        if not (math.isfinite(share) and 0.0 < share <= 1.0):
            share = 0.5
        self._edgar_download_deadline = self._cycle_started + share * budget_seconds
        self._summary_logged = False
        self._attempted = {}
        self._docs_by_source = {}
        self._deadline_skipped_symbols = 0
        for src in self._sources.values():
            reset_stats = getattr(src, "reset_cycle_stats", None)
            if callable(reset_stats):
                try:
                    reset_stats()
                except Exception:
                    pass
        with self._state_lock:
            self._high_water_marks = None
            self._fetch_coverage = None
            self._paced_attempts = {}
            self._paced_plan = {}

    @staticmethod
    def _paced_last_fetch(
        record: Optional[Tuple[datetime, datetime]], now: datetime,
    ) -> Optional[datetime]:
        """When a paced (symbol, source) was last fetched and archived: the
        ``covered_to`` of its ``sentiment_fetch_coverage`` row. ``None`` (= due)
        when there is no row or it is naive or in the future."""
        if record is None:
            return None
        hi = record[1]
        if not isinstance(hi, datetime) or hi.tzinfo is None or hi > now:
            return None
        return hi

    def plan_cycle(self, symbols: Iterable[str]) -> None:
        """Optional: announce this cycle's symbols (after ``reset_cycle``) so a
        paced source (``SentimentSource.min_refetch_interval``) requests the
        STALEST due symbols first, up to its ``max_symbols_per_cycle``, instead
        of the first ones the caller happens to reach. Without it the cap is
        first come, first served. Best-effort: never raises (CONSTRAINT #6)."""
        try:
            now = datetime.now(timezone.utc)
            names = [str(sym).upper() for sym in symbols]
            coverage = self._get_fetch_coverage()
            for name, source in self._sources.items():
                interval_fn = getattr(source, "min_refetch_interval", None)
                interval = interval_fn() if callable(interval_fn) else None
                if not isinstance(interval, timedelta):
                    continue
                source_name = getattr(source, "name", "") or name
                due: List[Tuple[datetime, str]] = []
                for key in dict.fromkeys(names):
                    last = self._paced_last_fetch(coverage.get((key, source_name)), now)
                    if last is None or now - last >= interval:
                        order = last or datetime.min.replace(tzinfo=timezone.utc)
                        failed_at = self._paced_failed_at.get((key, source_name))
                        if failed_at is not None and failed_at > order:
                            order = failed_at
                        due.append((order, key))
                due.sort()
                cap = int(source.max_symbols_per_cycle())
                chosen = due if cap <= 0 else due[:cap]
                with self._state_lock:
                    self._paced_plan[name] = {key for _, key in chosen}
                if len(chosen) < len(due):
                    logger.info(
                        "CompositeSentimentSource: %s paced to %d of %d due symbol(s) "
                        "this cycle (stalest first); the rest wait for later cycles.",
                        source_name, len(chosen), len(due),
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("CompositeSentimentSource.plan_cycle failed: %s", exc)

    def _paced_fetch(
        self,
        name: str,
        source: SentimentSource,
        interval: timedelta,
        symbol: str,
        symbol_key: str,
        since_src: datetime,
        now_utc: datetime,
    ) -> Tuple[List[SentimentDocument], Optional[Tuple[datetime, datetime]]]:
        """Fetch a paced source for one symbol only when it is due and the
        cycle's cap allows it. Returns ``(docs, new_marker)``; ``new_marker``
        is ``(now, now)`` after a request that completed (``fetch_checked``
        returned a list), persisted by ``fetch_and_archive`` after the archive
        write. A symbol that is not due or over the cap makes NO request."""
        source_name = getattr(source, "name", "") or name
        last = self._paced_last_fetch(
            self._get_fetch_coverage().get((symbol_key, source_name)), now_utc,
        )
        if last is not None and now_utc - last < interval:
            logger.debug(
                "CompositeSentimentSource: %s for %s fetched %s, not due for %.1f h; skipped.",
                source_name, symbol_key, last.isoformat(timespec="seconds"),
                (interval - (now_utc - last)).total_seconds() / 3600.0,
            )
            return [], None
        cap = int(source.max_symbols_per_cycle())
        with self._state_lock:
            plan = self._paced_plan.get(name)
            if plan is not None and symbol_key not in plan:
                allowed = False
            elif cap > 0 and self._paced_attempts.get(name, 0) >= cap:
                allowed = False
            else:
                allowed = True
                self._paced_attempts[name] = self._paced_attempts.get(name, 0) + 1
        if not allowed:
            logger.debug(
                "CompositeSentimentSource: %s for %s is due but over this cycle's "
                "cap (%d); skipped until a later cycle.", source_name, symbol_key, cap,
            )
            return [], None
        docs = source.fetch_checked(symbol, since_src)
        if docs is None:
            with self._state_lock:
                self._paced_failed_at[(symbol_key, source_name)] = now_utc
            return [], None  # the request failed: stays due (behind the others, br15-003)
        with self._state_lock:
            self._paced_failed_at.pop((symbol_key, source_name), None)
        return list(docs), (now_utc, now_utc)

    def _get_fetch_coverage(self) -> Dict[Tuple[str, str], Tuple[datetime, datetime]]:
        """The persisted per-(symbol, source) fetched-through intervals, read
        once per cycle and cached on the instance. Any failure caches ``{}``:
        every coverage source then fetches its full lookback this cycle, the
        safe direction (CONSTRAINT #6)."""
        with self._state_lock:
            if self._fetch_coverage is not None:
                return self._fetch_coverage
            coverage: Dict[Tuple[str, str], Tuple[datetime, datetime]] = {}
            try:
                from data.historical_store import HistoricalStore
                loaded = HistoricalStore().get_sentiment_fetch_coverage()
                if isinstance(loaded, dict):
                    coverage = loaded
            except Exception as exc:
                logger.warning(
                    "CompositeSentimentSource: fetch-coverage read failed (%s); "
                    "using the full lookback window this cycle.", exc,
                )
                coverage = {}
            self._fetch_coverage = coverage
            return coverage

    @staticmethod
    def _fetch_with_coverage(
        source: SentimentSource,
        symbol: str,
        record: Optional[Tuple[datetime, datetime]],
        lookback_start: datetime,
        overlap: timedelta,
        now: datetime,
    ) -> Tuple[List[SentimentDocument], Optional[Tuple[datetime, datetime]]]:
        """Fetch what ``record`` (the persisted ``[lo, hi]`` fully-fetched
        interval, or ``None``) does not cover, newest part first, and return
        the documents plus the new interval to persist (``None`` = leave the
        stored one as it is).

        1. Newest gap: ``[max(lookback_start, hi - overlap), now]`` (the whole
           lookback when there is no valid record).
        2. If that completed down to ``hi`` the intervals join into
           ``[lo, now]``; if ``lo`` is still above the lookback (an earlier
           cycle was cut short) the older gap ``[lookback_start, lo + overlap]``
           is fetched next, again newest first, and the interval extends down
           to wherever that walk stayed complete.
        3. If step 1 was cut short above ``hi``, the two intervals are
           disjoint and only the newer one is kept: the next cycle then
           extends it backwards (step 2) and re-fetches the dropped older one
           rather than claiming the gap between them.
        Nothing completed -> ``None``: the record is not advanced.
        """
        if record is not None:
            lo, hi = record
            if not (
                isinstance(lo, datetime) and isinstance(hi, datetime)
                and lo.tzinfo is not None and hi.tzinfo is not None
                and lo <= hi <= now
            ):
                record = None
        if record is None:
            docs, reached = source.fetch_range(symbol, lookback_start, now)
            through = _covered_through(source, symbol, now)
            return list(docs), ((reached, through) if reached is not None else None)

        lo, hi = record
        docs: List[SentimentDocument] = []
        newest_since = max(lookback_start, hi - overlap)
        if newest_since < now:
            new_docs, reached = source.fetch_range(symbol, newest_since, now)
            through = _covered_through(source, symbol, now)  # before the older call below
            docs.extend(new_docs)
        else:
            reached = now
            through = now
        if reached is None:
            return docs, None
        if reached > hi:
            return docs, (reached, through)
        covered_from = min(lo, reached)
        if covered_from > lookback_start and not source.deadline_exceeded():
            older_until = min(now, covered_from + overlap)
            old_docs, older_reached = source.fetch_range(symbol, lookback_start, older_until)
            docs.extend(old_docs)
            if older_reached is not None and older_reached <= older_until:
                covered_from = min(covered_from, older_reached)
        return docs, (covered_from, max(hi, through))

    def _persist_fetch_coverage(
        self, updates: Dict[Tuple[str, str], Tuple[datetime, datetime]],
    ) -> None:
        """Write each new interval, and mirror the ones that were written into
        this cycle's in-memory copy. Best-effort (CONSTRAINT #6): a failed
        write leaves the old interval, so the next cycle re-fetches."""
        if not updates:
            return
        try:
            from data.historical_store import HistoricalStore
            store = HistoricalStore()
        except Exception as exc:
            logger.warning("CompositeSentimentSource: fetch-coverage write failed: %s", exc)
            return
        for (symbol_key, source_name), (lo, hi) in updates.items():
            try:
                ok = store.save_sentiment_fetch_coverage(symbol_key, source_name, lo, hi)
            except Exception as exc:
                logger.warning(
                    "CompositeSentimentSource: fetch-coverage write for %s/%s failed: %s",
                    symbol_key, source_name, exc,
                )
                ok = False
            if ok:
                with self._state_lock:
                    if self._fetch_coverage is not None:
                        self._fetch_coverage[(symbol_key, source_name)] = (lo, hi)

    def _get_high_water_marks(self) -> Dict[Tuple[str, str], datetime]:
        """The archive's per-(symbol, source) newest ``as_of``, read once per
        cycle (one grouped query) and cached on the instance. Any failure
        caches ``{}``, which means "no marks": every source then gets the
        plain lookback window, the pre-HWM behaviour (CONSTRAINT #6)."""
        with self._state_lock:
            if self._high_water_marks is not None:
                return self._high_water_marks
            marks: Dict[Tuple[str, str], datetime] = {}
            try:
                from data.historical_store import HistoricalStore
                loaded = HistoricalStore().get_sentiment_high_water_marks()
                if isinstance(loaded, dict):
                    marks = loaded
            except Exception as exc:
                logger.warning(
                    "CompositeSentimentSource: high-water-mark read failed (%s); "
                    "using the full lookback window this cycle.", exc,
                )
                marks = {}
            self._high_water_marks = marks
            return marks

    @staticmethod
    def _since_for_source(
        lookback_start: datetime,
        mark: Optional[datetime],
        overlap: timedelta,
        now: datetime,
    ) -> datetime:
        """``max(lookback_start, mark - overlap)``. A mark that is missing,
        not a tz-aware datetime, or in the future is ignored (lookback_start):
        a future-dated archived row must never hide real new documents."""
        if not isinstance(mark, datetime) or mark.tzinfo is None or mark > now:
            return lookback_start
        return max(lookback_start, mark - overlap)

    def fetch_all(self, symbol: str, since: Optional[datetime] = None) -> List[SentimentDocument]:
        """Fetch and merge documents for ``symbol`` from every enabled source.
        See ``_fetch_all_impl``. Never writes fetch coverage: nothing was
        archived (``fetch_and_archive`` does both)."""
        docs, _ = self._fetch_all_impl(symbol, since)
        return docs

    def _fetch_all_impl(
        self, symbol: str, since: Optional[datetime] = None,
    ) -> Tuple[List[SentimentDocument], Dict[Tuple[str, str], Tuple[datetime, datetime]]]:
        """Fetch and merge documents for ``symbol`` from every enabled source,
        plus the new fetch-coverage interval of each ``reports_coverage``
        source that advanced (persisted by ``fetch_and_archive`` only after
        the archive write succeeded).

        Sources are polled in ``_SOURCE_PRIORITY`` order; once the per-cycle
        document budget (``settings.SENTIMENT_MAX_DOCUMENTS_PER_CYCLE``) is
        reached, remaining lower-priority sources are skipped for the rest of
        the cycle -- data-only backpressure, never touches orders (see module
        docstring's C1 note). Also bounded by a wall-clock ceiling
        (``settings.SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE``, tracked from
        ``reset_cycle()``) and a per-source circuit breaker
        (``settings.SENTIMENT_CIRCUIT_BREAKER_THRESHOLD`` consecutive
        failures) -- see the module docstring's Backpressure section.

        Documents are deduped twice: an exact within-source hash
        (``_dedup_key()``) and, on top of that, a cross-source fuzzy-title
        pass so the same wire story reported by two different sources isn't
        double-counted -- see the module docstring's "Cross-source dedup"
        section.
        """
        from settings import settings as _settings
        from data.historical_store import HistoricalStore  # lazy import (project convention)

        if self._cycle_deadline is not None and time.monotonic() >= self._cycle_deadline:
            if not self._deadline_logged:
                logger.warning(
                    "CompositeSentimentSource: per-cycle wall-clock budget "
                    "(%.0f s) exceeded; skipping ingestion for the rest of "
                    "this cycle.",
                    _settings.SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE,
                )
                self._deadline_logged = True
            with self._state_lock:
                self._deadline_skipped_symbols += 1
            return [], {}

        # Per-source window. An explicit ``since`` (the backfill script) is
        # used as-is for every source and neither reads nor writes coverage.
        # Otherwise a ``reports_coverage`` source (GDELT) is asked for what
        # its persisted fetched-through interval does not cover
        # (``_fetch_with_coverage``), and any other source only for what it
        # has not archived yet: since its (symbol, source) newest-archived
        # high-water mark minus SENTIMENT_INGESTION_HWM_OVERLAP_HOURS, never
        # earlier than the lookback. Content is unchanged by this -- archived
        # rows dedup on doc_key and scoring reads the DB aggregate -- it only
        # stops re-fetching (and, for GDELT, re-throttling) the whole window.
        explicit_since = since
        now_utc = datetime.now(timezone.utc)
        lookback_start = now_utc - timedelta(days=_settings.SENTIMENT_INGESTION_LOOKBACK_DAYS)
        marks: Dict[Tuple[str, str], datetime] = {}
        overlap = timedelta(0)
        if explicit_since is None:
            marks = self._get_high_water_marks()
            try:
                overlap_hours = float(_settings.SENTIMENT_INGESTION_HWM_OVERLAP_HOURS)
            except (TypeError, ValueError):
                overlap_hours = 24.0
            if not math.isfinite(overlap_hours) or overlap_hours < 0:
                overlap_hours = 24.0
            overlap = timedelta(hours=overlap_hours)
        symbol_key = str(symbol).upper()
        coverage_updates: Dict[Tuple[str, str], Tuple[datetime, datetime]] = {}

        merged: List[SentimentDocument] = []
        seen_hashes: set = set()
        # Cross-source near-duplicate tracking -- trading_day -> list of
        # already-kept documents' normalized-title token sets, built up as
        # docs are accepted below (see module docstring's "Cross-source
        # dedup" section).
        fuzzy_kept_tokens_by_day: Dict[str, List[set]] = {}
        budget = int(_settings.SENTIMENT_MAX_DOCUMENTS_PER_CYCLE)
        breaker_threshold = int(_settings.SENTIMENT_CIRCUIT_BREAKER_THRESHOLD)

        ordered_names = [n for n in _SOURCE_PRIORITY if n in self._sources]
        ordered_names += [n for n in self._sources if n not in _SOURCE_PRIORITY]

        for name in ordered_names:
            if name in self._tripped_sources:
                continue
            if self._documents_this_cycle >= budget:
                logger.warning(
                    "CompositeSentimentSource: per-cycle document budget (%d) "
                    "reached; skipping remaining lower-priority source %r for %s.",
                    budget, name, symbol,
                )
                continue
            source = self._sources[name]
            # Hand the source this cycle's deadline so one that loops
            # internally (GDELTSource's per-window backfill) can stop at the
            # budget instead of overrunning it — the between-sources check
            # above cannot interrupt a call already in progress.
            source.deadline = self._cycle_deadline
            if name == "edgar":
                # Earlier cut-off for the optional SEC downloads only: the
                # cache-hit path and the other sources keep running past it.
                source.download_deadline = self._edgar_download_deadline
            source_name = getattr(source, "name", "") or name
            try:
                if explicit_since is not None:
                    docs = source.fetch(symbol, explicit_since)
                elif getattr(source, "reports_coverage", False):
                    coverage = self._get_fetch_coverage()
                    docs, new_interval = self._fetch_with_coverage(
                        source, symbol, coverage.get((symbol_key, source_name)),
                        lookback_start, overlap, now_utc,
                    )
                    if new_interval is not None:
                        coverage_updates[(symbol_key, source_name)] = new_interval
                else:
                    since_src = self._since_for_source(
                        lookback_start, marks.get((symbol_key, source_name)), overlap, now_utc,
                    )
                    paced_fn = getattr(source, "min_refetch_interval", None)
                    paced_interval = paced_fn() if callable(paced_fn) else None
                    if not isinstance(paced_interval, timedelta):
                        paced_interval = None
                    if paced_interval is not None:
                        docs, marker = self._paced_fetch(
                            name, source, paced_interval, symbol, symbol_key,
                            since_src, now_utc,
                        )
                        if marker is not None:
                            coverage_updates[(symbol_key, source_name)] = marker
                    else:
                        docs = source.fetch(symbol, since_src)
                with self._state_lock:
                    self._consecutive_failures[name] = 0
                    self._attempted[name] = self._attempted.get(name, 0) + 1
                    self._docs_by_source[name] = self._docs_by_source.get(name, 0) + len(docs)
            except Exception as exc:
                with self._state_lock:
                    self._attempted[name] = self._attempted.get(name, 0) + 1
                logger.warning(
                    "CompositeSentimentSource: source %r failed for %s: %s",
                    name, symbol, exc,
                )
                with self._state_lock:
                    failures = self._consecutive_failures.get(name, 0) + 1
                    self._consecutive_failures[name] = failures
                    tripped_now = failures >= breaker_threshold
                    if tripped_now:
                        self._tripped_sources.add(name)
                if tripped_now:
                    logger.warning(
                        "CompositeSentimentSource: source %r tripped the "
                        "circuit breaker after %d consecutive failures; "
                        "skipping it for the rest of this cycle.",
                        name, failures,
                    )
                continue
            for doc in docs:
                trading_day = HistoricalStore.resolve_trading_day(doc.as_of)
                key = _dedup_key(doc, trading_day)
                if key in seen_hashes:
                    continue
                seen_hashes.add(key)

                # Cross-source near-duplicate check (module docstring's
                # "Cross-source dedup" section): _dedup_key above only
                # catches a duplicate WITHIN one source. Reuses
                # GoogleNewsRSSSource's own Jaccard token-overlap fuzzy-title
                # matching (same normalization, same similarity threshold),
                # generalized here across ALL sources' documents for this
                # trading_day. Sources are polled in priority order, so the
                # higher-priority source's copy is the one that survives.
                # Never consumes the per-cycle document budget for a
                # detected duplicate (the increment below is skipped too).
                doc_tokens = set(
                    GoogleNewsRSSSource._normalize_title(doc.text_content).split()
                )
                day_kept_tokens = fuzzy_kept_tokens_by_day.setdefault(trading_day, [])
                if doc_tokens and any(
                    len(doc_tokens & existing) / len(doc_tokens | existing)
                    >= GoogleNewsRSSSource._SIMILARITY_THRESHOLD
                    for existing in day_kept_tokens
                ):
                    continue
                if doc_tokens:
                    day_kept_tokens.append(doc_tokens)

                if _settings.SENTIMENT_DESENTENCIZE_ENABLED:
                    doc = SentimentDocument(
                        as_of=doc.as_of, symbol=doc.symbol, source_name=doc.source_name,
                        text_content=desentencize(doc.text_content),
                        raw_sentiment_score=doc.raw_sentiment_score,
                        author_handle=doc.author_handle,
                        author_followers=doc.author_followers,
                        account_age_days=doc.account_age_days,
                    )
                merged.append(doc)
                with self._state_lock:
                    self._documents_this_cycle += 1

        return merged, coverage_updates

    def log_cycle_summary(self) -> None:
        """One INFO line per cycle (first call after ``reset_cycle`` only):
        per-source symbols attempted and documents, EDGAR submissions cache
        hits / misses / downloads / skipped (deadline or EDGAR share), elapsed
        seconds and symbols skipped by the cycle deadline. Never raises."""
        try:
            with self._state_lock:
                if self._summary_logged or self._cycle_started is None:
                    return
                self._summary_logged = True
                attempted = dict(self._attempted)
                docs = dict(self._docs_by_source)
                skipped_symbols = self._deadline_skipped_symbols
            per_source = ", ".join(
                f"{n}={attempted.get(n, 0)} symbols attempted/{docs.get(n, 0)} docs"
                for n in sorted(self._sources)
            )
            edgar = self._sources.get("edgar")
            stats_fn = getattr(edgar, "cycle_stats", None)
            edgar_part = ""
            if callable(stats_fn):
                st = stats_fn()
                edgar_part = (
                    f"; edgar submissions cache hits={st['hits']} misses={st['misses']} "
                    f"downloaded={st['downloads']} skipped={st['skipped']} "
                    f"(deadline/share) errors={st['errors']}"
                )
            logger.info(
                "CompositeSentimentSource cycle summary: %s%s; elapsed=%.1fs; "
                "symbols skipped by deadline=%d",
                per_source, edgar_part, time.monotonic() - self._cycle_started,
                skipped_symbols,
            )
        except Exception as exc:  # observability only
            logger.debug("CompositeSentimentSource summary failed: %s", exc)

    def fetch_and_archive(
        self, symbol: str, since: Optional[datetime] = None,
    ) -> List[SentimentDocument]:
        """``fetch_all()`` plus a best-effort archive write to
        ``sentiment_ingestion_audit`` (CONSTRAINT #6: archive failures never
        propagate).

        Threads the remaining wall-clock budget in THIS cycle (derived from
        ``self._cycle_deadline``, set by ``reset_cycle()``) into
        ``_archive()`` so ``signals.credibility.score_documents()``'s
        optional LLM-verification step can stop early rather than stack a
        slow LLM call's latency on top of an already-budgeted ingestion
        cycle. ``None`` when no cycle deadline is set (e.g. ``reset_cycle()``
        was never called) -- the LLM step then only bounds itself by
        ``SENTIMENT_LLM_VERIFICATION_MAX_CALLS_PER_CYCLE``.
        """
        docs, coverage_updates = self._fetch_all_impl(symbol, since)
        remaining_seconds: Optional[float] = None
        if self._cycle_deadline is not None:
            remaining_seconds = self._cycle_deadline - time.monotonic()
        archived = self._archive(docs, remaining_seconds=remaining_seconds)
        # Coverage claims "everything in this interval is archived", so it is
        # written only after the archive write succeeded (an empty complete
        # fetch counts) and never when the audit archive is off.
        if archived and coverage_updates:
            self._persist_fetch_coverage(coverage_updates)
        return docs

    @staticmethod
    def _archive(docs: List[SentimentDocument], remaining_seconds: Optional[float] = None) -> bool:
        """Score (Phase 4 credibility) then persist a batch of documents.

        Credibility scoring runs once per batch here -- the only call site
        -- so ``signals/credibility.py``'s per-author cadence statistic sees
        the whole cycle's documents at once (see its module docstring).
        ``remaining_seconds`` (default ``None``) is threaded into
        ``score_documents()`` to bound its optional LLM-verification step
        (Sentiment Pipeline Phase 2 PR2) by the same per-cycle wall-clock
        budget this class already enforces for fetching.

        Returns ``True`` when the batch is durably archived (an empty batch
        with the audit enabled counts), ``False`` when the audit is off or
        the write failed -- ``fetch_and_archive`` advances fetch coverage
        only on ``True``.
        """
        try:
            from settings import settings as _settings
            if not _settings.SENTIMENT_AUDIT_ENABLED:
                return False
            if not docs:
                return True
            from data.historical_store import HistoricalStore
            from signals.credibility import score_documents

            scores = score_documents(docs, remaining_seconds=remaining_seconds)
            rows = []
            for doc, score in zip(docs, scores):
                row = doc.to_audit_row()
                row["s_authority"] = score.s_authority
                row["s_humanity"] = score.s_humanity
                row["s_verification"] = score.s_verification
                row["credibility_weight"] = score.credibility_weight
                row["is_bot"] = int(score.is_bot)
                row["verification_method"] = score.verification_method
                row["final_weighted_score"] = doc.raw_sentiment_score * score.credibility_weight
                rows.append(row)
            return HistoricalStore().save_sentiment_documents(rows) is not False
        except Exception as exc:
            logger.warning("CompositeSentimentSource: audit archive failed: %s", exc)
            return False


# ---------------------------------------------------------------------------
# Module-level singleton (mirrors data.market_data.get_provider/reset_provider)
# ---------------------------------------------------------------------------

_default_source: Optional[CompositeSentimentSource] = None
_SINGLETON_INIT_LOCK = threading.Lock()


def get_sentiment_source() -> CompositeSentimentSource:
    """Return the module-level ``CompositeSentimentSource`` singleton.

    Constructing on first call so import-time side effects are avoided
    (tests can set env vars / settings before calling this). Double-checked
    under ``_SINGLETON_INIT_LOCK`` so concurrent first callers share one
    instance (and its caches) instead of each building their own.
    """
    global _default_source
    source = _default_source
    if source is None:
        with _SINGLETON_INIT_LOCK:
            source = _default_source
            if source is None:
                source = CompositeSentimentSource()
                _default_source = source
    return source


def reset_sentiment_source() -> None:
    """Force-reset the singleton (useful in tests to re-evaluate settings)."""
    global _default_source
    _default_source = None
