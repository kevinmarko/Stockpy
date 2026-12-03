"""Live per-cycle SNEQR raw inputs (``accrual_ratio``, ``gross_profitability``).

``signals/sector_quality_rank.py`` (SNEQR) ranks tickers within their sector
on two raw inputs. Until 2026-11 they were computed only for the offline
Forecast Backfill (``ml/forecast_backfill.py``) and the validation harness, so
the live module was inert. This module computes them for the LIVE cycle
universe, behind ``settings.SNEQR_LIVE_QUALITY_FACTS_ENABLED`` (default
True since 2026-11-21), and is called once per cycle by
``processing_engine.ProcessingEngine.calculate_fundamental_metrics()``.

What it does
------------
* The math is ``data/sneqr_quality_facts.py::sneqr_quality_ratios_asof``, the
  single implementation the backfill and the validation harness also use.
* Point-in-time by the SEC ``filed`` date (not the period end): only XBRL
  points filed on or before the cycle's America/New_York session date are
  read, so a cached payload that already holds a later filing cannot leak it
  into an earlier as-of date.
* EDGAR ``companyfacts`` JSON is cached per ticker under
  ``settings.LOCAL_DATA_ROOT / "edgar_companyfacts_cache"``. Companyfacts only
  change when the company files, so an entry is kept until a NEWER FILING
  exists, not for a fixed time: each entry stores the newest 10-Q/10-K/8-K/...
  filing marker seen when it was fetched (``data/edgar_disk_cache.py``), and a
  cycle compares it with the current marker from the per-CIK ``submissions``
  index (a small file shared with the 8-K sentiment source, downloaded at most
  once a day per symbol, usually zero times). Unchanged marker: no companyfacts
  request. A newer one: re-fetch. A marker that cannot be read (SEC down): keep
  the entry. An entry stored with no marker: the old 24 h rule
  (:data:`CACHE_TTL_SECONDS`). Whatever the markers say, an entry older than
  :data:`CACHE_MAX_AGE_SECONDS` (30 days) is re-fetched. Only the us-gaap /
  ifrs-full tags the ratios read are kept (``SNEQR_CONCEPTS_BY_NAMESPACE``), so
  an entry is kilobytes, not the multi-megabyte payload. Writes are atomic (temp
  file + ``os.replace``). Keying by ticker (the entry stores its CIK) means a warm
  cache needs no CIK lookup either. ``data/sneqr_quality_facts.py::
  fetch_sneqr_quality_facts`` (validation harness, Forecast Backfill) reads the
  same entries through :func:`load_companyfacts`.
* Fetches go through ``data/edgar_fundamentals.py`` (``get_cik``,
  ``fetch_companyfacts``), i.e. the one shared EDGAR throttle, breaker and
  10 s request timeout. No second client.
* Facts older than :data:`LIVE_MAX_FACT_AGE_DAYS` (period end vs the cycle
  date) count as missing, so a company that stopped filing gets NaN, not
  stale ratios.
* Failure is per ticker and honest: a missing CIK, a failed fetch, a corrupt
  cache file or an exception in the math gives NaN for that ticker (logged),
  never a fabricated value (CONSTRAINT #4), and never stops the other tickers
  or the cycle (CONSTRAINT #6). A failed fetch is not cached, so the next
  cycle retries it.

The cache holds real SEC data that does not depend on the cycle's own
inputs, so it is written on a synthetic (MockDataEngine) cycle too -- the
"archives of real vendor data" category ``pipeline/synthetic_gate.py`` keeps.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Tuple

from data import edgar_disk_cache
from data.sneqr_quality_facts import SNEQR_CONCEPTS_BY_NAMESPACE, sneqr_quality_ratios_asof

logger = logging.getLogger(__name__)

#: How long an entry that has NO filing marker (the submissions check was
#: unavailable when it was written) is reused. Entries with a marker are kept
#: until a newer filing exists instead. A module constant, not a setting: no
#: other EDGAR cache in the repo exposes its TTL as a setting.
CACHE_TTL_SECONDS: float = 24 * 3600.0

#: Safety maximum age (30 days) of any entry, marker or not: a filing the
#: submissions index never showed us (it lists the ~1000 newest rows) or a
#: restatement filed on an old date cannot leave a payload in place forever.
CACHE_MAX_AGE_SECONDS: float = 30 * 24 * 3600.0

#: How long a negative entry (SEC answered HTTP 404: the company has no XBRL
#: companyfacts, e.g. a foreign filer or a trust) is honored before SEC is asked
#: again. Only a 404 is cached; a timeout, 5xx or open breaker is retried.
NOT_FOUND_TTL_SECONDS: float = 30 * 24 * 3600.0

#: Live-only staleness cap (days) on the SEC facts behind each ratio: an
#: ``Assets`` instant or twelve-month flow period that ended more than this
#: long before the cycle date counts as missing (NaN). ~18 months: a current
#: filer's cash-flow TTM is often its last 10-K, whose period can be ~15
#: months old just before the next 10-K is filed, so 548 days leaves a
#: quarter of slack; a company that stopped filing drops out instead of
#: being ranked on years-old numbers. The offline backfill and validation
#: harness keep no cap (they reconstruct history filing by filing).
LIVE_MAX_FACT_AGE_DAYS: int = 548

#: Bumped if the cache file layout or the kept tag set
#: (``SNEQR_CONCEPTS_BY_NAMESPACE``) changes; an entry with another version is
#: treated as a miss and re-fetched. 2 (2026-11-20): the ASC 606 revenue tag
#: was added, which version-1 trimmed payloads lack. 3 (2026-11-21):
#: ``ProfitLoss`` was added as the net-income fallback. 4 (2026-11-21): the
#: ``ifrs-full`` concepts are kept too, for IFRS filers. 5 (2026-12-01): the
#: entry stores the filing marker its refresh is keyed on.
CACHE_SCHEMA_VERSION = 5

ACCRUAL_RATIO_COL = "accrual_ratio"
GROSS_PROFITABILITY_COL = "gross_profitability"

# Monkeypatchable cache-directory override. ``None`` (the default) resolves
# from settings at call time; the root conftest.py points it at a per-test
# temp dir (``_isolate_sneqr_companyfacts_cache_in_tests``) so no test reads
# or writes the operator's real cache.
_cache_dir_override: Optional[Path] = None

_SAFE_NAME = re.compile(r"[^A-Z0-9._-]")


def _nan_pair() -> Dict[str, float]:
    return {ACCRUAL_RATIO_COL: float("nan"), GROSS_PROFITABILITY_COL: float("nan")}


def cache_dir() -> Path:
    """Directory holding one ``<TICKER>.json`` per cached ticker."""
    if _cache_dir_override is not None:
        return Path(_cache_dir_override)
    from settings import settings as _settings
    return Path(_settings.LOCAL_DATA_ROOT) / "edgar_companyfacts_cache"


NOT_FOUND_REASON = "unavailable: no XBRL companyfacts (404)"


def _cache_path(ticker: str) -> Path:
    return cache_dir() / f"{_SAFE_NAME.sub('_', ticker.upper())}.json"


def live_as_of_date(now_utc: Optional[datetime] = None) -> date:
    """The cycle's as-of date: today's America/New_York calendar date, the
    calendar SEC ``filed`` dates are stamped in."""
    from shared.market_hours import et_session_date
    return et_session_date(now_utc or datetime.now(timezone.utc))


def trim_companyfacts(facts: Mapping[str, Any]) -> Dict[str, Any]:
    """Keep only the concepts the SNEQR ratios read, per taxonomy (us-gaap
    and, for IFRS filers, ifrs-full: ``SNEQR_CONCEPTS_BY_NAMESPACE``)."""
    all_ns = facts.get("facts") or {}
    kept: Dict[str, Any] = {}
    for namespace, concepts in SNEQR_CONCEPTS_BY_NAMESPACE.items():
        ns = all_ns.get(namespace) or {}
        kept[namespace] = {c: ns[c] for c in concepts if c in ns}
    return {
        "cik": facts.get("cik"),
        "entityName": facts.get("entityName"),
        "facts": kept,
    }


def _read_cache(path: Path, now: float) -> Optional[Dict[str, Any]]:
    """The cached entry (``companyfacts``, ``fetched_at_epoch``, ``cik``,
    ``filing_marker``) when present, well-formed and no older than
    :data:`CACHE_MAX_AGE_SECONDS`; otherwise None (a miss). Whether a young
    entry is still current is :func:`_entry_is_current`'s call. Never raises."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001 -- corrupt/unreadable: re-fetch
        logger.warning("SNEQR companyfacts cache %s unreadable (%s); re-fetching.", path.name, exc)
        return None
    if isinstance(raw, dict) and raw.get("not_found") is True:
        # A negative entry (SEC answered 404): never facts. See _read_not_found.
        return None
    if isinstance(raw, dict) and isinstance(raw.get("schema"), int) \
            and raw.get("schema") != CACHE_SCHEMA_VERSION:
        # An entry from another release (the version is bumped whenever the
        # kept tag set changes): an expected one-time re-fetch, not damage.
        logger.info("SNEQR companyfacts cache %s is schema %s (current %s); re-fetching.",
                    path.name, raw.get("schema"), CACHE_SCHEMA_VERSION)
        return None
    try:
        if not isinstance(raw, dict) or raw.get("schema") != CACHE_SCHEMA_VERSION:
            raise ValueError("unexpected schema")
        fetched_at = float(raw["fetched_at_epoch"])
        payload = raw["companyfacts"]
        if not math.isfinite(fetched_at) or not isinstance(payload, dict) \
                or not isinstance(payload.get("facts"), dict):
            raise ValueError("malformed entry")
        marker = raw.get("filing_marker")
        if marker is not None and not isinstance(marker, str):
            raise ValueError("malformed filing marker")
        cik = raw.get("cik")
    except Exception as exc:  # noqa: BLE001 -- malformed: re-fetch
        logger.warning("SNEQR companyfacts cache %s malformed (%s); re-fetching.", path.name, exc)
        return None
    age = now - fetched_at
    # A negative age (clock moved back, or a file from the future) is not
    # trusted as fresh.
    if age < 0 or age > CACHE_MAX_AGE_SECONDS:
        return None
    return {"companyfacts": payload, "fetched_at_epoch": fetched_at,
            "filing_marker": marker, "cik": cik if isinstance(cik, str) and cik else None}


def _read_not_found(path: Path, now: float) -> bool:
    """True when ``path`` holds a negative entry (SEC answered HTTP 404 for the
    ticker's companyfacts) written no more than :data:`NOT_FOUND_TTL_SECONDS`
    ago. Anything else (no file, an ordinary entry, damage, a future-dated or
    expired entry) is False. Never raises."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("not_found") is not True:
            return False
        if raw.get("schema") != CACHE_SCHEMA_VERSION:
            return False
        age = now - float(raw["fetched_at_epoch"])
    except Exception:  # noqa: BLE001 -- any trouble: ask SEC again
        return False
    return math.isfinite(age) and 0 <= age <= NOT_FOUND_TTL_SECONDS


def _write_cache(path: Path, ticker: str, cik: str, payload: Mapping[str, Any], now: float,
                 filing_marker: Optional[str] = None, *, not_found: bool = False) -> None:
    """Atomic write (temp file in the same directory + ``os.replace``). A
    failure is logged and ignored: the value is still used this cycle."""
    tmp: Optional[Path] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        body = {
            "schema": CACHE_SCHEMA_VERSION,
            "ticker": ticker.upper(),
            "cik": cik,
            "fetched_at_epoch": now,
            "filing_marker": filing_marker,
            "companyfacts": payload,
        }
        if not_found:
            body["not_found"] = True
        tmp.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
        tmp = None
    except Exception as exc:  # noqa: BLE001 -- cache is an optimization only
        logger.warning("SNEQR companyfacts cache write failed for %s: %s", ticker, exc)
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass


def _entry_is_current(entry: Mapping[str, Any], now: float, allow_network: bool) -> bool:
    """Whether a cache entry younger than the safety maximum may still be used.

    With a stored filing marker it is current until the company files again
    (the marker comes from the shared submissions cache, usually with no
    request). No stored marker: the old 24 h rule. A marker that cannot be read
    now keeps the entry (the 30-day maximum bounds it). With the per-cycle
    network budget spent the entry is served unchecked."""
    stored = entry.get("filing_marker")
    if stored is None:
        return (now - float(entry["fetched_at_epoch"])) <= CACHE_TTL_SECONDS
    if not allow_network:
        return True
    cik = entry.get("cik")
    if not cik:
        return False
    from data import edgar_fundamentals as ef
    current = ef.current_filing_marker(cik, edgar_disk_cache.SUBMISSIONS_FILING_CHECK_TTL_SECONDS, now=now)
    if current is None:
        return True
    return current == stored


def load_companyfacts(
    ticker: str,
    *,
    allow_network: bool = True,
    now_fn: Callable[[], float] = time.time,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """``(trimmed companyfacts, source)`` for ``ticker``.

    ``source`` is ``"cache"``, ``"edgar"`` or ``"unavailable: <reason>"``
    (payload None). A current cache entry (no newer filing than the one it was
    fetched under, :func:`_entry_is_current`) is used without any companyfacts
    request; otherwise EDGAR is asked through ``data/edgar_fundamentals.py``
    (shared throttle and timeout) unless ``allow_network`` is False (the
    per-cycle time budget ran out). A failed fetch is not cached; if an older
    entry exists (real, only possibly behind) it is served instead of NaN.
    """
    from data import edgar_fundamentals as ef

    path = _cache_path(ticker)
    now = now_fn()
    entry = _read_cache(path, now)
    if entry is not None:
        if _entry_is_current(entry, now, allow_network):
            return entry["companyfacts"], "cache"
        if not allow_network:
            return entry["companyfacts"], "cache"
    if entry is None and _read_not_found(path, now):
        return None, NOT_FOUND_REASON
    if not allow_network:
        return None, "unavailable: cache miss after the per-cycle time budget"

    cik = (entry or {}).get("cik") or ef.get_cik(ticker)
    if not cik:
        return None, "unavailable: no SEC CIK"
    # Read the marker BEFORE the download: a filing that lands in between then
    # only costs one extra refresh at the next check, never a stale entry that
    # looks current.
    marker = ef.current_filing_marker(cik, edgar_disk_cache.SUBMISSIONS_FILING_CHECK_TTL_SECONDS, now=now)
    facts, not_found = ef.fetch_companyfacts_status(cik)
    if not isinstance(facts, dict) or not facts:
        if not_found and entry is None:
            # SEC answered 404: this company has no companyfacts. Remember it
            # (30 days) so the same dead CIK is not re-requested every cycle.
            # Values stay NaN, never a placeholder (CONSTRAINT #4).
            _write_cache(path, ticker, cik, {}, now_fn(), None, not_found=True)
            logger.info("SNEQR live inputs: %s (CIK %s) has no SEC companyfacts (404); "
                        "not asked again for %d days.", ticker, cik,
                        int(NOT_FOUND_TTL_SECONDS // 86400))
            return None, NOT_FOUND_REASON
        # Any other failure (timeout, 5xx, breaker open) returns {}; nothing is
        # cached so the next cycle retries.
        if entry is not None:
            return entry["companyfacts"], "cache: stale, refresh failed"
        return None, "unavailable: EDGAR companyfacts fetch failed"
    trimmed = trim_companyfacts(facts)
    # A real answer, even one with no SNEQR facts (a fund that files only
    # dei facts), is cached so it is not re-requested every cycle.
    _write_cache(path, ticker, cik, trimmed, now_fn(), marker)
    return trimmed, "edgar"


def live_sneqr_quality_inputs(
    tickers: Iterable[str],
    as_of: date,
    *,
    deadline: Optional[float] = None,
    now_fn: Callable[[], float] = time.time,
) -> Dict[str, Dict[str, float]]:
    """``{ticker: {"accrual_ratio": x, "gross_profitability": y}}`` as of
    ``as_of`` for every ticker (NaN where unavailable).

    ``deadline`` is a ``time.monotonic()`` instant after which cache misses
    are no longer fetched (cache hits are still served); those tickers stay
    NaN this cycle and are fetched on a later one.
    """
    out: Dict[str, Dict[str, float]] = {}
    sources: Dict[str, int] = {}
    budget_logged = False
    for ticker in tickers:
        try:
            allow_network = deadline is None or time.monotonic() < deadline
            if not allow_network and not budget_logged:
                logger.warning(
                    "SNEQR live inputs: per-cycle time budget spent at %s; remaining "
                    "cache misses stay NaN this cycle and are fetched next cycle.",
                    ticker,
                )
                budget_logged = True
            facts, source = load_companyfacts(ticker, allow_network=allow_network, now_fn=now_fn)
            key = source.split(":", 1)[0]
            sources[key] = sources.get(key, 0) + 1
            if facts is None:
                logger.info("SNEQR live inputs: %s -> NaN (%s).", ticker, source)
                out[ticker] = _nan_pair()
                continue
            ratios = sneqr_quality_ratios_asof(
                facts, as_of, max_period_age_days=LIVE_MAX_FACT_AGE_DAYS
            )
            out[ticker] = {
                ACCRUAL_RATIO_COL: float(ratios[ACCRUAL_RATIO_COL]),
                GROSS_PROFITABILITY_COL: float(ratios[GROSS_PROFITABILITY_COL]),
            }
        except Exception as exc:  # noqa: BLE001 -- per-ticker dead-letter (CONSTRAINT #6)
            logger.warning("SNEQR live inputs failed for %s: %s -- NaN this cycle.", ticker, exc)
            sources["error"] = sources.get("error", 0) + 1
            out[ticker] = _nan_pair()

    both = sum(
        1 for v in out.values()
        if math.isfinite(v[ACCRUAL_RATIO_COL]) and math.isfinite(v[GROSS_PROFITABILITY_COL])
    )
    either = sum(
        1 for v in out.values()
        if math.isfinite(v[ACCRUAL_RATIO_COL]) or math.isfinite(v[GROSS_PROFITABILITY_COL])
    )
    logger.info(
        "SNEQR live inputs as of %s: %d/%d tickers with both ratios, %d with at least "
        "one (sources: %s).",
        as_of.isoformat(), both, len(out), either, sources,
    )
    return out
