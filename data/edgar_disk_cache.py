"""On-disk state shared by every SEC EDGAR consumer, so unchanging data is downloaded once.

Before this module each consumer re-downloaded what had not changed: the SEC ticker->CIK map
(``company_tickers.json``, a multi-MB file) once per process by ``data/edgar_fundamentals.py::get_cik``
and again by ``data/sentiment_sources.py::EdgarSource``, and the per-company ``submissions`` JSON once
per symbol per cycle by ``EdgarSource`` alone. Four things live here, all under
``settings.LOCAL_DATA_ROOT / "edgar_cache"``:

* **CIK map** -- ``{TICKER: 10-digit CIK}``, refreshed at most every :data:`CIK_MAP_TTL_SECONDS`; one
  download serves ``get_cik`` and ``EdgarSource`` alike. A stale copy is still better than no map when
  SEC is unreachable, so a caller may ask for it (``allow_stale``).
* **Submissions** -- the per-CIK filing index, trimmed to the filing rows any consumer reads
  (:data:`FILING_FORMS`) and cached per CIK. Each caller names the age it tolerates: the 8-K sentiment
  source :data:`SUBMISSIONS_SENTIMENT_TTL_SECONDS`, the "has this company filed anything new" check
  behind the companyfacts caches :data:`SUBMISSIONS_FILING_CHECK_TTL_SECONDS`. Whoever fetches first
  fills the file for the other, so a symbol costs one submissions download per interval, not two.
* **Filing marker** -- the newest relevant filing's ``filingDate|acceptanceDateTime``. Companyfacts only
  change when a company files, so a cached companyfacts payload is reused until the marker moves.
* **Backfill state** -- per ticker, the ``since`` and marker the weekly EDGAR backfill last processed,
  so it can skip the (50-150 MB) companyfacts download when nothing new was filed.

No HTTP lives here: callers pass their own downloader, so the one SEC throttle, circuit breaker and
timeout in ``data/edgar_fundamentals.py::_http_get`` (and ``EdgarSource``'s throttled ``requests``
call) stay the only ways out. This module is a leaf (stdlib only, ``settings`` imported lazily) so
``edgar_fundamentals``, ``sentiment_sources`` and ``sneqr_live_quality_facts`` can all import it.
Every read degrades to a miss and every write failure is logged and ignored: it is an optimisation,
never a source of truth (CONSTRAINT #6).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

logger = logging.getLogger(__name__)

#: ``company_tickers.json`` changes when companies list or delist; a day-old map is current enough.
CIK_MAP_TTL_SECONDS: float = 24 * 3600.0

#: Max age of the submissions file the 8-K sentiment source reads. 8-K text is the only thing it uses
#: and a filing's sentiment decays over a session, so a new 8-K being up to 4 h late is harmless while
#: the hourly cycles drop from one submissions download per symbol each to one per 4 h.
SUBMISSIONS_SENTIMENT_TTL_SECONDS: float = 4 * 3600.0

#: Max age of the submissions file the "did the company file something new" check reads. A companyfacts
#: payload only changes on a filing and was refreshed daily before, so a day is no slower than before.
SUBMISSIONS_FILING_CHECK_TTL_SECONDS: float = 24 * 3600.0

#: The forms any consumer reads. ``EdgarSource`` keeps only ``8-K`` rows; the filing marker looks at
#: every one of them (periodic reports, their amendments, foreign-issuer reports and 8-K).
FILING_FORMS = frozenset({"8-K", "10-Q", "10-K", "10-Q/A", "10-K/A", "20-F", "40-F", "6-K"})

_SUBMISSION_COLUMNS = ("form", "filingDate", "acceptanceDateTime", "primaryDocDescription",
                       "accessionNumber")

_CIK_MAP_SCHEMA = 1
_SUBMISSIONS_SCHEMA = 1
_BACKFILL_STATE_SCHEMA = 1

# Monkeypatchable cache-root override (the root conftest.py points it at a per-test temp dir).
_cache_root_override: Optional[Path] = None

_SAFE_NAME = re.compile(r"[^A-Z0-9._-]")


def cache_root() -> Path:
    if _cache_root_override is not None:
        return Path(_cache_root_override)
    from settings import settings as _settings
    return Path(_settings.LOCAL_DATA_ROOT) / "edgar_cache"


def normalize_cik(cik: Any) -> str:
    """10-digit zero-padded CIK string (``"320193"`` -> ``"0000320193"``)."""
    digits = re.sub(r"\D", "", str(cik))
    return digits.zfill(10)


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001 -- corrupt/unreadable: treated as a miss
        logger.warning("EDGAR cache file %s unreadable (%s); ignoring it.", path.name, exc)
        return None
    return raw if isinstance(raw, dict) else None


def _atomic_write_json(path: Path, body: Mapping[str, Any]) -> None:
    """Temp file in the same directory + ``os.replace``. A failure is logged and ignored."""
    tmp: Optional[Path] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
        tmp = None
    except Exception as exc:  # noqa: BLE001 -- cache is an optimization only
        logger.warning("EDGAR cache write failed for %s: %s", path.name, exc)
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass


def _fresh(fetched_at: Any, now: float, max_age_seconds: float) -> bool:
    """True when ``fetched_at`` is a finite epoch no newer than ``now`` and at most
    ``max_age_seconds`` old. A future stamp (clock moved back) is never trusted."""
    try:
        t = float(fetched_at)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(t):
        return False
    age = now - t
    return 0 <= age <= max_age_seconds


# ── CIK map ─────────────────────────────────────────────────────────────────

def cik_map_from_payload(payload: Mapping[str, Any]) -> Dict[str, str]:
    """``{TICKER: 10-digit CIK}`` from SEC's ``company_tickers.json``. A ticker listed twice keeps the
    last entry, the long-standing behaviour of both callers."""
    out: Dict[str, str] = {}
    for entry in payload.values():
        out[str(entry["ticker"]).upper()] = str(entry["cik_str"]).zfill(10)
    return out


def _cik_map_path() -> Path:
    return cache_root() / "company_tickers.json"


def read_cik_map(*, now: Optional[float] = None, allow_stale: bool = False) -> Optional[Dict[str, str]]:
    """The cached CIK map, or None when absent/corrupt or (unless ``allow_stale``) older than
    :data:`CIK_MAP_TTL_SECONDS`. Never raises."""
    raw = _read_json(_cik_map_path())
    if raw is None or raw.get("schema") != _CIK_MAP_SCHEMA:
        return None
    mapping = raw.get("map")
    if not isinstance(mapping, dict) or not mapping:
        return None
    if not allow_stale and not _fresh(raw.get("fetched_at_epoch"), time.time() if now is None else now,
                                      CIK_MAP_TTL_SECONDS):
        return None
    return {str(k): str(v) for k, v in mapping.items()}


def write_cik_map(mapping: Mapping[str, str], *, now: Optional[float] = None) -> None:
    if not mapping:
        return
    _atomic_write_json(_cik_map_path(), {
        "schema": _CIK_MAP_SCHEMA,
        "fetched_at_epoch": time.time() if now is None else now,
        "map": dict(mapping),
    })


# ── Submissions + filing marker ─────────────────────────────────────────────

def trim_submissions(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """The recent-filings table keeping only :data:`FILING_FORMS` rows and the columns consumers read,
    in the original column-array shape (``filings.recent.<column>[i]``) so parsing code is unchanged.
    A column the payload lacks is padded with None, which every consumer already treats as missing."""
    recent = ((payload.get("filings") or {}).get("recent") or {}) if isinstance(payload, Mapping) else {}
    forms = recent.get("form") or []
    keep = [i for i, form in enumerate(forms) if form in FILING_FORMS]
    out: Dict[str, list] = {}
    for col in _SUBMISSION_COLUMNS:
        values = recent.get(col) or []
        out[col] = [values[i] if i < len(values) else None for i in keep]
    return {"filings": {"recent": out}}


def _submissions_path(cik10: str) -> Path:
    return cache_root() / "submissions" / f"CIK{_SAFE_NAME.sub('_', cik10)}.json"


def get_submissions(
    cik: Any,
    fetch: Callable[[str], Any],
    max_age_seconds: float,
    *,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """The trimmed submissions payload for ``cik``, from disk when it is younger than
    ``max_age_seconds``, otherwise from ``fetch(cik10)`` (and then written to disk).

    ``fetch`` is the caller's own throttled downloader returning the parsed SEC JSON; it may raise (the
    exception propagates so the caller keeps its own error handling) or return an empty value, which
    returns None here and is not cached, so the next call retries. Never raises on a corrupt cache
    file; that is a miss.
    """
    cik10 = normalize_cik(cik)
    path = _submissions_path(cik10)
    t = time.time() if now is None else now
    raw = _read_json(path)
    if (raw is not None and raw.get("schema") == _SUBMISSIONS_SCHEMA
            and isinstance(raw.get("payload"), dict)
            and _fresh(raw.get("fetched_at_epoch"), t, max_age_seconds)):
        return raw["payload"]
    fetched = fetch(cik10)
    if not isinstance(fetched, dict) or not fetched:
        return None
    trimmed = trim_submissions(fetched)
    _atomic_write_json(path, {
        "schema": _SUBMISSIONS_SCHEMA,
        "cik": cik10,
        "fetched_at_epoch": t,
        "payload": trimmed,
    })
    return trimmed


def latest_filing_marker(submissions: Mapping[str, Any]) -> str:
    """``"filingDate|acceptanceDateTime"`` of the newest row of :data:`FILING_FORMS`, or ``""`` when
    the company has filed none of them. Strings compare chronologically (ISO dates)."""
    recent = ((submissions.get("filings") or {}).get("recent") or {}) if isinstance(submissions, Mapping) else {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    accepted = recent.get("acceptanceDateTime") or []
    best = ""
    for i, form in enumerate(forms):
        if form not in FILING_FORMS or i >= len(dates) or not dates[i]:
            continue
        acc = accepted[i] if i < len(accepted) and accepted[i] else ""
        key = f"{dates[i]}|{acc}"
        if key > best:
            best = key
    return best


# ── Backfill state ──────────────────────────────────────────────────────────

def _backfill_state_path(ticker: str) -> Path:
    return cache_root() / "backfill_state" / f"{_SAFE_NAME.sub('_', ticker.upper())}.json"


def read_backfill_state(ticker: str) -> Optional[Dict[str, Any]]:
    """``{"since": "YYYY-MM-DD", "filing_marker": str}`` the backfill last processed, or None."""
    raw = _read_json(_backfill_state_path(ticker))
    if raw is None or raw.get("schema") != _BACKFILL_STATE_SCHEMA:
        return None
    since, marker = raw.get("since"), raw.get("filing_marker")
    if not isinstance(since, str) or not isinstance(marker, str):
        return None
    return {"since": since, "filing_marker": marker}


def write_backfill_state(ticker: str, since: str, filing_marker: str) -> None:
    _atomic_write_json(_backfill_state_path(ticker), {
        "schema": _BACKFILL_STATE_SCHEMA,
        "ticker": ticker.upper(),
        "since": since,
        "filing_marker": filing_marker,
    })
