"""
signals/news_catalyst.py
========================
Tier 2.4 — News / Earnings Catalyst Signal

Combines headline sentiment with earnings-proximity dampening to produce a
directional score in [-1, +1].

Data sources
------------
* **FMP stock news** (``data.fmp_client.stock_news``, gated by
  ``settings.FMP_NEWS_ENABLED`` + ``FMP_API_KEY``) — last
  ``NEWS_LOOKBACK_DAYS`` calendar days of headlines, served from the
  persisted per-symbol news store (``data/fmp_news_store.py``), which asks FMP
  only for the newest gap once a window is stored (FMP PR 3).
* **FMP earnings calendar** — the ``earnings_events`` table the pipeline's
  earnings feed keeps current (``data.fmp_feeds_company.fetch_earnings_rows``
  only for a symbol it does not hold) — used to detect the 48h suppression
  and 7-day dampening windows.

Sentiment scorer
----------------
If ``transformers`` is installed (with a PyTorch or TensorFlow backend --
see ``requirements.txt`` for ``torch>=2.13.0``), uses
`ProsusAI/finbert <https://huggingface.co/ProsusAI/finbert>`_ — a BERT
model fine-tuned on 10 000 financial news sentences.  Loaded once per
process and cached as a module-level singleton.

If ``transformers`` is unavailable or the model fails to load, falls back
to a curated 80-word financial keyword lexicon.  Set
``FINBERT_ENABLED=false`` in ``.env`` to force the lexicon even when
``transformers`` is installed.

Batched scoring + cache
------------------------
``score_headlines()`` is the batched scoring entry point: it encodes
``settings.FINBERT_BATCH_SIZE`` (default 16) headlines per forward pass
instead of one call per headline, and returns the full 3-class softmax
(``{"positive", "neutral", "negative"}``) per headline rather than a single
collapsed scalar. FinBERT results (never the lexicon fallback) are cached by a
SHA-256 hash of the scorer-tagged headline text
in ``data/historical_store.py``'s ``finbert_score_cache`` table (gated by
``settings.FINBERT_SCORE_CACHE_ENABLED``, default ``True``), so an
unchanged headline seen again in a later cycle's lookback window is not
re-scored. ``_score_headline()`` remains a thin, cache-bypassing wrapper
around ``score_headlines()`` for a single item, preserving its exact
pre-batching signature/return contract for existing callers (e.g.
``data/sentiment_sources.py``).

Earnings-proximity adjustment
------------------------------
* Within ``NEWS_EARNINGS_SUPPRESS_HOURS`` (default 48 h): score forced to
  0.0 — signal is unreliable immediately before earnings.
* Within ``NEWS_EARNINGS_DAMPEN_DAYS`` (default 7 days): score × 0.5 —
  signal exists but carry risk is elevated.
* More than ``NEWS_EARNINGS_DAMPEN_DAYS`` out: full score.

Registration
------------
Auto-registered with ``global_registry`` at module import time (imported by
``signals/__init__.py`` for every ``SignalAggregator`` cycle).
"""

import hashlib
import logging
import math
import time
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dt_time, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

from dto_models import MacroEconomicDTO
from signals.base import SignalModule, SignalContext, SignalOutput
from signals.registry import global_registry

logger = logging.getLogger(__name__)

# Regimes during which social/news sentiment is suppressed entirely (RISK-OFF).
# Same thresholds as signals/rsi2_mean_reversion.py's regime gate: sentiment is
# noisiest exactly when it matters least (panics, credit events), and this is
# the platform's existing signal-level regime-gate pattern, not a new one.
_RISK_OFF_REGIMES = {"RECESSION", "CREDIT EVENT"}
_VIX_RISK_OFF_THRESHOLD = 30.0

# ---------------------------------------------------------------------------
# FinBERT pipeline — lazy process-level singleton
# ---------------------------------------------------------------------------

_FINBERT_PIPELINE: Optional[Any] = None
_FINBERT_LOAD_ATTEMPTED: bool = False
# Serializes the one-time load (a concurrent first caller waits for the model
# instead of getting None and scoring with the lexicon) and every inference
# call: a HF pipeline is not safe to call from several threads at once, and
# multi-source ingestion now fetches symbols in parallel.
_FINBERT_LOCK = threading.RLock()


def _get_finbert_pipeline() -> Optional[Any]:
    """Load ProsusAI/finbert pipeline on first call; None on failure.

    Import is deferred so the module can be imported without ``transformers``
    installed — the signal degrades gracefully to the keyword lexicon.
    """
    global _FINBERT_PIPELINE, _FINBERT_LOAD_ATTEMPTED
    if _FINBERT_LOAD_ATTEMPTED:
        return _FINBERT_PIPELINE
    with _FINBERT_LOCK:
        if _FINBERT_LOAD_ATTEMPTED:
            return _FINBERT_PIPELINE
        _load_finbert_locked()
        _FINBERT_LOAD_ATTEMPTED = True
    return _FINBERT_PIPELINE


def _load_finbert_locked() -> None:
    """Body of the one-time FinBERT load; caller holds ``_FINBERT_LOCK``."""
    global _FINBERT_PIPELINE
    try:
        # Pre-empt OpenMP runtime initialization on macOS before transformers
        # imports torch, and cap PyTorch intra-op threads to 1 so subsequent
        # or prior LightGBM calls never collide on libomp.dylib (see
        # docs/known_issues/pytorch_lightgbm_libomp_collision.md).
        try:
            import lightgbm  # noqa: F401
        except ImportError:
            pass
        try:
            import torch
            torch.set_num_threads(1)
        except Exception:
            pass
        from transformers import pipeline as _hf_pipeline  # type: ignore
        # Load from the local Hugging Face cache when the model is already
        # there, so a load makes no network call (it used to send HEAD/GET
        # requests to huggingface.co on every process start). Only a cache
        # miss goes to the Hub by name.
        model_ref = "ProsusAI/finbert"
        try:
            from huggingface_hub import snapshot_download  # type: ignore
            model_ref = snapshot_download(model_ref, local_files_only=True)  # nosec B615 -- local_files_only: a cache lookup, never a download
        except Exception:
            pass
        _FINBERT_PIPELINE = _hf_pipeline(
            "sentiment-analysis",
            model=model_ref,
            tokenizer=model_ref,
            truncation=True,
            max_length=512,
        )
        logger.info("NewsCatalystSignal: FinBERT pipeline loaded successfully.")
    except Exception as exc:
        logger.info(
            "NewsCatalystSignal: FinBERT unavailable (%s). Falling back to "
            "keyword lexicon.",
            exc,
        )


# ---------------------------------------------------------------------------
# Keyword lexicon — finance-specific positive / negative terms
# ---------------------------------------------------------------------------

_POSITIVE_WORDS: frozenset = frozenset({
    "beat", "beats", "beating", "record", "surpass", "surge", "rally", "soar",
    "jump", "upgraded", "upgrade", "outperform", "strong", "growth", "profit",
    "gain", "gains", "bullish", "expansion", "accelerate", "recovery", "revenue",
    "buyback", "raised", "raise", "raises", "positive", "exceeds", "exceed", "upside",
    "momentum", "crushed", "crush", "top", "tops", "boosted", "acquires",
    "acquisition", "breakout", "invest", "innovation", "partnership", "deal",
    "approval", "approved", "dividend", "increase", "increased", "launch",
    "better", "above", "strong", "surges", "rallies", "soars", "jumps",
})

_NEGATIVE_WORDS: frozenset = frozenset({
    "miss", "misses", "missed", "fall", "plunge", "drop", "crash", "decline",
    "cut", "cuts", "downgrade", "downgraded", "loss", "losses", "weak", "slump",
    "bearish", "contraction", "recession", "layoff", "layoffs", "debt", "default",
    "lawsuit", "investigate", "investigation", "fraud", "penalty", "fine", "warn",
    "warning", "shortfall", "disappointment", "below", "concern", "risk", "threat",
    "fail", "failed", "bankrupt", "recall", "controversy", "delay", "lower",
    "disappointing", "underperform", "negative", "withdrew", "withdraw", "withdraws",
    "downward", "reduced", "reduce", "reject", "rejection", "crashes", "falls",
    "plunges", "drops", "declines", "slumps",
})


def _lexicon_sentiment(headline: str) -> float:
    """Score a headline in [-1, +1] via keyword matching.

    Returns (pos − neg) / max(1, pos + neg) so pure-positive yields +1,
    pure-negative yields -1, and balanced / empty yields 0.
    """
    tokens = [w.strip(".,!?;:\"'()[]") for w in headline.lower().split()]
    pos = sum(1 for w in tokens if w in _POSITIVE_WORDS)
    neg = sum(1 for w in tokens if w in _NEGATIVE_WORDS)
    total = pos + neg
    if total == 0:
        return 0.0
    return (pos - neg) / total


def _content_hash(headline: str) -> str:
    """SHA-256 hex digest of headline text — the ``finbert_score_cache`` PK.

    Content-hash, not date/cycle-keyed. Caching a FinBERT/lexicon score by
    unchanged headline TEXT is NOT a lookahead risk: the score is a pure,
    deterministic function of the text alone (neither FinBERT nor the
    lexicon has any notion of "when" they scored a string), so identical
    text always yields the identical score regardless of which trading
    cycle reads it. A lookahead bug would require a cache read to surface
    information from a cycle that hasn't happened yet; a content-hash
    lookup can only ever return a score for text THIS cycle already fetched
    from the news provider, so there is no channel through which a future cycle's
    headline could leak into an earlier cycle's read. See
    tests/test_news_catalyst.py::TestFinbertScoreCacheLookaheadSafety.
    """
    # The key names its scorer (audit f0209): the cache holds FinBERT scores
    # only, so a row written before this prefix existed (possibly a lexicon
    # fallback stored under the bare text hash) can never be read back as one.
    return hashlib.sha256(("finbert\x1f" + (headline or "")).encode("utf-8")).hexdigest()


def _lexicon_softmax(headline: str) -> Dict[str, float]:
    """Represent the keyword lexicon's signed score as a softmax-shaped dict
    for API uniformity with FinBERT's genuine 3-class distribution.

    NOT a calibrated probability distribution — the keyword lexicon has no
    notion of confidence — deliberately constructed so exactly one of
    ``positive``/``negative`` is nonzero at a time (magnitude
    ``abs(_lexicon_sentiment(headline))``), with the remaining mass reported
    honestly as ``neutral``. This guarantees ``positive - negative`` (see
    ``_distribution_to_signed``) exactly reconstructs the original
    ``_lexicon_sentiment()`` scalar — the backward-compatibility property
    ``_score_headline()`` depends on.
    """
    s = _lexicon_sentiment(headline)
    positive = max(0.0, s)
    negative = max(0.0, -s)
    neutral = 1.0 - positive - negative
    return {"positive": positive, "neutral": neutral, "negative": negative}


def _distribution_to_signed(dist: Dict[str, float]) -> float:
    """Collapse a 3-class softmax distribution to a single signed score in
    [-1, +1]: the net probability mass, ``positive - negative``.

    For the lexicon fallback (see ``_lexicon_softmax``) this exactly
    reproduces the original ``_lexicon_sentiment()`` scalar, since exactly
    one of ``positive``/``negative`` is ever nonzero. For a genuine FinBERT
    distribution this is a principled account of BOTH tails of the
    distribution (unlike the pre-batching behavior, which only ever looked
    at the single argmax class's own probability and discarded the rest) —
    still bounded in [-1, 1] since ``positive``/``negative`` are each in
    [0, 1].
    """
    return float(dist.get("positive", 0.0)) - float(dist.get("negative", 0.0))


def score_headlines(
    headlines: List[str],
    pipeline: Optional[Any] = None,
    *,
    batch_size: Optional[int] = None,
    use_cache: bool = True,
) -> List[Dict[str, float]]:
    """Score a batch of headlines, returning one full-softmax dict per
    headline (same order as ``headlines``):
    ``{"positive": float, "neutral": float, "negative": float}``.

    - Encodes real FinBERT inference in batches of ``batch_size`` (default
      ``settings.FINBERT_BATCH_SIZE``, 16) headlines per forward pass
      instead of the old one-headline-at-a-time loop.
    - Truncates each headline to 512 characters before it reaches the
      pipeline — the pipeline itself was already constructed with
      ``truncation=True, max_length=512`` (see ``_get_finbert_pipeline``);
      this mirrors that same limit at the call site.
    - When ``pipeline`` is given and ``use_cache`` and
      ``settings.FINBERT_SCORE_CACHE_ENABLED`` are both true (and ``settings.HISTORICAL_STORE_ENABLED`` is true — the
      DB-layer master switch), checks ``data/historical_store.py``'s
      ``finbert_score_cache`` (keyed by SHA-256 content hash — see
      ``_content_hash``) first; only cache MISSES are scored, and every
      freshly-scored headline is written back before returning. Any
      cache read/write failure degrades to "score it fresh" — the
      returned scores are unaffected by a broken cache (CONSTRAINT #6).
    - Falls back cleanly to the keyword lexicon (``_lexicon_sentiment`` via
      ``_lexicon_softmax``) per-headline when ``pipeline`` is ``None`` OR a
      FinBERT batch call raises / returns a malformed result — never
      raises itself.
    - Empty input → ``[]`` (no pipeline/cache calls at all).
    """
    if not headlines:
        return []

    from settings import settings as _settings

    effective_batch_size = max(1, int(batch_size or getattr(_settings, "FINBERT_BATCH_SIZE", 16) or 16))

    n = len(headlines)
    results: List[Optional[Dict[str, float]]] = [None] * n
    hashes: List[str] = [_content_hash(h or "") for h in headlines]

    # ---- 1. Cache lookup (content-hash, per headline) ----
    # The cache holds FinBERT scores only, so a lexicon pass (pipeline None:
    # FINBERT_ENABLED off, or transformers not loading) neither reads nor
    # writes it: a FinBERT row from an earlier cycle must never override the
    # lexicon decision or mix two scorers in one cycle (batch review 13, br004).
    cache_enabled = (
        use_cache
        and pipeline is not None
        and bool(getattr(_settings, "HISTORICAL_STORE_ENABLED", True))
        and bool(getattr(_settings, "FINBERT_SCORE_CACHE_ENABLED", True))
    )
    store = None
    if cache_enabled:
        try:
            from data.historical_store import HistoricalStore
            store = HistoricalStore()
        except Exception as exc:
            logger.debug("score_headlines: cache store unavailable, scoring fresh: %s", exc)
            store = None

    if store is not None:
        # One batched read (chunked IN (...) SELECTs) instead of one SELECT
        # per headline; a failure returns {} and every headline scores fresh.
        try:
            cached_map = store.get_finbert_scores(hashes)
        except Exception as exc:
            logger.debug("score_headlines: batched cache read failed: %s", exc)
            cached_map = {}
        if not isinstance(cached_map, dict):
            cached_map = {}
        for i in range(n):
            cached = cached_map.get(hashes[i])
            if isinstance(cached, dict):
                results[i] = dict(cached)

    # ---- 2. Score cache misses ----
    miss_indices = [i for i in range(n) if results[i] is None]
    # Only genuine pipeline outputs are cacheable: a lexicon fallback (no
    # pipeline, a failed batch, a parse error) is a different scorer and must
    # never be stored under the FinBERT key (audit f0209).
    finbert_scored: set = set()
    if miss_indices:
        if pipeline is not None:
            for batch_start in range(0, len(miss_indices), effective_batch_size):
                batch_idx = miss_indices[batch_start: batch_start + effective_batch_size]
                batch_texts = [(headlines[i] or "")[:512] for i in batch_idx]
                try:
                    with _FINBERT_LOCK:
                        raw_outputs = pipeline(
                            batch_texts, batch_size=effective_batch_size, top_k=None
                        )
                except Exception as exc:
                    logger.debug("score_headlines: FinBERT batch scoring error: %s", exc)
                    raw_outputs = None
                if not raw_outputs or len(raw_outputs) != len(batch_idx):
                    for i in batch_idx:
                        results[i] = _lexicon_softmax(headlines[i] or "")
                    continue
                for pos, i in enumerate(batch_idx):
                    try:
                        item = raw_outputs[pos]
                        dist = {"positive": 0.0, "neutral": 0.0, "negative": 0.0}
                        for entry in item:
                            label = str(entry.get("label", "")).lower()
                            if label in dist:
                                dist[label] = float(entry.get("score", 0.0))
                        results[i] = dist
                        finbert_scored.add(i)
                    except Exception as exc:
                        logger.debug("score_headlines: per-item FinBERT parse error: %s", exc)
                        results[i] = _lexicon_softmax(headlines[i] or "")
        else:
            for i in miss_indices:
                results[i] = _lexicon_softmax(headlines[i] or "")

    # ---- 3. Write freshly-scored headlines back to the cache ----
    if store is not None and miss_indices:
        try:
            to_save = {
                hashes[i]: {**results[i], "headline_snippet": (headlines[i] or "")[:200]}
                for i in miss_indices
                if results[i] is not None and i in finbert_scored
            }
            if to_save:
                store.save_finbert_scores(to_save)
        except Exception as exc:
            logger.debug("score_headlines: cache write failed: %s", exc)

    return [
        r if r is not None else {"positive": 0.0, "neutral": 1.0, "negative": 0.0}
        for r in results
    ]


def _score_headline(headline: str, pipeline: Optional[Any]) -> float:
    """Score one headline in [-1, +1] using FinBERT or lexicon fallback.

    Thin, cache-bypassing wrapper around :func:`score_headlines` for a
    single item — kept for exact backward compatibility with existing
    callers (e.g. ``data/sentiment_sources.py``'s several ``_score()``
    helpers) that expect this precise signature/return contract and no new
    DB I/O. The batched, cached path is ``score_headlines()`` itself
    (used directly by ``NewsCatalystSignal.pre_compute()``).
    """
    if not headline:
        return 0.0
    results = score_headlines([headline], pipeline=pipeline, use_cache=False)
    if not results:
        return 0.0
    return max(-1.0, min(1.0, _distribution_to_signed(results[0])))


# ---------------------------------------------------------------------------
# Headline/social blend weight -- shared by compute() (the live trading
# signal) and NewsCatalystSignal._build_archive_scores() (what gets written
# to news_history) so the two can never drift apart.
# ---------------------------------------------------------------------------

def _resolve_social_blend_weights() -> Tuple[float, float]:
    """Return ``(headline_weight, social_weight)`` from
    ``settings.SENTIMENT_SOCIAL_BLEND_WEIGHT``, clamped to [0, 1]."""
    from settings import settings as _settings
    social_weight = max(0.0, min(1.0, float(_settings.SENTIMENT_SOCIAL_BLEND_WEIGHT)))
    return 1.0 - social_weight, social_weight


# ---------------------------------------------------------------------------
# Earnings-proximity gating
# ---------------------------------------------------------------------------

def _earnings_proximity_multiplier(
    next_earnings: Optional[datetime],
    now: datetime,
    suppress_hours: float,
    dampen_days: float,
) -> float:
    """Return a [0, 1] multiplier based on time until next earnings.

    0.0 within suppress_hours (unreliable pre-earnings window).
    0.5 within dampen_days (elevated carry risk).
    1.0 beyond dampen_days (full signal).
    0.5 in the 24h post-earnings window (fresh noise).
    """
    if next_earnings is None:
        return 1.0
    diff_hours = (next_earnings - now).total_seconds() / 3600.0
    if diff_hours < -24:
        # More than 24h post-earnings — earnings effect faded
        return 1.0
    if diff_hours < 0:
        # Within 24h post-earnings — dampen
        return 0.5
    if diff_hours <= suppress_hours:
        return 0.0
    if diff_hours <= dampen_days * 24:
        return 0.5
    return 1.0


# ---------------------------------------------------------------------------
# Company-news / earnings dispatchers (FMP-only)
# ---------------------------------------------------------------------------
# FMP is the sole company-news/earnings source (settings.FMP_NEWS_ENABLED +
# FMP_API_KEY). Finnhub was removed 2026-09 (it was only ever the unreached
# fallback on the live config). When FMP is off, unconfigured or returns
# nothing, both functions degrade to [] / None -- never raise, never fabricate.
#
# Headlines come from the persisted per-symbol news store
# (data/fmp_news_store.py, FMP PR 3), shared with the sentiment ingestion's
# FMPNewsSource: once a symbol's window is stored, a cycle asks FMP only for
# the newest gap (one small page) and the two consumers share that one fetch.
# The in-memory window cache and its 3-6 h full refresh are gone;
# NEWS_HEADLINE_FULL_REFRESH_SECONDS is now the store's (weekly) safety re-walk.

def _news_window_start(now_utc: datetime, lookback_days: int) -> datetime:
    """Start of the served headline window: 00:00 US/Eastern (FMP's own clock)
    of the UTC date ``lookback_days`` before ``now_utc`` -- the ``from`` date a
    full fetch for the window sends, read the way the old cache trimmed it."""
    from data.fmp_client import NEWS_TZ

    from_day = (now_utc - timedelta(days=int(lookback_days))).astimezone(timezone.utc).date()
    return datetime.combine(from_day, dt_time(0, 0), tzinfo=NEWS_TZ).astimezone(timezone.utc)


def _prefetch_company_headlines(symbols: List[str], lookback_days: int, now_utc: datetime) -> None:
    """Refresh ``symbols``' stored FMP news in batches (one merged stream per
    ``FMP_NEWS_BATCH_SYMBOLS``) before the per-symbol reads. Gated exactly like
    :func:`_fetch_company_headlines_window`; never raises. Only the news store's
    freshness changes -- the articles scored are the same."""
    from settings import settings as _settings

    if not getattr(_settings, "FMP_NEWS_ENABLED", False):
        return
    if not getattr(_settings, "FMP_API_KEY", None):
        return
    try:
        from data.fmp_news_store import get_news_store

        get_news_store().refresh_batch(
            symbols, _news_window_start(now_utc, lookback_days), now=now_utc,
        )
    except Exception as exc:  # CONSTRAINT #6: the per-symbol path still runs
        logger.warning("news catalyst batch prefetch failed: %s", exc)


def _fetch_company_headlines_window(
    symbol: str, lookback_days: int, now_utc: Optional[datetime] = None
) -> Tuple[List[Dict[str, Any]], bool]:
    """``(items, available)`` for :func:`fetch_company_headlines`, from the
    persisted per-symbol news store (``data/fmp_news_store.py``), which first
    fetches only what can have changed since its stored coverage (FMP PR 3).

    ``available`` is False when FMP is off/unconfigured, or when nothing is
    stored for the symbol and the fetch failed -- "unavailable", which the
    caller must not read as "no news". Items are newest first, each
    ``headline``/``datetime``/``url``/``source``/``_provider``, published from
    the window start (:func:`_news_window_start`) up to ``now_utc`` -- never an
    article published after ``now_utc`` (lookahead). Never raises."""
    from settings import settings as _settings

    if not getattr(_settings, "FMP_NEWS_ENABLED", False):
        return [], False
    if not getattr(_settings, "FMP_API_KEY", None):
        return [], False

    from data.fmp_news_store import get_news_store

    now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    # The store walks (and keeps) the larger of this window and
    # NEWS_LOOKBACK_DAYS, and serves [window start, now].
    window = get_news_store().ensure_fresh(
        symbol, _news_window_start(now, lookback_days), now=now,
    )
    items = window.articles
    if not window.available:
        logger.info(
            "fetch_company_headlines: FMP news unavailable for %s (fetch failed, nothing "
            "stored) -- read as unavailable, not as no news.", symbol,
        )
    return [dict(it) for it in items], bool(window.available)


def _fetch_company_headlines_fmp(symbol: str, lookback_days: int) -> List[Dict[str, Any]]:
    """FMP half of :func:`fetch_company_headlines`: the stored window (see
    :func:`_fetch_company_headlines_window`). ``[]`` when FMP is not
    configured, has nothing, or is unavailable with nothing stored -- never
    raises, never fabricates."""
    items, _available = _fetch_company_headlines_window(symbol, lookback_days)
    return items


def fetch_company_headlines(symbol: str, lookback_days: int) -> List[Dict[str, Any]]:
    """Company-headline fetch via FMP (when ``settings.FMP_NEWS_ENABLED`` and
    ``settings.FMP_API_KEY`` are set).

    Returns a list of dicts with ``headline``/``datetime``/``url``/``source``
    keys, newest first, served from the persisted news store
    (``data/fmp_news_store.py``). Never raises; ``[]`` when FMP is off,
    unconfigured, or has nothing -- and also when FMP is unavailable with
    nothing stored for the symbol (logged as unavailable; every caller already
    reads ``[]`` as "no measured headlines", never as a neutral reading).
    The article body (``summary``) is no longer kept: no caller read it.

    Each returned item carries an internal ``"_provider"`` key (``"fmp"``)
    tagging which provider served it -- consumed by
    :func:`get_symbol_news_catalyst_details` to report ``provider_used``.
    """
    try:
        return _fetch_company_headlines_fmp(symbol, lookback_days)
    except Exception as exc:  # pragma: no cover -- defensive, FMP path already guards itself
        logger.debug("fetch_company_headlines: FMP dispatch failed for %s: %s", symbol, exc)
        return []


_DATE_ONLY_RE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}\s*$")
_US_MARKET_TZ = ZoneInfo("America/New_York")
_US_SESSION_CLOSE = dt_time(16, 0)


def _parse_earnings_datetime(value: Any) -> Optional[datetime]:
    """Parse one FMP earnings ``date`` into a UTC-aware datetime.

    A date-only value (``"2026-11-20"``) carries no report time, so it is
    read as the END of that US session (16:00 America/New_York, converted to
    UTC: 21:00 UTC in winter, 20:00 UTC in summer). Reading it as 00:00 UTC
    put an after-the-close report ~21h early, so the 48h suppress window and
    the 24h post-earnings window were both off by most of a day. A value
    that already has a time is unchanged (naive -> UTC, as before). None
    when unparseable.
    """
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if _DATE_ONLY_RE.match(text):
            d = date.fromisoformat(text)
            local = datetime.combine(d, _US_SESSION_CLOSE, tzinfo=_US_MARKET_TZ)
            return local.astimezone(timezone.utc)
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Earnings-rows cache (in-process, TTL)
# ---------------------------------------------------------------------------
# Network fallback only (FMP PR 3): fetch_next_earnings_any reads the stored
# earnings_events table first and comes here only for a symbol the table does
# not hold from a recent fetch. Earnings calendars change rarely (a date is
# announced weeks ahead), so cache the RAW rows per symbol for this long;
# fetch_next_earnings_any still derives "next earnings"
# against the call-time clock, so a cached row set never freezes "now".
# An entry also expires when the US/Eastern date changes, so the first cycle
# of each session (pre-market) always re-reads a date announced the day before.
_EARNINGS_ROWS_CACHE_TTL_SECONDS: float = 6 * 3600.0
_EARNINGS_ROWS_CACHE_TZ = ZoneInfo("America/New_York")
_EARNINGS_ROWS_CACHE: Dict[str, Tuple[float, date, List[Dict[str, Any]]]] = {}
_EARNINGS_ROWS_CACHE_LOCK = threading.Lock()


# Worker threads for pre_compute's per-symbol network fetches (earnings +
# headlines). Small on purpose: FMP's shared throttle is the real pacer.
_NEWS_FETCH_MAX_WORKERS: int = 4

# Sentinel: the earnings fetch never returned for this symbol (it raised), so
# nothing is recorded in _earnings_dt -- distinct from a returned ``None``.
_FETCH_NOT_REACHED = object()


def _fetch_symbol_inputs(symbol: str, lookback: int) -> Tuple[Any, Any, Optional[BaseException]]:
    """One symbol's network inputs: ``(next_earnings, news_items, exc)``.

    Mirrors the old serial loop's order and failure points: an exception from
    the earnings fetch leaves ``next_earnings`` as ``_FETCH_NOT_REACHED``; an
    exception from the headline fetch keeps the earnings result. Never raises.
    Looks both dispatchers up as module globals at call time (tests patch them).
    """
    try:
        next_earnings = fetch_next_earnings_any(symbol)
    except Exception as exc:
        return _FETCH_NOT_REACHED, None, exc
    try:
        news_items = fetch_company_headlines(symbol, lookback)
    except Exception as exc:
        return next_earnings, None, exc
    return next_earnings, news_items, None


def _fetch_symbol_inputs_all(
    symbols: List[str], lookback: int
) -> Dict[str, Tuple[Any, Any, Optional[BaseException]]]:
    """:func:`_fetch_symbol_inputs` for every symbol, on up to
    ``_NEWS_FETCH_MAX_WORKERS`` threads (a plain loop for one symbol or one
    worker). Results are keyed by symbol; callers iterate in their own order.
    """
    workers = max(1, int(_NEWS_FETCH_MAX_WORKERS))
    if len(symbols) <= 1 or workers == 1:
        return {sym: _fetch_symbol_inputs(sym, lookback) for sym in symbols}
    with ThreadPoolExecutor(
        max_workers=min(workers, len(symbols)), thread_name_prefix="news-fetch"
    ) as pool:
        futures = {sym: pool.submit(_fetch_symbol_inputs, sym, lookback) for sym in symbols}
        return {sym: fut.result() for sym, fut in futures.items()}


def reset_earnings_rows_cache() -> None:
    """Drop every cached earnings row set (tests; manual refresh)."""
    with _EARNINGS_ROWS_CACHE_LOCK:
        _EARNINGS_ROWS_CACHE.clear()


def _cached_earnings_rows(symbol: str) -> List[Dict[str, Any]]:
    """``fetch_earnings_rows(symbol)`` behind the TTL cache above.

    Only a successful fetch is cached (an empty list from a successful call
    included -- "FMP lists no earnings" is a real answer). A failed fetch
    (``strict=True`` returns ``None``) or a raised exception is never cached,
    so the next call retries; a failure reads as ``[]`` here (the caller's
    existing "could not check" == "not near earnings" limit) and an
    exception propagates to the caller, which already swallows it.
    """
    from data.fmp_feeds_company import earnings_fetch_limit, fetch_earnings_rows

    key = str(symbol).strip().upper()
    now = time.monotonic()
    today_et = datetime.now(_EARNINGS_ROWS_CACHE_TZ).date()
    with _EARNINGS_ROWS_CACHE_LOCK:
        hit = _EARNINGS_ROWS_CACHE.get(key)
        if hit is not None:
            if now - hit[0] < _EARNINGS_ROWS_CACHE_TTL_SECONDS and hit[1] == today_et:
                return list(hit[2])
            _EARNINGS_ROWS_CACHE.pop(key, None)
    # Fetch outside the lock so different symbols fetch concurrently.
    rows = fetch_earnings_rows(symbol, strict=True, limit=earnings_fetch_limit())
    if rows is None:
        return []
    rows = list(rows)
    with _EARNINGS_ROWS_CACHE_LOCK:
        _EARNINGS_ROWS_CACHE[key] = (time.monotonic(), today_et, rows)
    return list(rows)


def _stored_earnings_rows(symbol: str) -> Optional[List[Dict[str, Any]]]:
    """Event-date rows for ``symbol`` from the ``earnings_events`` table the
    pipeline's FMP earnings feed maintains (``pipeline/production_steps.py::
    _apply_fmp_earnings``), or ``None`` to fall back to the network (FMP PR 3).

    Only the rows the latest fetch wrote are read
    (``HistoricalStore.latest_fetch_earnings_dates``), and only while that
    fetch is recent enough: at most ``max(FMP_EARNINGS_STALE_HOURS,
    FMP_EARNINGS_REFRESH_HOURS) + 24`` hours old (the feed refetches well
    inside that; with the feed off the table ages out and this falls back).
    A symbol with no rows, an old or unparseable fetch time, or any read
    error returns ``None``. Never raises."""
    from settings import settings as _settings

    try:
        from data.historical_store import HistoricalStore

        now = datetime.now(timezone.utc)
        # Three days back covers the 24 h post-earnings window in any time zone;
        # the caller applies the exact window.
        on_or_after = (now - timedelta(days=3)).date().isoformat()
        info = HistoricalStore(readonly=True).latest_fetch_earnings_dates(symbol, on_or_after)
        if not info:
            return None
        fetched = datetime.fromisoformat(str(info.get("fetched_at")))
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=timezone.utc)
        max_age_h = max(
            float(getattr(_settings, "FMP_EARNINGS_STALE_HOURS", 48) or 48),
            float(getattr(_settings, "FMP_EARNINGS_REFRESH_HOURS", 12) or 12),
        ) + 24.0
        age_h = (now - fetched).total_seconds() / 3600.0
        if not (-1.0 <= age_h <= max_age_h):
            return None
        return [{"event_date": d} for d in info.get("dates") or []]
    except Exception as exc:  # noqa: BLE001 - fall back to the network
        logger.debug("fetch_next_earnings_any: stored earnings read failed for %s: %s", symbol, exc)
        return None


def fetch_next_earnings_any(symbol: str) -> Optional[datetime]:
    """Next-earnings-date read: a UTC-aware ``datetime`` of the soonest
    earnings date that is in the future or at most 24h past (the
    post-earnings window of :func:`_earnings_proximity_multiplier`), or
    ``None``. Never raises; ``None`` when FMP is off, unconfigured or has no
    such date.

    Source (FMP PR 3): the stored ``earnings_events`` rows of the symbol's
    latest recent fetch (:func:`_stored_earnings_rows`); only a symbol the
    table does not hold falls back to FMP
    (``data.fmp_feeds_company.fetch_earnings_rows`` behind a 6 h cache).

    Date-only rows are read as the end of that US session
    (:func:`_parse_earnings_datetime`).

    Known limit: a failed earnings fetch also returns ``None``, which the
    caller treats as "not near earnings" (full-strength signal). The signal
    cannot tell "no earnings soon" from "could not check".
    """
    from settings import settings as _settings

    if getattr(_settings, "FMP_NEWS_ENABLED", False) and getattr(_settings, "FMP_API_KEY", None):
        try:
            now_utc = datetime.now(timezone.utc)
            # FMP PR 3: the stored earnings calendar first (the pipeline's
            # earnings feed keeps it current); the network, behind its 6 h
            # in-process cache (successful fetches only), only for a symbol the
            # table does not hold recently. The "next date" filter below always
            # uses call-time now.
            rows = _stored_earnings_rows(symbol)
            if rows is None:
                rows = _cached_earnings_rows(symbol)
            future: List[datetime] = []
            for row in rows:
                date_str = row.get("event_date") or row.get("date") or ""
                if not date_str:
                    continue
                dt = _parse_earnings_datetime(date_str)
                if dt is None:
                    continue
                # Keep reports up to 24h past: that is exactly the
                # post-earnings window (multiplier 0.5). With date-only rows
                # now anchored at the session close, yesterday's after-close
                # report is still inside it instead of being dropped.
                if dt >= now_utc - timedelta(hours=24):
                    future.append(dt)
            if future:
                return min(future)
        except Exception as exc:
            # Known limit (see docstring): a fetch failure is reported as
            # None, i.e. "not near earnings", not as a separate unknown state.
            logger.debug(
                "fetch_next_earnings_any: FMP earnings fetch failed for %s: %s", symbol, exc
            )

    return None


# ---------------------------------------------------------------------------
# On-demand, per-request detail bundle (API consumers -- e.g.
# api/metrics_api.py's GET /metrics/sentiment/{symbol})
# ---------------------------------------------------------------------------
# Distinct from NewsCatalystSignal.pre_compute()'s once-per-cycle path above:
# this is a synchronous, single-symbol helper meant to be called on demand
# (wrapped in asyncio.to_thread by an async caller, since it does blocking
# network I/O + FinBERT inference) rather than batched across the whole
# universe once per trading cycle. It reuses the SAME provider-agnostic
# dispatchers / earnings-proximity math / FinBERT-vs-lexicon gate as the
# per-cycle path so the two can never silently diverge.

def _empty_news_catalyst_details(symbol: str) -> Dict[str, Any]:
    """Honest degrade shape for :func:`get_symbol_news_catalyst_details` --
    zero headlines, a neutral/normal earnings read, and no fabricated
    averages (CONSTRAINT #4). Used both for the genuine zero-headline case
    and as the fallback on any unexpected failure.
    """
    return {
        "symbol": str(symbol).upper() if symbol else str(symbol),
        "headlines": [],
        "earnings_catalyst": {
            "next_earnings_date": None,
            "hours_to_earnings": None,
            "status": "normal",
            "multiplier": 1.0,
        },
        "provider_used": "none",
        "source_breakdown": {},
        "raw_sentiment_avg": None,
        "dampened_sentiment_score": None,
    }


def get_symbol_news_catalyst_details(
    symbol: str, lookback_days: int = 7, max_headlines: int = 5
) -> Dict[str, Any]:
    """On-demand, per-request news-catalyst detail bundle for one symbol.

    Fetches up to ``max_headlines`` most-recent headlines (via
    :func:`fetch_company_headlines`) over the last ``lookback_days`` days,
    scores each one via :func:`score_headlines` (respecting
    ``settings.FINBERT_ENABLED`` -- lexicon-only when the operator has
    explicitly disabled FinBERT, exactly like
    ``NewsCatalystSignal._score_via_provider``), and combines that with the
    next-earnings proximity read (via :func:`fetch_next_earnings_any` +
    the existing :func:`_earnings_proximity_multiplier`) into a single
    dict:

    ``{"symbol", "headlines": [{"title", "publisher", "url",
    "published_at", "score", "probabilities"}], "earnings_catalyst":
    {"next_earnings_date", "hours_to_earnings", "status", "multiplier"},
    "provider_used", "source_breakdown", "raw_sentiment_avg",
    "dampened_sentiment_score"}``.

    Never raises (CONSTRAINT #6) -- any unexpected failure degrades to
    :func:`_empty_news_catalyst_details`'s honest empty shape, logged at
    DEBUG. ``raw_sentiment_avg``/``dampened_sentiment_score`` are ``None``
    (never a fabricated ``0.0`` -- CONSTRAINT #4) when there were zero
    headlines to score this call.
    """
    try:
        from settings import settings as _settings

        symbol_u = str(symbol).upper()
        now_utc = datetime.now(timezone.utc)

        # ---- Earnings-proximity read (same math as the per-cycle path) ----
        next_earnings = fetch_next_earnings_any(symbol_u)
        suppress_h = float(_settings.NEWS_EARNINGS_SUPPRESS_HOURS)
        dampen_d = float(_settings.NEWS_EARNINGS_DAMPEN_DAYS)
        multiplier = _earnings_proximity_multiplier(next_earnings, now_utc, suppress_h, dampen_d)
        # Status derived from the multiplier's own return value -- NOT a
        # second, independent threshold comparison against suppress_h/
        # dampen_d, which is exactly the kind of drift bug this helper must
        # not reintroduce.
        if multiplier <= 0.0:
            status = "suppressed"
        elif multiplier >= 1.0:
            status = "normal"
        else:
            status = "dampened"
        hours_to_earnings = (
            (next_earnings - now_utc).total_seconds() / 3600.0
            if next_earnings is not None else None
        )
        earnings_catalyst: Dict[str, Any] = {
            "next_earnings_date": (
                next_earnings.strftime("%Y-%m-%d") if next_earnings is not None else None
            ),
            "hours_to_earnings": hours_to_earnings,
            "status": status,
            "multiplier": float(multiplier),
        }

        # ---- Headlines: fetch, cap to most-recent, score ----
        raw_items = fetch_company_headlines(symbol_u, lookback_days) or []
        provider_used = "none"
        if raw_items:
            provider_used = str(raw_items[0].get("_provider") or "none")

        def _item_sort_ts(item: Dict[str, Any]) -> float:
            ts = item.get("datetime")
            return float(ts) if isinstance(ts, (int, float)) else -1.0

        ordered_items = sorted(raw_items, key=_item_sort_ts, reverse=True)
        cap = max_headlines if max_headlines and max_headlines > 0 else len(ordered_items)
        capped_items = ordered_items[:cap]

        headline_texts = [str(item.get("headline", "")) for item in capped_items]
        # Respect FINBERT_ENABLED -- MUST NOT call _get_finbert_pipeline()
        # unconditionally (that would ignore an explicit lexicon-only
        # override), matching _score_via_provider's own gate exactly.
        if headline_texts:
            pipeline = _get_finbert_pipeline() if _settings.FINBERT_ENABLED else None
            distributions = score_headlines(headline_texts, pipeline=pipeline)
        else:
            distributions = []

        headline_out: List[Dict[str, Any]] = []
        source_counts: Dict[str, int] = {}
        signed_scores: List[float] = []
        for item, dist in zip(capped_items, distributions):
            publisher = str(
                item.get("source") or item.get("publisher") or item.get("site") or "unknown"
            )
            source_counts[publisher] = source_counts.get(publisher, 0) + 1
            signed = float(_distribution_to_signed(dist))
            signed_scores.append(signed)

            published_at: Optional[str] = None
            ts = item.get("datetime")
            if isinstance(ts, (int, float)):
                try:
                    published_at = datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
                except (OverflowError, OSError, ValueError):
                    published_at = None

            headline_out.append({
                "title": str(item.get("headline", "")),
                "publisher": publisher,
                "url": item.get("url"),
                "published_at": published_at,
                "score": signed,
                "probabilities": {
                    "positive": float(dist.get("positive", 0.0)),
                    "neutral": float(dist.get("neutral", 0.0)),
                    "negative": float(dist.get("negative", 0.0)),
                },
            })

        raw_sentiment_avg = (
            float(sum(signed_scores) / len(signed_scores)) if signed_scores else None
        )
        dampened_sentiment_score = (
            raw_sentiment_avg * multiplier if raw_sentiment_avg is not None else None
        )

        return {
            "symbol": symbol_u,
            "headlines": headline_out,
            "earnings_catalyst": earnings_catalyst,
            "provider_used": provider_used,
            "source_breakdown": source_counts,
            "raw_sentiment_avg": raw_sentiment_avg,
            "dampened_sentiment_score": dampened_sentiment_score,
        }
    except Exception as exc:
        logger.debug(
            "get_symbol_news_catalyst_details: degraded to empty shape for %s: %s",
            symbol, exc,
        )
        return _empty_news_catalyst_details(symbol)


# ---------------------------------------------------------------------------
# Signal module
# ---------------------------------------------------------------------------

class NewsCatalystSignal(SignalModule):
    """Tier 2.4 — News sentiment + earnings-proximity catalyst signal.

    Score ∈ [-1, +1]: averaged FinBERT / lexicon sentiment over the last
    ``NEWS_LOOKBACK_DAYS`` calendar days, multiplied by an earnings-proximity
    gate (0 within 48 h of earnings, 0.5 within 7 days, 1 otherwise).

    ``pre_compute`` batch-fetches FMP news/earnings data for the full symbol universe
    once per cycle and caches results so ``compute`` is a pure dict lookup
    (no per-symbol network calls in the hot loop).
    """

    name = "news_catalyst"
    required_features: List[str] = []  # No bar-level features required

    def __init__(self) -> None:
        # Per-cycle caches populated by pre_compute
        self._news_scores: Dict[str, float] = {}          # symbol → averaged score
        # Archive-only counterpart of _news_scores, fed to _archive_news_history
        # (never to compute()/the live trading signal): NaN when this cycle
        # genuinely had no news data for the symbol (a fetch/scoring failure,
        # or zero headlines), distinct from a real computed neutral score.
        # _news_scores itself MUST stay a safe finite float always -- it feeds
        # SignalAggregator.aggregate()'s weighted-sum loop, which has no
        # NaN/None guard on SignalOutput.score (a NaN would either crash a
        # None*float multiply or silently corrupt final_score for every other
        # module that cycle). See pre_compute's inline comment for the split.
        self._news_archive_scores: Dict[str, float] = {}
        self._earnings_dt: Dict[str, Optional[datetime]] = {}  # symbol → next earnings
        # Multi-source credibility-weighted aggregate (Sentiment Pipeline Phase 4),
        # keyed by symbol -- see _read_sentiment_credibility_aggregate().
        self._sentiment_credibility: Dict[str, Dict[str, float]] = {}

    def is_active_in_regime(self, macro: MacroEconomicDTO) -> bool:
        """RISK-OFF gate: suppressed during RECESSION/CREDIT EVENT or VIX > 30.

        News/social sentiment is noisiest exactly when it matters least — during
        systemic panics, headline flow reflects fear and forced deleveraging
        rather than idiosyncratic company information, so the module is
        switched off entirely (mirrors signals/rsi2_mean_reversion.py's
        regime gate) rather than down-weighted.
        """
        if macro.market_regime in _RISK_OFF_REGIMES:
            return False
        if macro.vix > _VIX_RISK_OFF_THRESHOLD:
            return False
        return True

    def _prefetch_for_cycle(self, symbols: List[str]) -> None:
        """Run :func:`_prefetch_company_headlines` for this cycle, before the
        first per-symbol news reader (the multi-source ingestion). Same window
        as the headline reader (``NEWS_LOOKBACK_DAYS``). Never raises.

        It records nothing: :func:`_prefetch_company_headlines` swallows its own
        failures, so "it returned" does not mean "it refreshed", and
        :meth:`_score_via_provider` always runs its own pass afterwards (zero
        requests when every symbol is still recent, a re-batch when a slow
        ingestion let them age past ``RECENT_FETCH_SECONDS``)."""
        try:
            from settings import settings as _settings

            if not (
                getattr(_settings, "FMP_NEWS_ENABLED", False)
                and getattr(_settings, "FMP_API_KEY", None)
            ):
                return
            _prefetch_company_headlines(
                symbols, int(_settings.NEWS_LOOKBACK_DAYS), datetime.now(timezone.utc),
            )
        except Exception as exc:  # CONSTRAINT #6: readers still fetch per symbol
            logger.warning("news catalyst cycle prefetch failed: %s", exc)

    def _run_multi_source_ingestion(self, symbols: List[str]) -> None:
        """Fetch, credibility-score, and archive multi-source documents
        (Sentiment Pipeline Phase 3/4: Yahoo RSS/GDELT/EDGAR/StockTwits/...
        per ``settings.SENTIMENT_SOURCES``)
        for every symbol in the universe, once per cycle.

        This is the ONLY call site that invokes
        ``data.sentiment_sources.CompositeSentimentSource`` in the live
        pipeline -- without it, ``sentiment_ingestion_audit`` never
        accumulates rows no matter how much time passes. Dead-letter
        resilient per-symbol (CONSTRAINT #6): one symbol's ingestion failure
        never blocks the others or the rest of ``pre_compute``.

        Gated behind ``settings.SENTIMENT_INGESTION_ENABLED`` (default
        ``False``) -- a complete no-op, no network call attempted, until an
        operator opts in. Two of the four sources (Yahoo RSS, GDELT) need no
        API key, so this is the only way they stay quiet by default the same
        way EDGAR already does via absent credentials.
        """
        try:
            from settings import settings as _settings
            if not _settings.SENTIMENT_INGESTION_ENABLED:
                return
            if not _settings.SENTIMENT_AUDIT_ENABLED:
                return
            from data.sentiment_sources import get_sentiment_source
            source = get_sentiment_source()
            source.reset_cycle()
            # Let a paced source (Yahoo RSS) pick the stalest due symbols of
            # THIS cycle's universe instead of the first ones it reaches.
            plan_cycle = getattr(source, "plan_cycle", None)
            if callable(plan_cycle):
                plan_cycle(symbols)

            def _ingest(symbol: str) -> None:
                try:
                    source.fetch_and_archive(symbol)
                except Exception as exc:
                    logger.warning(
                        "NewsCatalystSignal: multi-source ingestion failed for %s: %s",
                        symbol, exc,
                    )

            # Symbols in parallel (review 2026-11-23: the serial loop took
            # ~34 s for 36 symbols). Each host keeps its own shared, locked
            # rate limiter, FinBERT inference is serialized by _FINBERT_LOCK,
            # and the composite's per-cycle counters are locked.
            workers = max(1, int(_NEWS_FETCH_MAX_WORKERS))
            if len(symbols) <= 1 or workers == 1:
                for symbol in symbols:
                    _ingest(symbol)
            else:
                with ThreadPoolExecutor(
                    max_workers=min(workers, len(symbols)),
                    thread_name_prefix="sentiment-ingest",
                ) as pool:
                    list(pool.map(_ingest, symbols))
            log_summary = getattr(source, "log_cycle_summary", None)
            if callable(log_summary):
                log_summary()
        except Exception as exc:
            logger.warning(
                "NewsCatalystSignal: multi-source ingestion setup failed: %s", exc
            )

    def _read_sentiment_credibility_aggregate(self) -> None:
        """Read this trading day's multi-source credibility-weighted
        aggregate from ``sentiment_ingestion_audit`` (Sentiment Pipeline
        Phase 2-4: ``data/sentiment_sources.py`` writes it, ``signals/
        credibility.py`` scores it). Read-only, no network I/O -- pure DB
        aggregation query. Dead-letter resilient (CONSTRAINT #6): any
        failure degrades to an empty dict, never raises.
        """
        try:
            from data.historical_store import HistoricalStore
            trading_day = HistoricalStore.resolve_trading_day(datetime.now(timezone.utc))
            self._sentiment_credibility = HistoricalStore().get_sentiment_aggregate_by_symbol(
                trading_day
            )
        except Exception as exc:
            logger.warning(
                "NewsCatalystSignal: sentiment credibility aggregate read failed: %s", exc
            )
            self._sentiment_credibility = {}

    def pre_compute(
        self,
        universe_df: pd.DataFrame,
        context: SignalContext,
    ) -> None:
        """Batch-fetch news and earnings for every symbol in the universe.

        Stores results in ``context.news_sentiment_scores`` and
        ``context.earnings_dates`` (ISO-date strings) for orchestrator
        writeback to ``dashboard_df``, AND in instance attributes for
        ``compute()`` to read.

        If the news provider is not configured (``settings.FMP_NEWS_ENABLED``
        + ``FMP_API_KEY``), ``_news_scores``/
        ``_news_archive_scores`` stay empty (no crash, no fabricated
        per-symbol 0.0 either) -- but ``news_history`` archival still runs
        off the free multi-source social aggregate alone (see
        ``_build_archive_scores``).
        """
        self._news_scores = {}
        self._news_archive_scores = {}
        self._earnings_dt = {}

        # Collect symbols from the universe DataFrame -- computed up front so
        # both the multi-source ingestion run below and the headline-provider
        # loop can use it, regardless of whether a provider is configured.
        symbol_col = "Symbol" if "Symbol" in universe_df.columns else None
        if symbol_col is None and len(universe_df.columns) > 0:
            symbol_col = universe_df.columns[0]
        symbols: List[str] = (
            list(universe_df[symbol_col].dropna().astype(str).str.upper().unique())
            if symbol_col is not None else []
        )

        # Multi-source ingestion + credibility scoring + archive (Sentiment
        # Pipeline Phase 3/4) -- runs every cycle, independent of any
        # headline-provider configuration, so StockTwits/GDELT/EDGAR/Yahoo RSS
        # documents accumulate in sentiment_ingestion_audit even when no
        # provider is configured. This is the write side;
        # _read_sentiment_credibility_aggregate() right after is the
        # same-cycle read side (this cycle's own writes land under TODAY's
        # trading_day and are picked up by the read below, since both
        # resolve "now" via the same HistoricalStore.resolve_trading_day()).
        # FMP PR 7: the ingestion above reads the shared news store per symbol
        # (FMPNewsSource -> ensure_fresh), so the batched refresh must run
        # first -- otherwise every warm symbol is fetched one by one, becomes
        # "recent", and the batch below finds nothing left to do (live
        # 2026-12-01: 101 single /news/stock requests + 7 batch ones).
        self._prefetch_for_cycle(symbols)
        self._run_multi_source_ingestion(symbols)
        self._read_sentiment_credibility_aggregate()
        context.sentiment_credibility_scores = dict(self._sentiment_credibility)

        from settings import settings as _settings

        fmp_available = bool(
            getattr(_settings, "FMP_NEWS_ENABLED", False)
            and getattr(_settings, "FMP_API_KEY", None)
        )
        pipeline: Optional[Any] = None
        if not fmp_available:
            logger.info(
                "NewsCatalystSignal: no headline provider configured "
                "(FMP_NEWS_ENABLED+FMP_API_KEY) — "
                "headline scores will be 0.0; free multi-source social "
                "sentiment (if any) still archives to news_history and "
                "contributes via the live blend (see compute())."
            )
            # Still surface empty dicts to context so orchestrator writeback
            # doesn't fail
            context.news_sentiment_scores = {}
            context.earnings_dates = {}
        else:
            pipeline = self._score_via_provider(symbols, context)

        # Archive the SAME headline+social blend compute() uses for the live
        # trading signal (see _build_archive_scores) -- runs regardless of
        # whether a provider is configured, so free multi-source sentiment
        # alone still accumulates real point-in-time history instead of
        # news_history staying permanently empty for operators with no key.
        self._archive_news_history(self._build_archive_scores(symbols))

        logger.info(
            "NewsCatalystSignal.pre_compute: scored %d symbols "
            "(FinBERT=%s).",
            len(self._news_scores),
            pipeline is not None,
        )

    def _score_via_provider(
        self,
        symbols: List[str],
        context: SignalContext,
    ) -> Optional[Any]:
        """Batch-score headlines for every symbol via the provider-agnostic
        :func:`fetch_company_headlines` / :func:`fetch_next_earnings_any`
        dispatchers (FMP-only),
        populating ``self._news_scores``/``self._news_archive_scores``/
        ``self._earnings_dt`` and the context writeback fields.

        Returns the FinBERT pipeline used (``None`` on lexicon fallback) so
        the caller can log it. Only called when at least one provider is
        available -- see ``pre_compute``.

        """
        from settings import settings as _settings

        pipeline = _get_finbert_pipeline() if _settings.FINBERT_ENABLED else None

        lookback = int(_settings.NEWS_LOOKBACK_DAYS)
        suppress_h = float(_settings.NEWS_EARNINGS_SUPPRESS_HOURS)
        dampen_d = float(_settings.NEWS_EARNINGS_DAMPEN_DAYS)
        now = datetime.now(timezone.utc)

        # Phase 1 -- network only (earnings + headlines), fanned out over a
        # small thread pool: each symbol's two fetches are independent, and
        # FMP's own shared cross-process throttle (data/fmp_client.py) paces
        # the requests, so no extra courtesy delay is needed here.
        # FMP PR 5: refresh the warm symbols' stored news with one merged
        # stream per batch first; the per-symbol reads below then find them
        # recent. Cold/gap/lagging symbols are left to the per-symbol path.
        # (FMP PR 7: pre_compute also ran it before the sentiment ingestion
        # that reads the store first. This second pass always runs: it sends
        # no request while every symbol is recent, and re-batches them when a
        # slow ingestion outlasted RECENT_FETCH_SECONDS or the first failed.)
        _prefetch_company_headlines(symbols, lookback, now)
        fetched = _fetch_symbol_inputs_all(symbols, lookback)

        # Phase 2 -- scoring (FinBERT is not shared across threads) and every
        # write, serially in the original symbol order, so the dicts come out
        # identical (values AND insertion order) to the old serial loop.
        for symbol in symbols:
            next_earnings, news_items, fetch_exc = fetched[symbol]
            # Same as the serial loop: the earnings date is recorded as soon
            # as its fetch returned, even if the headline fetch then failed.
            if next_earnings is not _FETCH_NOT_REACHED:
                self._earnings_dt[symbol] = next_earnings
            try:
                if fetch_exc is not None:
                    raise fetch_exc
                headlines = [
                    item.get("headline", "") for item in news_items if item.get("headline")
                ]
                # Batched (+ content-hash cached) FinBERT/lexicon scoring --
                # replaces the old one-headline-at-a-time _score_headline loop.
                # Scoring is local (no network call).
                distributions = score_headlines(headlines, pipeline=pipeline)
                scores = [_distribution_to_signed(d) for d in distributions]
                raw = float(sum(scores) / len(scores)) if scores else 0.0
                multiplier = _earnings_proximity_multiplier(
                    next_earnings, now, suppress_h, dampen_d
                )
                live_score = max(-1.0, min(1.0, raw * multiplier))
                self._news_scores[symbol] = live_score
                # Archive honestly: NaN when there were genuinely zero
                # headlines to score this cycle (real "no data", not a
                # computed neutral) -- save_news_sentiment already NaN-shapes
                # this to a NULL row rather than a fabricated 0.0. The live
                # score above is unaffected either way (see __init__'s
                # comment on why it must stay a safe finite float).
                self._news_archive_scores[symbol] = live_score if scores else float("nan")
            except Exception as exc:
                logger.warning(
                    "NewsCatalystSignal.pre_compute: error for %s: %s", symbol, exc
                )
                # Live score: safe finite neutral (see __init__'s comment —
                # aggregate() cannot tolerate NaN/None here). Archive: honest
                # NaN — a fetch/scoring failure is real "no data", never a
                # fabricated neutral reading.
                self._news_scores[symbol] = 0.0
                self._news_archive_scores[symbol] = float("nan")

        # Populate context for orchestrator writeback to dashboard_df columns
        context.news_sentiment_scores = dict(self._news_scores)
        context.earnings_dates = {
            sym: (dt.strftime("%Y-%m-%d") if dt is not None else "")
            for sym, dt in self._earnings_dt.items()
        }
        return pipeline

    def _social_earnings_multiplier(self, symbol: str) -> float:
        """The earnings-proximity multiplier (0 within the suppress window,
        0.5 within the dampen window / the 24h after earnings, else 1) for the
        SOCIAL half of the blend (audit f0210).

        The headline half is already multiplied in ``_score_via_provider``;
        the credibility-weighted social aggregate used to bypass the gate, so
        a symbol 10 hours from earnings still traded on full-strength social
        sentiment. ``hw*(raw*m) + sw*(social*m)`` is ``m * blend``, so
        damping the social half alone gives the gated blend without double
        damping the headline. An unknown earnings date is full strength (the
        module's existing "could not check" limit)."""
        from settings import settings as _settings

        return _earnings_proximity_multiplier(
            self._earnings_dt.get(symbol),
            datetime.now(timezone.utc),
            float(_settings.NEWS_EARNINGS_SUPPRESS_HOURS),
            float(_settings.NEWS_EARNINGS_DAMPEN_DAYS),
        )

    def _build_archive_scores(self, symbols: List[str]) -> Dict[str, float]:
        """Build the score actually written to ``news_history`` for each
        symbol -- the SAME headline+social blend ``compute()`` returns for
        the live trading signal (not just the raw headline score),
        so the archived/charted history matches what was actually traded on.

        Runs off ``self._sentiment_credibility`` (populated by
        ``_read_sentiment_credibility_aggregate()`` every cycle, independent
        of headline-provider configuration) even when ``self._news_archive_scores`` is
        empty -- a symbol with real free multi-source social data but no
        news headline still gets a real archived value, not a forced
        NaN. ``NaN`` only when BOTH sides genuinely have nothing for that
        symbol this cycle (CONSTRAINT #4).
        """
        headline_weight, social_weight = _resolve_social_blend_weights()
        out: Dict[str, float] = {}
        for symbol in symbols:
            headline_raw = self._news_archive_scores.get(symbol, float("nan"))
            has_headline = not math.isnan(headline_raw)

            social_entry = self._sentiment_credibility.get(symbol)
            social_raw = (
                social_entry.get("credibility_weighted_sentiment", float("nan"))
                if social_entry is not None else float("nan")
            )
            has_social = social_entry is not None and not math.isnan(social_raw)
            if has_social:
                social_raw = social_raw * self._social_earnings_multiplier(symbol)

            if has_headline and has_social:
                out[symbol] = headline_weight * headline_raw + social_weight * social_raw
            elif has_headline:
                out[symbol] = headline_raw
            elif has_social:
                out[symbol] = social_raw
            else:
                out[symbol] = float("nan")
        return out

    @staticmethod
    def _archive_news_history(scores: Dict[str, float]) -> None:
        """Forward-archive this cycle's news-sentiment scores (best-effort).

        No backtest reads this data yet (see HistoricalStore's news_history
        DDL comment) — this purely accumulates real point-in-time history so
        one becomes possible later. Gated by settings.NEWS_HISTORY_CAPTURE_ENABLED;
        a write failure is logged and never propagated (CONSTRAINT #6).
        """
        try:
            from settings import settings as _settings
            if not _settings.NEWS_HISTORY_CAPTURE_ENABLED or not scores:
                return
            from data.historical_store import HistoricalStore
            HistoricalStore().save_news_sentiment(scores, datetime.now(timezone.utc))
        except Exception as exc:
            logger.warning("NewsCatalystSignal: news_history archive failed: %s", exc)

    def _measured_inputs(self, symbol: str) -> Tuple[bool, float]:
        """``(had_real_headlines, social_score)`` for ``symbol`` from this
        cycle's pre_compute state; ``social_score`` is NaN when no social
        reading was measured. Shared by compute() and is_missing_input()."""
        archive_raw = self._news_archive_scores.get(symbol, float("nan"))
        had_real_headlines = not math.isnan(archive_raw)

        social_entry = self._sentiment_credibility.get(symbol)
        social_score = float("nan")
        if social_entry is not None:
            # credibility_weighted_sentiment can be NaN when
            # HistoricalStore.get_sentiment_aggregate_by_symbol's weight_sum
            # underflows (<= 1e-12) with a document still present; treated
            # as "no social reading" (an unguarded NaN would corrupt every
            # module's contribution via the aggregator's score * weight).
            try:
                social_score = float(social_entry.get("credibility_weighted_sentiment", float("nan")))
            except (TypeError, ValueError):
                social_score = float("nan")
            if math.isfinite(social_score):
                # Earnings-proximity gate on the social half (audit f0210).
                social_score *= self._social_earnings_multiplier(symbol)
        return had_real_headlines, social_score

    def is_missing_input(self, ticker: str, output: SignalOutput) -> bool:
        """Neither the headline score nor a social reading was measured for
        ``ticker`` this cycle (``SignalModule.is_missing_input``): compute()
        then returns the 0.0 headline placeholder, which is not a score."""
        had_real_headlines, social_score = self._measured_inputs(str(ticker).upper())
        return not had_real_headlines and not math.isfinite(social_score)

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        """Return the credibility-weighted blend of the FMP-headline
        score and the multi-source social sentiment aggregate for this symbol.

        Gracefully degrades to headline-only (``News_Sentiment``'s own
        meaning is unchanged) when no multi-source social documents exist
        for this symbol this trading day, and to social-only when no
        headline was scored this cycle -- never a fabricated score on
        either side (CONSTRAINT #4). See
        ``settings.SENTIMENT_SOCIAL_BLEND_WEIGHT``.
        """
        symbol = str(row.get("Symbol", row.get("Ticker", ""))).upper()
        headline_score = self._news_scores.get(symbol, 0.0)
        # confidence reflects whether this symbol had a genuinely
        # non-fabricated headline score this cycle, not merely whether a
        # provider was configured. _news_scores[symbol] is always populated
        # (with a deliberate 0.0 fallback -- see __init__'s comment) whenever
        # a provider is configured, even on a real zero-headline day, so
        # `symbol in self._news_scores` alone can't distinguish "scored real
        # headlines" from "no headlines, fell back to neutral". _news_archive_scores
        # is the honest counterpart: it stays NaN exactly on that zero-headline/
        # fetch-error day (see _score_via_provider), so it's the correct signal here.
        had_real_headlines, social_score = self._measured_inputs(symbol)
        confidence = 0.75 if had_real_headlines else 0.5
        has_social = math.isfinite(social_score)

        # Graduated degrade over the two inputs (the same rule as
        # _build_archive_scores): blend only when BOTH were measured. An
        # unmeasured headline score is a 0.0 placeholder in _news_scores,
        # and blending it in diluted a real social reading by
        # headline_weight. Neither measured -> the module's existing "no
        # signal" result (headline_score, the 0.0 neutral).
        blend_suffix = ""
        if had_real_headlines and has_social:
            headline_weight, social_weight = _resolve_social_blend_weights()
            score = headline_weight * headline_score + social_weight * social_score
            blend_suffix = f" [social blend w={social_weight:.2f}]"
        elif has_social:
            score = social_score
            blend_suffix = " [social only]"
        else:
            score = headline_score

        if score > 0.1:
            direction = f"positive (+{score:.2f})"
        elif score < -0.1:
            direction = f"negative ({score:.2f})"
        else:
            direction = "neutral"

        earnings = self._earnings_dt.get(symbol)
        suffix = (
            f" [earnings {earnings.strftime('%Y-%m-%d')}]"
            if earnings else ""
        )
        return SignalOutput(
            score=score,
            confidence=confidence,
            explanation=(
                f"News sentiment: {direction}{suffix}{blend_suffix}."
            ),
        )


# Auto-register with the global signal registry
global_registry.register(NewsCatalystSignal())
