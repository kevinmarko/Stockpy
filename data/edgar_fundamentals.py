"""SEC EDGAR fundamentals fetcher. Resolves a ticker to its CIK via the SEC company-tickers file and pulls XBRL company facts from data.sec.gov, with polite request throttling (~10 req/s) and a compliant User-Agent, to supply point-in-time historical fundamentals for backfill."""

import http.client
import json
import logging
import threading
import time
import urllib.request
import urllib.error
from pathlib import Path
from datetime import date
from typing import Dict, Any, Optional, Tuple, Sequence
import math

import pandas as pd
import numpy as np

logger = logging.getLogger(__name__)

# SEC's fair-access policy asks every client to identify itself. The operator's
# own settings.EDGAR_USER_AGENT is sent when set; this names only the project,
# so the public code carries nobody's address.
USER_AGENT = "InvestYo_Quant_Platform (github.com/kevinmarko/stockpy)"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_FACTS_URL_TEMPLATE = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SEC_SUBMISSIONS_URL_TEMPLATE = "https://data.sec.gov/submissions/CIK{cik}.json"

# The ONLY two top-level XBRL namespaces `extract_shares` / `compute_pit_ratios`
# below ever read from (`facts.get("facts", {}).get("dei"/"us-gaap", {})`).
# `companyfacts` payloads can carry other, filer-specific namespaces --
# notably a custom `ffd` ("fee footnote data" / Rule 456/457 registration-fee
# tagging) namespace on frequent shelf-takedown filers. JPMorgan Chase runs an
# extremely high-cadence structured-notes/CD program and files a Rule 424(b)(2)
# pricing supplement most business days; each one tags `ffd:NrrtvMaxAggtOfferingPric`
# (and friends) with its own `filed` date. Those facts carry no fundamentals
# data whatsoever, but scripts/backfill_edgar_fundamentals.py::get_all_filed_dates
# used to scan every namespace indiscriminately, so JPM alone picked up ~90
# extra "report dates" -- one per structured-note pricing supplement instead of
# per real 10-K/10-Q -- while every other ticker (whose companyfacts payload
# has no such non-fundamentals namespace) was unaffected. Scoping the date scan
# to the same namespaces the ratio/share extraction actually reads keeps the
# two in lockstep by construction instead of by convention.
FUNDAMENTALS_NAMESPACES = ("dei", "us-gaap")

_cik_cache = {}
_last_request_time = 0.0
_REQUEST_DELAY = 0.15  # 10 req/sec limit, so 150ms delay is safe

# This module is used from a ThreadPoolExecutor by the backfill script, so the
# rate-limit throttle and the lazy CIK-cache build MUST be thread-safe. The
# throttle lock guarantees SEC's ≤10 req/s limit is honoured for ANY worker
# count (the worker count is then purely a memory/throughput knob, never a
# compliance knob). The CIK lock stops W threads racing to fetch the multi-MB
# company_tickers.json at once.
_throttle_lock = threading.Lock()
_cik_lock = threading.Lock()
# time.monotonic() until which a failed company_tickers.json download is
# remembered (guarded by _cik_lock): get_cik returns None without asking SEC
# again, so a serial pre-warm while sec.gov is unreachable pays one timeout,
# not one per symbol. 0.0 = no failure remembered.
_cik_fetch_failed_until = 0.0

# Cross-process state-file path, monkeypatchable so tests never touch the real
# machine-shared LOCAL_DATA_ROOT (see tests/test_edgar_fundamentals.py's
# `test_throttle_serializes_request_issuance`, which redirects this to a
# `tmp_path` location). `None` (the default) means "resolve from settings at
# call time" -- see `_edgar_throttle_state_path()`.
_edgar_throttle_state_path_override = None

def _edgar_throttle_state_path() -> Path:
    if _edgar_throttle_state_path_override is not None:
        return _edgar_throttle_state_path_override
    from settings import settings as _settings
    return _settings.LOCAL_DATA_ROOT / "rate_limits" / "edgar.state"

def _throttle():
    global _last_request_time
    # The lock is held ACROSS the sleep on purpose — that is what serializes
    # request *issuance* so consecutive requests are spaced >= _REQUEST_DELAY.
    # Releasing before sleeping would let every waiting thread compute the same
    # gap and wake together (a thundering herd that breaks SEC's limit exactly
    # when concurrency is added). The actual download (urlopen) happens outside
    # this lock, so downloads still overlap. monotonic (not time.time) so an NTP
    # step can't make `elapsed` go negative and skip the delay.
    #
    # This is the in-process layer only (threads within THIS process). A
    # second, cross-process layer follows -- see
    # data/cross_process_throttle.py's module docstring for why SEC's ~10 req/s
    # budget is per-account (i.e. per SOURCE IP for an anonymous User-Agent),
    # not per-process, and why this repo's many concurrent git worktrees need
    # both layers, not just this one.
    with _throttle_lock:
        now = time.monotonic()
        elapsed = now - _last_request_time
        if elapsed < _REQUEST_DELAY:
            time.sleep(_REQUEST_DELAY - elapsed)
        _last_request_time = time.monotonic()

    from data.cross_process_throttle import wait_turn
    wait_turn(_edgar_throttle_state_path(), _REQUEST_DELAY)

# Cooldown/circuit-breaker state -- see docs/module_efficiency_redundancy_audit.md's
# F8: this fetcher had the in-process/cross-process spacing throttle above
# but no breaker at all, unlike its siblings in data/fmp_client.py and
# data/sentiment_sources.py (GDELT). Mirrors both of those exactly, scoped
# to a state-check-and-bookkeeping addition around _http_get's existing
# single-attempt call -- deliberately NOT also adding a retry loop, which
# would be a materially bigger behavior change to a function two existing
# callers (get_cik, fetch_companyfacts) already wrap in their own
# degrade-gracefully except blocks.
_edgar_consecutive_failures = 0
_edgar_cooldown_until = 0.0
_edgar_cooldown_logged = False


class EdgarUnavailable(Exception):
    """Raised internally when an EDGAR request was skipped because the
    cooldown is open. Named for the CONDITION (the host is not serving us),
    matching data/sentiment_sources.py::GDELTUnavailable's convention.
    Callers' existing broad ``except Exception`` blocks (get_cik,
    fetch_companyfacts) already catch this and degrade to None/{}
    (CONSTRAINT #6) -- it never needs special-casing at the call sites."""


def reset_edgar_rate_limiter() -> None:
    """Clear the breaker's state (consecutive-failure count, cooldown). For
    tests; never needed on the normal path. Does NOT reset the spacing
    throttle's _last_request_time -- that has its own established reset
    convention via _throttle_lock, and no existing test needed it reset."""
    global _edgar_consecutive_failures, _edgar_cooldown_until, _edgar_cooldown_logged
    global _cik_fetch_failed_until
    with _throttle_lock:
        _edgar_consecutive_failures = 0
        _edgar_cooldown_until = 0.0
        _edgar_cooldown_logged = False
    with _cik_lock:
        _cik_fetch_failed_until = 0.0


def _edgar_in_cooldown() -> bool:
    """True when the breaker is inside a post-failure cooldown, so the
    caller must skip the request entirely rather than issue one that will
    almost certainly fail. Mirrors data/fmp_client.py::_fmp_in_cooldown."""
    global _edgar_cooldown_logged
    with _throttle_lock:
        if _edgar_cooldown_until <= 0.0:
            return False
        remaining = _edgar_cooldown_until - time.monotonic()
        if remaining <= 0:
            return False
        if not _edgar_cooldown_logged:
            logger.warning(
                "EDGAR cooldown active for another %.0fs after %d consecutive "
                "failed requests (429/5xx/transport error); skipping EDGAR calls until it "
                "expires (every other data source is unaffected).",
                remaining, _edgar_consecutive_failures,
            )
            _edgar_cooldown_logged = True
        return True


def _edgar_note_failure(threshold: int, cooldown_seconds: float) -> None:
    """Record one failed request -- a 429, a 5xx or a transport error
    (connection refused/reset, DNS failure, timeout). Opens the cooldown once
    ``threshold`` CONSECUTIVE ones have been seen. Mirrors
    data/fmp_client.py::_fmp_note_failure."""
    global _edgar_consecutive_failures, _edgar_cooldown_until, _edgar_cooldown_logged
    with _throttle_lock:
        _edgar_consecutive_failures += 1
        if threshold > 0 and _edgar_consecutive_failures >= threshold:
            _edgar_cooldown_until = time.monotonic() + max(0.0, cooldown_seconds)
            _edgar_cooldown_logged = False


def _edgar_note_answered() -> None:
    """Record that the host gave us a response, clearing the
    consecutive-failure run and any open cooldown. Mirrors
    data/fmp_client.py::_fmp_note_answered."""
    global _edgar_consecutive_failures, _edgar_cooldown_until, _edgar_cooldown_logged
    with _throttle_lock:
        _edgar_consecutive_failures = 0
        _edgar_cooldown_until = 0.0
        _edgar_cooldown_logged = False


def _http_get(url: str) -> bytes:
    if _edgar_in_cooldown():
        raise EdgarUnavailable("EDGAR cooldown is open; request skipped.")

    from settings import settings as _settings
    threshold = int(getattr(_settings, "EDGAR_COOLDOWN_THRESHOLD", 3))
    cooldown_seconds = float(getattr(_settings, "EDGAR_COOLDOWN_SECONDS", 300.0))

    _throttle()
    user_agent = str(getattr(_settings, "EDGAR_USER_AGENT", "") or "").strip() or USER_AGENT
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    try:
        # Bandit B310: `url` is always an internally-built SEC EDGAR API URL
        # (fixed https:// base + resolved CIK/accession), never raw external
        # input.
        with urllib.request.urlopen(req, timeout=10) as response:  # nosec B310
            result = response.read()
        _edgar_note_answered()
        return result
    except urllib.error.HTTPError as exc:
        logger.warning("HTTP %d for %s", exc.code, url)
        if exc.code == 429 or 500 <= exc.code < 600:
            _edgar_note_failure(threshold, cooldown_seconds)
        else:
            # A definite non-retriable answer (403, 404, ...) -- clears the
            # breaker the same way a 200 does, matching
            # _fmp_note_answered's documented reasoning: "we are not
            # allowed"/"that doesn't exist" is not evidence the HOST is down.
            _edgar_note_answered()
        raise
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        # A transport error (refused/reset connection, DNS failure, socket
        # timeout, truncated response) counts toward the breaker like a
        # 429/5xx, mirroring data/fmp_client.py::_fmp_get: "the host is not
        # answering" costs the same as "the host is refusing us" (a full
        # timeout per request), and has the same remedy.
        logger.warning("EDGAR transport error for %s: %s: %s", url, type(exc).__name__, exc)
        _edgar_note_failure(threshold, cooldown_seconds)
        raise

_CIK_OVERRIDES = {
    "XOM": "0000034088",  # Exxon Mobil Corp parent (not recent 2024 merger entity 0002115436)
}

def cik_map_loaded() -> bool:
    """True once SEC's ticker map (fresh, from disk, or the stale fallback) is
    in memory. After a ``get_cik`` miss it tells "SEC lists no such ticker"
    (True) from "the map could not be loaded" (False, a failed lookup)."""
    return bool(_cik_cache)


def get_cik(symbol: str) -> Optional[str]:
    """Resolve a symbol to its 10-digit CIK string. Caches in memory (thread-safe)."""
    return get_cik_status(symbol)[0]


def get_cik_status(symbol: str) -> Tuple[Optional[str], bool]:
    """``(cik, map_loaded)``: :func:`get_cik`'s answer plus whether the answer
    came from a loaded ticker map. ``(None, True)`` means SEC lists no such
    ticker; ``(None, False)`` means the map could not be loaded (a failed
    lookup). Decided inside the same branches that produce the CIK, so a map
    another thread loads a moment later cannot turn a failed lookup into a
    false "no such ticker" the way a separate :func:`cik_map_loaded` call can."""
    symbol = symbol.upper()
    if symbol in _CIK_OVERRIDES:
        return _CIK_OVERRIDES[symbol], True
    global _cik_fetch_failed_until
    if not _cik_cache:
        # Double-checked lock: only the first thread to find an empty cache
        # fetches company_tickers.json; the rest block, then read the populated
        # cache. Without this, W concurrent workers would each pull the multi-MB
        # file. The re-check inside the lock handles the thread that lost the race.
        with _cik_lock:
            if not _cik_cache:
                if time.monotonic() < _cik_fetch_failed_until:
                    # A download failed moments ago: don't pay another
                    # timeout per symbol (see _cik_fetch_failed_until).
                    return None, False
                # The ticker map is the same all day: a copy on disk younger than
                # a day (written by this module or by EdgarSource, which shares
                # it) replaces the multi-MB download entirely.
                from data import edgar_disk_cache
                disk_map = edgar_disk_cache.read_cik_map()
                if disk_map:
                    _cik_cache.update(disk_map)
                    return _cik_cache.get(symbol), True
                try:
                    data = json.loads(_http_get(SEC_TICKERS_URL).decode("utf-8"))
                    # SEC's company_tickers.json is not guaranteed to be
                    # collision-free (ticker reuse across mergers/spin-offs);
                    # _CIK_OVERRIDES above is the vetted, tested fix for a
                    # known collision (XOM) -- this keeps the original,
                    # long-standing "last entry wins" semantics rather than
                    # silently changing conflict resolution for every other
                    # ticker on an unverified ordering assumption.
                    _cik_cache.update(edgar_disk_cache.cik_map_from_payload(data))
                    if not _cik_cache:
                        # A 200 that parses to no tickers is no map, not "SEC
                        # lists nothing": take the failure path (stale copy or
                        # cooldown), never report every symbol as no_cik.
                        raise ValueError("SEC ticker map parsed to no tickers")
                    edgar_disk_cache.write_cik_map(_cik_cache)
                except Exception as exc:
                    _cik_cache.clear()  # never keep a half-built map
                    from settings import settings as _settings
                    window = max(0.0, float(getattr(_settings, "EDGAR_COOLDOWN_SECONDS", 300.0)))
                    stale_map = edgar_disk_cache.read_cik_map(allow_stale=True)
                    if stale_map:
                        # SEC is not answering: the last map we saw (companies
                        # rarely change ticker) beats no map at all.
                        _cik_cache.update(stale_map)
                        logger.warning(
                            "Failed to fetch SEC tickers: %s; using the stale on-disk CIK map.", exc,
                        )
                        return _cik_cache.get(symbol), True
                    _cik_fetch_failed_until = time.monotonic() + window
                    logger.warning(
                        "Failed to fetch SEC tickers: %s (not retried for %.0fs)", exc, window,
                    )
                    return None, False

    return _cik_cache.get(symbol), bool(_cik_cache)

def fetch_companyfacts_status(cik: str) -> Tuple[Dict[str, Any], bool]:
    """``(facts, not_found)``: the raw companyfacts XBRL JSON from EDGAR, plus
    whether SEC answered HTTP 404 (this CIK has no companyfacts: a definite
    answer, unlike a timeout/5xx/breaker-open, which is only "try later").

    ``facts`` is ``{}`` on any failure; ``not_found`` is True only for a 404.
    """
    url = SEC_FACTS_URL_TEMPLATE.format(cik=cik)
    try:
        return json.loads(_http_get(url).decode("utf-8")), False
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            logger.debug("No companyfacts for CIK %s (HTTP 404).", cik)
            return {}, True
        logger.warning("Failed to fetch facts for CIK %s: %s", cik, exc)
        return {}, False
    except Exception as exc:
        logger.warning("Failed to fetch facts for CIK %s: %s", cik, exc)
        return {}, False


def fetch_companyfacts(cik: str) -> Dict[str, Any]:
    """Fetch the raw companyfacts XBRL JSON from EDGAR. ``{}`` on any failure
    (use :func:`fetch_companyfacts_status` to tell a 404 from a transient one)."""
    return fetch_companyfacts_status(cik)[0]


def fetch_submissions(cik: str) -> Dict[str, Any]:
    """Fetch the raw per-company ``submissions`` JSON (the filing index) from EDGAR. ``{}`` on any
    failure (timeout, 404, 5xx, breaker open), like :func:`fetch_companyfacts`."""
    url = SEC_SUBMISSIONS_URL_TEMPLATE.format(cik=cik)
    try:
        return json.loads(_http_get(url).decode("utf-8"))
    except Exception as exc:
        logger.warning("Failed to fetch submissions for CIK %s: %s", cik, exc)
        return {}


def current_filing_marker(cik: str, max_age_seconds: float, *,
                          now: Optional[float] = None) -> Optional[str]:
    """Newest-filing marker of ``cik`` (``edgar_disk_cache.latest_filing_marker``), read through the
    shared on-disk submissions cache so a symbol costs at most one submissions download per
    ``max_age_seconds`` across every caller. ``""`` = answered, no relevant filing; ``None`` =
    unavailable (download failed): callers must not treat that as "nothing changed" for a safety
    decision, and never as a new filing. Never raises."""
    from data import edgar_disk_cache
    try:
        payload = edgar_disk_cache.get_submissions(cik, fetch_submissions, max_age_seconds, now=now)
    except Exception as exc:  # noqa: BLE001 -- the check is an optimisation (CONSTRAINT #6)
        logger.warning("Filing check failed for CIK %s: %s", cik, exc)
        return None
    if payload is None:
        return None
    return edgar_disk_cache.latest_filing_marker(payload)


def _as_of_day(max_date: str) -> Optional[date]:
    """``YYYY-MM-DD`` (or a longer ISO string) -> ``date``; ``None`` if unparseable."""
    try:
        return date.fromisoformat(str(max_date).strip()[:10])
    except ValueError:
        return None


def extract_ttm_fact(facts: Dict[str, Any], fact_name: str, max_date: str, *,
                     unit: str = "USD") -> Optional[float]:
    """Trailing-twelve-month value of a FLOW fact (income statement / cash
    flow: EPS, NetIncomeLoss, Revenues, OperatingIncomeLoss,
    PaymentsOfDividends, ...) as of ``max_date``.

    Delegates to ``data/fundamentals_crosscheck.py::edgar_flow_ttm`` (the one
    TTM builder for EDGAR companyfacts): the latest fiscal-year total or the
    sum of the four latest discrete quarters, whichever ends later, using only
    points filed on or before ``max_date``. ``None`` -- never a lone quarter
    or a year-to-date figure -- when neither is complete.
    """
    from data.fundamentals_crosscheck import edgar_flow_ttm
    as_of = _as_of_day(max_date)
    if as_of is None:
        return None
    v, _why = edgar_flow_ttm(facts, fact_name, as_of, unit=unit)
    return None if v is None else v.value


def extract_latest_instant(facts: Dict[str, Any], fact_name: str, max_date: str, *,
                           unit: str = "USD", namespace: str = "us-gaap") -> Optional[float]:
    """Latest INSTANT (balance-sheet / cover-page) value of ``fact_name``:
    the point with the latest ``end`` among those filed on or before
    ``max_date`` (``data/fundamentals_crosscheck.py::edgar_latest_instant``).
    ``None`` when absent."""
    from data.fundamentals_crosscheck import edgar_latest_instant
    as_of = _as_of_day(max_date)
    if as_of is None:
        return None
    v = edgar_latest_instant(facts, fact_name, as_of, unit=unit, namespace=namespace)
    return None if v is None else v.value


def extract_shares(facts: Dict[str, Any], report_date: str) -> float:
    """Resolve shares outstanding as-of report_date.

    Prefers ``dei:EntityCommonStockSharesOutstanding`` (the cover-page fact
    EDGAR filings report shares against), read through
    ``data/fundamentals_crosscheck.py::edgar_shares``: the latest filing on or
    before ``report_date``, with every share class on that cover page SUMMED.
    A multi-class issuer files one dei record per class for the same date;
    the plain latest-instant read kept only one of them and understated the
    share count (and so the persisted ``market_cap``, and the ``pb_ratio`` /
    ``dividend_yield`` derived from it) -- audit w318. Falls back to the
    us-gaap ``CommonStockSharesOutstanding`` instant (latest ``end`` filed on
    or before ``report_date``) when dei is absent. Returns 0.0 (never
    fabricated -- callers already guard `shares > 0` before dividing) when
    neither is available.
    """
    from data.fundamentals_crosscheck import edgar_shares
    as_of = _as_of_day(report_date)
    if as_of is not None:
        dei, _why = edgar_shares(facts, as_of)
        if dei is not None:
            return float(dei.value)
    val = extract_latest_instant(facts, "CommonStockSharesOutstanding", report_date,
                                 unit="shares", namespace="us-gaap")
    if val is not None:
        return float(val)
    return 0.0


# A cover page can state its share count in the wrong unit (AJG 2020: 190
# trillion) or that of a shell (FOX: 1). On 2026-12-28, over 481 filers, every
# count off from the filer's others by more than 200x was such an error; real
# splits and mergers stayed under it. No listed company is assumed to have fewer
# than 100,000 shares or more than a trillion (the largest have a few hundred billion).
MIN_PLAUSIBLE_SHARES = 100_000
MAX_PLAUSIBLE_SHARES = 1e12
MAX_SHARE_COUNT_RATIO = 200.0
SHARE_COUNT_HISTORY = 8


def share_count_plausible(shares: float, prior: Sequence[float]) -> bool:
    """Whether ``shares`` can be this filer's share count, given its counts at
    earlier report dates (``prior``, oldest first; never a later one).

    It must be between the two bounds, and within ``MAX_SHARE_COUNT_RATIO`` of
    at least half of the last ``SHARE_COUNT_HISTORY`` different prior counts
    that are. Half, so one bad filing does not reject the good one after it, and
    a real change of that size is accepted once enough new counts agree. A date
    with no new cover page repeats the last count, so a run of equal counts is
    one, and the run ``shares`` itself continues is not evidence for it. With no
    usable prior count only the bounds apply.
    """
    if not MIN_PLAUSIBLE_SHARES <= shares <= MAX_PLAUSIBLE_SHARES:  # also False for NaN
        return False
    seen: list = []
    for p in prior:
        if MIN_PLAUSIBLE_SHARES <= p <= MAX_PLAUSIBLE_SHARES and (not seen or p != seen[-1]):
            seen.append(p)
    if seen and seen[-1] == shares:
        seen.pop()
    seen = seen[-SHARE_COUNT_HISTORY:]
    agree = sum(1 / MAX_SHARE_COUNT_RATIO < shares / p < MAX_SHARE_COUNT_RATIO for p in seen)
    return 2 * agree >= len(seen)


def _first_ttm(facts: Dict[str, Any], concepts, report_date: str, *, unit: str = "USD"):
    """``(value, SourceValue)`` for the first concept with a complete TTM."""
    from data.fundamentals_crosscheck import edgar_flow_ttm
    as_of = _as_of_day(report_date)
    if as_of is None:
        return None, None
    for c in concepts:
        v, _why = edgar_flow_ttm(facts, c, as_of, unit=unit)
        if v is not None:
            return v.value, v
    return None, None


# A P/B or P/E below these means the filing's share count or EPS belongs to
# another share class than the price (BRK-B: Class A units, Class B price) or is
# broken (FOX's cover page says 1 share). On 2026-12-28 the lowest other stored
# P/B was 0.08 and P/E 0.92.
MIN_PLAUSIBLE_PB = 0.01
MIN_PLAUSIBLE_PE = 0.1


def compute_pit_ratios(facts: Dict[str, Any], report_date: str, price: float, shares: float) -> Dict[str, float]:
    """Compute fundamental ratios as they would have appeared on report_date.

    Point-in-time: only XBRL points with ``filed <= report_date`` are read, so
    a later filing (a new quarter or a restatement) never changes the result.

    Period basis (one basis per ratio, never a mix of durations):

    * FLOW facts -- EPS, NetIncomeLoss, OperatingIncomeLoss, revenue
      (``REVENUE_CONCEPTS``), PaymentsOfDividends -- are trailing twelve months as of
      ``report_date`` (latest fiscal-year total, or the sum of the four latest
      discrete quarters, whichever ends later). Before 2026-11-18 the point
      with the latest ``filed`` date was used whatever its duration, so a
      10-Q's 3-month EPS gave a PE 4x too high and the dividend yield
      sawtoothed Q1/Q2/Q3/10-K (1%/2%/3%/4%) on year-to-date cash flows.
    * INSTANT facts -- StockholdersEquity, LongTermDebt, AssetsCurrent,
      LiabilitiesCurrent -- are the latest balance-sheet value.
    * ``operating_margin`` needs OperatingIncomeLoss and revenue TTMs ending on
      the SAME date; otherwise NaN. ``grossMargins`` (the vendors' key, read from
      raw_json by the point-in-time quality score) likewise needs GrossProfit, or
      revenue less CostOfRevenue, ending on that date.
    * ``debt_to_equity`` is a plain ratio (1.5, not 150), matching the live
      ``fundamentals_history`` writer (``historical_store._raw_to_typed_fundamentals``).

    ``current_ratio`` (AssetsCurrent / LiabilitiesCurrent) is included here
    for completeness -- it is not one of HistoricalStore.get_fundamentals_asof's
    9 frozen output keys (that contract intentionally stays stable for its
    ML consumers), so it is surfaced only via the raw_json blob
    (HistoricalStore.get_fundamentals_raw), not a dedicated typed DB column.
    """
    _NAN = float("nan")
    out = {
        "pe_ratio": _NAN,
        "pb_ratio": _NAN,
        "roe": _NAN,
        "dividend_yield": _NAN,
        "market_cap": _NAN,
        "eps": _NAN,
        "operating_margin": _NAN,
        "grossMargins": _NAN,
        "debt_to_equity": _NAN,
        "current_ratio": _NAN,
    }

    us_gaap = facts.get("facts", {}).get("us-gaap", {})
    if not us_gaap:
        return out

    eps, _ = _first_ttm(facts, ("EarningsPerShareDiluted", "EarningsPerShareBasic"),
                        report_date, unit="USD/shares")
    net_income, _ = _first_ttm(facts, ("NetIncomeLoss",), report_date)
    op_income, op_sv = _first_ttm(facts, ("OperatingIncomeLoss",), report_date)
    # Filers switch revenue tags, leaving an old tag with a stale year, so take
    # the concept whose TTM ends with operating income's, not the first present.
    from data.fundamentals_crosscheck import REVENUE_CONCEPTS
    revenue = None
    for concept in REVENUE_CONCEPTS if op_sv is not None else ():
        value, sv = _first_ttm(facts, (concept,), report_date)
        if sv is not None and sv.period_end == op_sv.period_end:
            revenue = value
            break
    gross = None
    if revenue is not None:
        for concept in ("GrossProfit", "CostOfRevenue"):
            value, sv = _first_ttm(facts, (concept,), report_date)
            if sv is not None and sv.period_end == op_sv.period_end:
                gross = value if concept == "GrossProfit" else revenue - value
                break
    dividends, _ = _first_ttm(facts, ("PaymentsOfDividends", "PaymentsOfDividendsCommonStock"),
                              report_date)

    equity = extract_latest_instant(facts, "StockholdersEquity", report_date)
    # debt stays None (never fabricated to 0.0) when the LongTermDebt fact is
    # simply absent -- "fact missing" must stay distinguishable from
    # "verified zero debt" (CONSTRAINT #4). debt_to_equity below already
    # guards `debt is not None` before computing.
    debt = extract_latest_instant(facts, "LongTermDebt", report_date)

    current_assets = extract_latest_instant(facts, "AssetsCurrent", report_date)
    current_liabilities = extract_latest_instant(facts, "LiabilitiesCurrent", report_date)

    if eps is not None:
        out["eps"] = float(eps)
        if np.isfinite(price) and price > 0 and float(eps) > 0:
            out["pe_ratio"] = price / float(eps)

    if equity is not None and shares > 0:
        book_value = float(equity) / shares
        if book_value > 0 and np.isfinite(price) and price > 0:
            out["pb_ratio"] = price / book_value

    if net_income is not None and equity is not None and float(equity) > 0:
        out["roe"] = float(net_income) / float(equity)

    if np.isfinite(price) and price > 0 and shares > 0:
        out["market_cap"] = price * shares

    if dividends is not None and np.isfinite(out["market_cap"]) and out["market_cap"] > 0:
        # TTM dividends paid (aggregate dollars) / market cap == per-share
        # TTM dividend / price, as a FRACTION.
        out["dividend_yield"] = float(dividends) / out["market_cap"]

    if out["pb_ratio"] < MIN_PLAUSIBLE_PB:
        out["market_cap"] = out["pb_ratio"] = out["dividend_yield"] = _NAN
    if 0 < out["pe_ratio"] < MIN_PLAUSIBLE_PE:
        out["pe_ratio"] = _NAN

    if op_income is not None and revenue is not None and float(revenue) >= 1e-12:
        out["operating_margin"] = float(op_income) / float(revenue)
        if gross is not None:
            out["grossMargins"] = float(gross) / float(revenue)

    if debt is not None and equity is not None and float(equity) > 0:
        out["debt_to_equity"] = float(debt) / float(equity)

    if current_assets is not None and current_liabilities is not None and float(current_liabilities) > 0:
        out["current_ratio"] = float(current_assets) / float(current_liabilities)

    return out
