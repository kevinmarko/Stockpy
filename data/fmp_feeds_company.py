"""Per-symbol Financial Modeling Prep company feeds: analyst price-target
consensus + grade summary (``/price-target-consensus``, ``/grades-consensus``)
and the earnings calendar of historical actuals + future-dated scheduled
events (``/earnings``).

Boundary
--------
This module is **pure fetch + shape**, matching ``data/fmp_fundamentals.py``'s
template: it owns the mapping from FMP's raw JSON to the kwarg/row shapes the
two ``HistoricalStore`` writers expect, and nothing else.

* **No settings gate here.** ``settings.FMP_ANALYST_ENABLED`` /
  ``settings.FMP_EARNINGS_ENABLED`` are checked by
  ``pipeline/production_steps.py``'s ``_apply_fmp_analyst`` /
  ``_apply_fmp_earnings`` *before* either function below is ever called —
  by the time control reaches here, the gate is already known to be on.
* **No cadence logic here.** The 24h/12h refresh-hours cadence check against
  ``HistoricalStore.latest_analyst_as_of`` / ``latest_earnings_fetched_at``
  also lives in ``production_steps.py``; this module has no opinion on when
  it is called, only on what a single call returns.
* **No DataFrame write-back.** Mapping the returned values onto
  ``dashboard_df`` (upper-cased ``Symbol`` match) is
  ``production_steps.py``'s job, following the ``_apply_etf_transmission``
  idiom.

CONSTRAINT #6 — never raises. Every FMP call is wrapped; ``FMPUnavailable``
(and, defensively, any other exception a malformed payload could raise) is
caught and logged, and the function degrades to ``{}`` / ``[]`` for that leg.
A partial failure (one endpoint down, the other up) still returns whatever
was actually obtained rather than discarding it.

CONSTRAINT #4 — a missing/null numeric field is *never* coerced to ``0.0``.
``_safe_float`` returns ``None`` (not ``0.0``) for anything absent, non-finite,
or uncoercible; ``0.0`` is only ever returned when the vendor payload itself
said ``0``, which is a real, reportable value (e.g. a company that guided to
break-even EPS) and must not be confused with "not reported".

Analyst grade counts (``grades-consensus``) — verified live 2026-11-23
----------------------------------------------------------------------------
``fmp_client.grades_summary`` reads FMP ``/stable/grades-consensus``. This
module used to call ``/stable/grades-summary``, which does not exist (HTTP 404
for every symbol), so ``grade_score`` was NaN everywhere until 2026-11-23. A
live probe (``symbol=JPM``) returned one record with ``strongBuy``, ``buy``,
``hold``, ``sell``, ``strongSell`` (integers) and a ``consensus`` string,
which is the shape assumed here. ``grade_score`` is

    (strongBuy + buy - sell - strongSell) / total

where ``total = strongBuy + buy + hold + sell + strongSell``, and ``None``
(surfaces as NaN) when ``total <= 0`` or any of the five counts is missing or
non-numeric (a missing count is unknown, never 0),
so an unexpected payload still degrades to an honest NaN (CONSTRAINT #4).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from data import fmp_client
from data.fmp_client import FMPUnavailable
from data.fmp_recent_rows import newest_first
from numeric_utils import safe_float as _safe_float

logger = logging.getLogger(__name__)

# One /earnings download per (symbol, limit) per cycle (FMP PR 6). The news
# catalyst's network fallback (``run_pre_compute``) and the pipeline's earnings
# feed (``_apply_fmp_earnings``) both ask for a symbol with no stored rows in the
# same cycle, seconds apart; before this memo that was two identical downloads.
# 600 s is far longer than the gap between the two steps and far shorter than the
# 12 h refresh cadence, so the memo can never serve a payload the cadence gate
# would have refreshed. Successes only: a failed call is never memoised, so the
# next caller retries; an honest empty list is.
_EARNINGS_MEMO_SECONDS = 600.0
_EARNINGS_MEMO: Dict[Tuple[str, Optional[int]], Tuple[float, List[Any]]] = {}
_EARNINGS_MEMO_KEY_LOCKS: Dict[Tuple[str, Optional[int]], threading.Lock] = {}
_EARNINGS_MEMO_LOCK = threading.Lock()


def reset_earnings_fetch_memo() -> None:
    """Drop every memoised ``/earnings`` payload (tests; manual refresh)."""
    with _EARNINGS_MEMO_LOCK:
        _EARNINGS_MEMO.clear()
        _EARNINGS_MEMO_KEY_LOCKS.clear()


def earnings_fetch_limit() -> Optional[int]:
    """Rows to request per ``/earnings`` call: ``settings.FMP_EARNINGS_FETCH_LIMIT``
    (default 12 = the next two scheduled dates plus about ten reported quarters),
    or ``None`` (the old full-history call) when it is 0, unreadable or negative.
    """
    try:
        from settings import settings

        n = int(getattr(settings, "FMP_EARNINGS_FETCH_LIMIT", 12))
    except Exception:  # noqa: BLE001 - CONSTRAINT #6: fall back to the full call
        return None
    return n if n > 0 else None


def earnings_payload(symbol: str, *, limit: Optional[int] = None, job: Any = None) -> List[Any]:
    """The raw ``/earnings`` list for ``symbol``, memoised per cycle.

    Raises whatever ``fmp_client.earnings`` raises (``FMPUnavailable`` ...) and
    for a non-list answer returns it unmemoised; callers keep their own
    degrade-to-empty handling. Concurrent callers for one symbol wait on a
    per-key lock so a second thread reuses the first one's download. The list
    is shared with the memo: treat it as read-only.

    Order safety: with ``limit`` sent and a full page back, an ASCENDING
    payload would be the oldest rows (the "next date" would be missing), so it
    is refetched once without ``limit`` (logged; set
    ``FMP_EARNINGS_FETCH_LIMIT=0`` to stop sending it). Live probe 2026-12-01:
    newest first.
    """
    key = (str(symbol).strip().upper(), limit)
    with _EARNINGS_MEMO_LOCK:
        key_lock = _EARNINGS_MEMO_KEY_LOCKS.setdefault(key, threading.Lock())
    with key_lock:
        now = time.monotonic()
        hit = _EARNINGS_MEMO.get(key)
        if hit is not None:
            if now - hit[0] < _EARNINGS_MEMO_SECONDS:
                return hit[1]
            _EARNINGS_MEMO.pop(key, None)
        # ``job`` (an admitted fmp_usage.Job, the lab's L13 events fetch) is passed only when
        # given, so every other caller's call is unchanged.
        jk: Dict[str, Any] = {"job": job} if job is not None else {}
        payload = fmp_client.earnings(symbol, limit=limit, **jk)
        if (
            limit is not None
            and isinstance(payload, list)
            and len(payload) >= limit
            and newest_first(payload) is False
        ):
            logger.warning(
                "FMP earnings for %s: payload under limit=%d is oldest-first, so the newest "
                "rows are missing; refetching without limit. Set FMP_EARNINGS_FETCH_LIMIT=0.",
                symbol, limit,
            )
            payload = fmp_client.earnings(symbol, **jk)
        if isinstance(payload, list):
            _EARNINGS_MEMO[key] = (time.monotonic(), payload)
        return payload


def _first_record(payload: Any) -> Dict[str, Any]:
    """FMP's per-symbol single-record endpoints (price-target-consensus,
    grades-consensus) are documented as a JSON array with at most one element
    for a single-symbol query. A bare dict is also accepted defensively (a
    plan/version difference could serve one directly) — this is a shape
    tolerance, not a claim about which shape is primary."""
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                return item
        return {}
    if isinstance(payload, dict):
        return payload
    return {}


def _derive_grade_score(record: Dict[str, Any]) -> Optional[float]:
    """``(strongBuy + buy - sell - strongSell) / total`` from one
    grades-consensus record, where ``total`` is the sum of all five counts.

    All five counts (``strongBuy``, ``buy``, ``hold``, ``sell``,
    ``strongSell``) are required: the numerator uses four and the
    denominator all five, so a missing or non-numeric one is an unknown, not
    a zero. ``None`` when any is missing/non-numeric/non-finite, or when
    ``total <= 0`` (no coverage), rather than a fabricated 0.0/neutral score
    (CONSTRAINT #4; a ``{"hold": 5}`` payload used to score 0.0 --
    docs/known_issues/data_sweep_quotes_and_fmp_feeds_2026_11.md, P15a)."""
    counts = [_safe_float(record.get(k)) for k in _GRADE_COUNT_FIELDS]
    if any(v is None for v in counts):
        return None
    strong_buy, buy, _hold, sell, strong_sell = counts
    total = sum(counts)
    if total <= 0:
        return None
    return (strong_buy + buy - sell - strong_sell) / total


_GRADE_COUNT_FIELDS = ("strongBuy", "buy", "hold", "sell", "strongSell")
# FMP record key -> ``analyst_history`` column / ``upsert_analyst_snapshot`` kwarg.
_GRADE_COUNT_COLUMNS = {
    "strongBuy": "grade_strong_buy",
    "buy": "grade_buy",
    "hold": "grade_hold",
    "sell": "grade_sell",
    "strongSell": "grade_strong_sell",
}
_GRADE_CONSENSUS_MAX_LEN = 40


def _safe_count(raw: Any) -> Optional[int]:
    """A non-negative whole-number analyst count, else ``None`` (a missing or
    malformed count is unknown, never 0 -- CONSTRAINT #4)."""
    val = _safe_float(raw)
    if val is None or isinstance(raw, bool) or val < 0 or abs(val - round(val)) > 1e-9:
        return None
    return int(round(val))


def _grade_counts_and_label(record: Dict[str, Any]) -> Dict[str, Any]:
    """The five raw grade counts and FMP's ``consensus`` label from the SAME
    grades-consensus record ``grade_score`` is derived from. Each is ``None``
    when absent or malformed; the label is stripped and capped at 40 chars."""
    out: Dict[str, Any] = {
        col: _safe_count(record.get(key)) for key, col in _GRADE_COUNT_COLUMNS.items()
    }
    label = record.get("consensus")
    label_str = str(label).strip() if label is not None else ""
    out["grade_consensus"] = label_str[:_GRADE_CONSENSUS_MAX_LEN] or None
    return out


def fetch_analyst_snapshot(symbol: str) -> Dict[str, Any]:
    """Fetch price-target consensus + grade summary for one symbol, shaped
    for ``HistoricalStore.upsert_analyst_snapshot``'s kwargs.

    Two independent legs (``/price-target-consensus``, ``/grades-consensus``);
    a failure on one does not suppress the other — the caller gets back
    whatever was actually obtained. ``{}`` only when BOTH legs failed / had
    nothing to report (CONSTRAINT #6: never raises).

    Returns a dict with keys ``target_consensus``, ``target_median``,
    ``target_high``, ``target_low``, ``grade_score`` (each ``float`` or
    ``None`` — never a fabricated ``0.0``), the raw grade counts
    ``grade_strong_buy`` / ``grade_buy`` / ``grade_hold`` / ``grade_sell`` /
    ``grade_strong_sell`` (``int`` or ``None``) and ``grade_consensus`` (FMP's
    label, ``str`` or ``None``) taken from the same grades-consensus record --
    no extra request -- and ``source="fmp"``.
    """
    target_consensus: Optional[float] = None
    target_median: Optional[float] = None
    target_high: Optional[float] = None
    target_low: Optional[float] = None
    try:
        payload = fmp_client.price_target_consensus(symbol)
        record = _first_record(payload)
        target_consensus = _safe_float(record.get("targetConsensus"))
        target_median = _safe_float(record.get("targetMedian"))
        target_high = _safe_float(record.get("targetHigh"))
        target_low = _safe_float(record.get("targetLow"))
    except FMPUnavailable as exc:
        logger.info("FMP price-target-consensus unavailable for %s: %s", symbol, exc)
    except Exception as exc:  # pragma: no cover - defensive, malformed payload
        logger.warning("FMP price-target-consensus fetch failed for %s: %s", symbol, exc)

    grade_score: Optional[float] = None
    grade_extras: Dict[str, Any] = _grade_counts_and_label({})
    try:
        payload = fmp_client.grades_summary(symbol)
        record = _first_record(payload)
        grade_score = _derive_grade_score(record)
        grade_extras = _grade_counts_and_label(record)
    except FMPUnavailable as exc:
        logger.info("FMP grades-consensus unavailable for %s: %s", symbol, exc)
    except Exception as exc:  # pragma: no cover - defensive, malformed payload
        logger.warning("FMP grades-consensus fetch failed for %s: %s", symbol, exc)

    if (
        target_consensus is None
        and target_median is None
        and target_high is None
        and target_low is None
        and grade_score is None
        and all(v is None for v in grade_extras.values())
    ):
        return {}

    return {
        "target_consensus": target_consensus,
        "target_median": target_median,
        "target_high": target_high,
        "target_low": target_low,
        "grade_score": grade_score,
        **grade_extras,
        "source": "fmp",
    }


def fetch_earnings_rows(
    symbol: str, *, limit: Optional[int] = None, strict: bool = False, job: Any = None,
) -> Optional[List[Dict[str, Any]]]:
    """Fetch the earnings calendar for one symbol via ``fmp_client.earnings``,
    shaped as a list of dicts matching
    ``HistoricalStore.upsert_earnings_events``'s row schema — ``symbol``,
    ``event_date``, ``eps_actual``, ``eps_estimated``, ``revenue_actual``,
    ``revenue_estimated``, ``last_updated``, ``source="fmp"``.

    Rows are BOTH historical and future-dated; that is expected, not
    filtered here (the lookahead-safety rules — which rows may be read as a
    "trailing surprise" vs. a "next scheduled date" — are a *read-side*
    concern the ``HistoricalStore.get_earnings_events`` caller enforces via
    ``on_or_before``/``after``/``actuals_only``, not something this fetch
    function can or should decide).

    A row is left with ``eps_actual=None`` whenever FMP's own payload has a
    null/missing actual — NEVER coerced to ``0.0`` (CONSTRAINT #4): a null
    actual on a future-dated row is normal and expected (the quarter hasn't
    happened yet), not a data-quality problem.

    A row missing its ``date`` field is skipped (no anchor to key it on).
    ``[]`` on ANY failure, including a payload that isn't the expected list
    shape (CONSTRAINT #6: never raises).

    ``limit`` asks FMP for only that many rows (newest first); ``None`` is the
    full history, which the research scripts want and the pipeline does not
    (``earnings_fetch_limit()``). The download is memoised per symbol and limit
    for ``_EARNINGS_MEMO_SECONDS`` (see ``earnings_payload``).

    ``strict=True`` returns ``None`` instead of ``[]`` on a failure, so a
    caller can tell "the fetch failed" from "FMP lists no earnings" (an
    empty list from a successful call). The pipeline's earnings feed needs
    that: it records a "checked, none listed" sentinel for the second case
    only, never for a failed fetch (the paper path's earnings blackout reads
    that sentinel as "allowed"). Default ``False`` keeps every other caller's
    ``[]`` contract.

    ``job`` (an admitted ``data.fmp_usage.Job``) runs the request inside that
    bulk job; a refused job request is a failed fetch (``None`` when strict).
    """
    failed: Optional[List[Dict[str, Any]]] = None if strict else []
    try:
        payload = (earnings_payload(symbol, limit=limit, job=job) if job is not None
                   else earnings_payload(symbol, limit=limit))
    except FMPUnavailable as exc:
        logger.info("FMP earnings unavailable for %s: %s", symbol, exc)
        return failed
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("FMP earnings fetch failed for %s: %s", symbol, exc)
        return failed

    if not isinstance(payload, list):
        logger.warning(
            "FMP earnings for %s: unexpected payload type %s", symbol, type(payload).__name__,
        )
        return failed

    sym_upper = str(symbol).strip().upper()
    rows: List[Dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        event_date = item.get("date")
        if not event_date:
            continue
        last_updated = item.get("lastUpdated")
        rows.append(
            {
                "symbol": sym_upper,
                "event_date": str(event_date),
                "eps_actual": _safe_float(item.get("epsActual")),
                "eps_estimated": _safe_float(item.get("epsEstimated")),
                "revenue_actual": _safe_float(item.get("revenueActual")),
                "revenue_estimated": _safe_float(item.get("revenueEstimated")),
                "last_updated": str(last_updated) if last_updated else None,
                "source": "fmp",
            }
        )
    if payload and not rows:
        # FMP answered with items, but none was usable (not a dict, or no
        # ``date``): a schema change, not "no earnings listed". In strict
        # mode that is a failure, so the feed never records a "checked, none
        # listed" sentinel from a payload it could not read.
        logger.warning(
            "FMP earnings for %s: %d item(s) returned, none usable (no 'date' field?)",
            symbol, len(payload),
        )
        return failed
    return rows


def fetch_financial_scores(symbol: str) -> Dict[str, Any]:
    """Fetch Altman Z-Score and Piotroski F-Score for a symbol (``/financial-scores``).

    CONSTRAINT #4: Never coerces missing scores to 0.0 — returns None if missing.
    CONSTRAINT #6: Never raises.
    """
    try:
        payload = fmp_client.financial_scores(symbol)
        record = _first_record(payload)
        return {
            "altman_z_score": _safe_float(record.get("altmanZScore")),
            "piotroski_f_score": int(record["piotroskiScore"]) if record.get("piotroskiScore") is not None else None,
            "source": "fmp",
        }
    except FMPUnavailable as exc:
        logger.info("FMP financial-scores unavailable for %s: %s", symbol, exc)
    except Exception as exc:
        logger.warning("FMP financial-scores fetch failed for %s: %s", symbol, exc)
    return {"altman_z_score": None, "piotroski_f_score": None, "source": "fmp"}


def fetch_key_ratios_ttm(symbol: str) -> Dict[str, Any]:
    """Fetch key TTM financial ratios: Net Debt/EBITDA, FCF Yield, Debt-to-Equity (``/ratios-ttm``).

    CONSTRAINT #4: Missing fields return None.
    CONSTRAINT #6: Never raises.
    """
    try:
        payload = fmp_client.ratios_ttm(symbol)
        record = _first_record(payload)
        return {
            "net_debt_ebitda": _safe_float(record.get("netDebtToEBITDATTM")),
            "fcf_yield": _safe_float(record.get("freeCashFlowYieldTTM")),
            "debt_to_equity": _safe_float(record.get("debtEquityRatioTTM")),
            "pe_ratio": _safe_float(record.get("priceEarningsRatioTTM")),
            "source": "fmp",
        }
    except FMPUnavailable as exc:
        logger.info("FMP ratios-ttm unavailable for %s: %s", symbol, exc)
    except Exception as exc:
        logger.warning("FMP ratios-ttm fetch failed for %s: %s", symbol, exc)
    return {"net_debt_ebitda": None, "fcf_yield": None, "debt_to_equity": None, "pe_ratio": None, "source": "fmp"}


def fetch_stock_news(symbol: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Fetch real-time stock news headline snippets for a symbol (``/news/stock``).

    CONSTRAINT #6: Never raises.
    """
    try:
        payload = fmp_client.stock_news(symbol, limit=limit)
        if not isinstance(payload, list):
            return []
        items: List[Dict[str, Any]] = []
        for item in payload:
            if isinstance(item, dict):
                items.append({
                    "title": str(item.get("title", "")),
                    "url": str(item.get("url", "")),
                    "published_date": str(item.get("publishedDate", "")),
                    "site": str(item.get("site", "")),
                    "text": str(item.get("text", "")),
                })
        return items
    except FMPUnavailable as exc:
        logger.info("FMP stock news unavailable for %s: %s", symbol, exc)
    except Exception as exc:
        logger.warning("FMP stock news fetch failed for %s: %s", symbol, exc)
    return []

