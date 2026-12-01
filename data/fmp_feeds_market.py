"""data/fmp_feeds_market.py
=============================
Market-wide (not per-symbol-scoring) Financial Modeling Prep diagnostic
feeds: quarterly insider-trading statistics and dated sector PE /
performance snapshots.

Companion to ``data/fmp_feeds_company.py`` (per-symbol analyst + earnings
feeds, owned by a different wave-1 agent). The split follows a real cohesion
boundary, not an arbitrary file cut: insider stats are one FMP request PER
SYMBOL, while sector snapshots are exactly TWO requests per CYCLE for the
whole universe — very different rate-limit shapes that deserve independent
cadence gates (``settings.FMP_INSIDER_ENABLED`` / ``FMP_INSIDER_REFRESH_DAYS``
vs. ``settings.FMP_SECTOR_SNAPSHOT_ENABLED``, both consulted by the callers
in ``pipeline/production_steps.py``, not here).

This module is deliberately I/O-thin and does no persistence itself — it
only fetches from ``data/fmp_client.py`` and reshapes the vendor's raw JSON
into the row schema ``data/historical_store.py``'s ``upsert_insider_stats`` /
``upsert_sector_snapshots`` expect. Cadence gating, archival, the
minimum-lag filter, and the dashboard write-back all live in
``pipeline/production_steps.py::_apply_fmp_insider`` /
``_apply_fmp_sector`` — this module never reads ``HistoricalStore`` and
never reads ``dashboard_df``.

CONSTRAINT #6, everywhere in this module: every public function returns
``[]`` on ANY failure — a rejected key, an out-of-plan endpoint, an open
breaker cooldown, a malformed vendor row, an unexpected exception — and
never raises into the pipeline. CONSTRAINT #4, everywhere: a field the
vendor did not report is omitted/NaN, never a fabricated 0.0 or a guessed
ratio.

Field-name and unit note on the sector-performance-snapshot's change figure
(live-verified 2026-07-31 via a real Starter-plan response, superseding the
original "could not be verified in this sandbox" caveat): the field is
``averageChange`` (the first, and correct, entry in ``_CHANGE_PCT_KEYS``
below — the other three remain as defensive fallbacks only), and the vendor
returns a PERCENT NUMBER (e.g. ``-2.79`` for a sector averaging a -2.79%
daily move), NOT a fraction. This module converts it to a fraction
(``-0.0279``) via ``_pct_to_fraction`` before returning, to match this
codebase's universal "percent"-format convention: every other percent
column (e.g. ``processing_engine.py``'s ``ROC_12M = Close/Close.shift(253)
- 1.0``) stores a fraction and is multiplied by 100 only at DISPLAY time
(see ``signals/timeseries_momentum.py``). Storing the raw vendor percent
number unconverted, as an earlier version of this module did, would have
been a 100x unit error the moment ``FMP_SECTOR_SNAPSHOT_ENABLED`` was ever
flipped on — dormant today only because that flag defaults ``False``.
``_pct_to_fraction`` is still sanity-guarded (the ``dividendYield``
unit-guard precedent in ``data/fmp_fundamentals.py``): an average SECTOR
daily move beyond ±50% in magnitude would mean the vendor's response shape
changed underneath this code, not that the sector genuinely moved that
much, so it refuses to convert and emits NaN rather than storing a
plausible-looking but wrong number.

``_safe_float`` migration note (F2, ``docs/module_efficiency_redundancy_audit.md``):
this module's numeric coercion now delegates to ``numeric_utils.safe_float``,
which returns ``None`` (never ``float('nan')``) for a missing/unparseable
value. This module was the one deferred copy of the F2 dedup — see
``numeric_utils.py``'s own docstring for the full investigation writeup —
because it surfaced two real, disclosed risks that had to be fixed in the
SAME commit as the migration, not after: (1) ``fetch_realized_volatility``'s
(deleted 2026-12-01 with ``fmp_client.standard_deviation``: no production
caller, and ``/standard-deviation`` was a wrong path)
exception-path fallback already returned ``None`` for ``hv_10``/``hv_30``/
``hv_90``, while its happy path (via the old NaN-returning ``_safe_float``)
returned ``float('nan')`` for the same "not reported" fact — an internal
inconsistency that let a bad/missing historical-vol reading silently pass
downstream consumers' ``hv_30 is not None`` gate (``pilots/unusual_options_flow.py``,
``pilots/options_alerts.py``) as if it were a genuine measurement. Migrating
``_safe_float`` closes that gap: both paths now agree on ``None``. (2)
``fetch_insider_stats``'s ratio-derivation idiom used to depend on the old
NaN-not-None contract (``total_disposed == total_disposed`` as a "not NaN"
check) — fixed to an explicit ``is not None`` check in the same commit, for
BOTH operands of the division (``total_acquired`` can independently be
``None`` too), so neither operand can crash the division with a
``TypeError`` now that both may legitimately be ``None``.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any, Dict, List, Optional

from numeric_utils import safe_float as _safe_float

logger = logging.getLogger(__name__)


def _warn_feed_failure(fmt: str, *args: Any, exc: BaseException) -> None:
    """Log a feed failure at WARNING, except a REPEATED 404 on an endpoint
    (``FMPNotFound.repeat``), which drops to DEBUG: the first one already told
    the operator, and re-warning every cycle only buries real problems."""
    level = logging.DEBUG if getattr(exc, "repeat", False) else logging.WARNING
    logger.log(level, fmt, *args, exc)

# Preference-ordered candidate keys for the sector-performance-snapshot's
# change figure. `averageChange` is FMP's documented stable-API field name
# for this endpoint; the rest are defensive fallbacks in case the live shape
# differs from what could be probed. First non-null match wins.
_CHANGE_PCT_KEYS: tuple = (
    "averageChange",
    "changesPercentage",
    "changePercentage",
    "percentChange",
)


def _safe_int(value: Any) -> Optional[int]:
    """``int(value)``, or ``None`` for ``None``/unparseable. ``None`` (not a
    fabricated 0) is what ``HistoricalStore.upsert_insider_stats`` expects
    for an unreported integer field."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _as_row_list(raw: Any) -> List[Dict[str, Any]]:
    """Normalize a vendor payload to a list of dict rows.

    FMP's documented shape for both endpoints in this module is a bare JSON
    list; a single dict is tolerated (wrapped as a one-row list) in case a
    single-sector/single-quarter response is ever serialized unwrapped. Any
    other shape (``None``, an empty ``{}``/``[]``, a string, ...) degrades to
    ``[]`` rather than raising.
    """
    if isinstance(raw, list):
        return [row for row in raw if isinstance(row, dict)]
    if isinstance(raw, dict):
        return [raw]
    return []


def _first_present(row: Dict[str, Any], keys: tuple) -> Any:
    """First key in *keys* whose value in *row* is not ``None``."""
    for key in keys:
        value = row.get(key)
        if value is not None:
            return value
    return None


# An average SECTOR daily move beyond this magnitude (as a percent number,
# pre-conversion) almost certainly means the vendor's response shape
# changed, not that the sector genuinely moved that much in one day.
_MAX_PLAUSIBLE_SECTOR_CHANGE_PCT = 50.0


def _pct_to_fraction(value: Any) -> float:
    """Convert a vendor PERCENT NUMBER (e.g. ``-2.79``) to the FRACTION
    (``-0.0279``) this codebase's "percent"-format columns store — see the
    module docstring for the live verification and the codebase-wide
    convention this matches.

    Sanity-guarded rather than a blind ``/100``: refuses (logs ``ERROR``,
    returns NaN) when the magnitude exceeds
    ``_MAX_PLAUSIBLE_SECTOR_CHANGE_PCT`` — the same "refuse rather than
    silently store a wrong number" precedent as ``dividendYield``'s
    unit-guard in ``data/fmp_fundamentals.py``. Never raises (CONSTRAINT #6);
    ``None``/unparseable/NaN input passes through as NaN (CONSTRAINT #4).
    """
    if value is None:
        return float("nan")
    try:
        raw = float(value)
    except (TypeError, ValueError):
        return float("nan")
    if raw != raw:  # NaN in, NaN out
        return raw
    if abs(raw) > _MAX_PLAUSIBLE_SECTOR_CHANGE_PCT:
        logger.error(
            "fetch_sector_snapshot: implausible sector change value %r "
            "(>%.0f%% in magnitude) -- refusing to convert to a fraction, "
            "storing NaN. The vendor's response shape may have changed.",
            raw, _MAX_PLAUSIBLE_SECTOR_CHANGE_PCT,
        )
        return float("nan")
    return raw / 100.0


def _insider_ratio(
    vendor_ratio: Any, acquired_tx: Optional[int], disposed_tx: Optional[int],
) -> float:
    """``acquired_transactions / disposed_transactions``, NaN when undefined.

    FMP's ``acquiredDisposedRatio`` is a TRANSACTION-count ratio (it equals
    ``acquiredTransactions / disposedTransactions`` on every stored row where
    both are defined) and the vendor writes ``0.0`` when there are no
    dispositions. That 0.0 means "undefined", not "no buying": the most
    bullish quarter would read as the most bearish. So the vendor figure is
    only believed when ``disposed_transactions > 0``. When the vendor figure
    is absent the ratio is recomputed from the transaction counts (the same
    unit), never from share totals (a different unit). Every other case is
    NaN (CONSTRAINT #4).
    """
    if disposed_tx is not None and disposed_tx > 0:
        if vendor_ratio is not None:
            parsed = _safe_float(vendor_ratio)
            if parsed is not None and math.isfinite(parsed):
                return parsed
        if acquired_tx is not None:
            return acquired_tx / disposed_tx
        return float("nan")
    if disposed_tx is None and vendor_ratio is not None:
        # Disposed count unreadable: a non-zero vendor ratio cannot be the
        # undefined-ratio 0.0, so it is the only case that can be believed.
        parsed = _safe_float(vendor_ratio)
        if parsed is not None and math.isfinite(parsed) and parsed != 0.0:
            return parsed
    return float("nan")


def fetch_insider_stats(
    symbol: str, *, strict: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    """Fetch FMP's quarterly insider-transaction aggregates for one symbol.

    Source: ``fmp_client.insider_trade_statistics(symbol)``
    (``/insider-trading/statistics``), shaped for
    ``HistoricalStore.upsert_insider_stats``'s row schema: ``symbol``,
    ``year``, ``quarter``, ``acquired_transactions``, ``disposed_transactions``,
    ``acquired_disposed_ratio``, ``total_acquired``, ``total_disposed``,
    ``total_purchases``, ``total_sales``, ``cik``, ``source``.

    Includes EVERY quarter the vendor returns — deliberately does NOT apply
    the minimum-lag filter here. That belongs downstream, in
    ``pipeline/production_steps.py::_apply_fmp_insider``, so the archive
    itself stays a complete, auditable record of what was actually fetched
    (mirroring ``HistoricalStore.get_insider_stats``'s own docstring
    rationale for not filtering in storage either). Filtering at the fetch
    layer would make it impossible to later widen
    ``FMP_INSIDER_MIN_LAG_DAYS`` and recover the now-qualifying quarters
    without re-fetching from the vendor.

    ``acquired_disposed_ratio`` is a TRANSACTION-count ratio, NaN whenever
    ``disposed_transactions`` is not > 0 (FMP writes ``0.0`` there for
    "undefined"; see ``_insider_ratio``). A row missing ``year``/``quarter``
    (the primary-key fields) is dropped -- it cannot be stored or lag-filtered
    without them. ``cik`` (the SEC issuer id, a string) is kept so a reused
    ticker's history can be told apart.

    ``[]`` on ANY failure — a rejected key, a malformed response, a symbol
    with zero rows, or an unexpected exception. Never raises (CONSTRAINT #6).

    ``strict=True`` returns ``None`` instead of ``[]`` on a failure, so a
    caller can tell "the fetch failed" from "FMP lists no insider quarters"
    (an empty ``[]``/``{}`` from a successful call). The pipeline's insider
    feed needs that: it stamps a "checked" sentinel for the second case only,
    never for a failed fetch, so an outage does not suppress retries for
    ``FMP_INSIDER_REFRESH_DAYS``. Same contract as
    ``data/fmp_feeds_company.py::fetch_earnings_rows``. In strict mode a
    payload of the wrong shape, or one whose items are all unusable (no
    ``year``/``quarter``), is a failure too. Default ``False`` keeps the
    ``[]`` contract.
    """
    failed: Optional[List[Dict[str, Any]]] = None if strict else []
    sym = (symbol or "").strip().upper()
    if not sym:
        return failed
    try:
        from data.fmp_client import FMPUnavailable, insider_trade_statistics

        try:
            raw = insider_trade_statistics(sym)
        except FMPUnavailable as exc:
            _warn_feed_failure("FMP insider stats unavailable for %s: %s", sym, exc=exc)
            return failed

        if not isinstance(raw, (list, dict)):
            logger.warning(
                "FMP insider stats for %s: unexpected payload type %s",
                sym, type(raw).__name__,
            )
            return failed

        rows_in = _as_row_list(raw)
        rows_out: List[Dict[str, Any]] = []
        for row in rows_in:
            year = _safe_int(row.get("year"))
            quarter = _safe_int(row.get("quarter"))
            if year is None or quarter is None:
                continue

            total_acquired = _safe_float(row.get("totalAcquired"))
            total_disposed = _safe_float(row.get("totalDisposed"))
            acquired_tx = _safe_int(row.get("acquiredTransactions"))
            disposed_tx = _safe_int(row.get("disposedTransactions"))

            ratio = _insider_ratio(
                row.get("acquiredDisposedRatio"), acquired_tx, disposed_tx,
            )
            cik = str(row.get("cik") or "").strip() or None

            rows_out.append({
                "symbol": (str(row.get("symbol") or "").strip().upper() or sym),
                "year": year,
                "quarter": quarter,
                "cik": cik,
                "acquired_transactions": acquired_tx,
                "disposed_transactions": disposed_tx,
                "acquired_disposed_ratio": ratio,
                "total_acquired": total_acquired,
                "total_disposed": total_disposed,
                "total_purchases": _safe_int(row.get("totalPurchases")),
                "total_sales": _safe_int(row.get("totalSales")),
                "source": "fmp",
            })
        if raw and not rows_out:
            # FMP answered with items, but none was usable: a schema change,
            # not "no insider quarters". In strict mode that is a failure, so
            # the feed never stamps "checked" from a payload it could not read.
            logger.warning(
                "FMP insider stats for %s: payload returned, no usable row "
                "(no year/quarter?)", sym,
            )
            return failed
        return rows_out
    except Exception as exc:
        logger.warning("fetch_insider_stats(%s) failed: %s", sym, exc)
        return failed


def fetch_sector_snapshot(
    as_of_date: str, *, exchange: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch ONE cycle's dated sector-PE + sector-performance snapshot.

    Exactly 2 requests total, for the WHOLE universe — never per symbol.
    Sources: ``fmp_client.sector_pe_snapshot(as_of_date, exchange)`` and
    ``fmp_client.sector_performance_snapshot(as_of_date, exchange)``, merged
    by sector name into rows shaped for
    ``HistoricalStore.upsert_sector_snapshots``: ``sector``, ``date``,
    ``pe``, ``change_pct``, ``source``.

    ALWAYS calls the dated endpoint form — ``as_of_date`` is the SOURCE's own
    snapshot date and is stamped into every row's ``date`` field verbatim,
    never replaced with today's fetch timestamp. This is the one FMP feed in
    the whole series with a genuine point-in-time story, and an undated call
    would throw that away.

    The two vendor calls are independently try/excepted so that ONE
    endpoint being unavailable (a plan-entitlement 403, a transient outage)
    does not blank the other's real data — a sector present in only one of
    the two responses still gets a row, with the missing metric left as NaN
    rather than the whole cycle degrading to nothing (CONSTRAINT #4: a
    partial vendor response is still real data for the fields it did
    report). Only when BOTH calls fail, or the merged result has no sectors
    at all, does this return ``[]``. Never raises (CONSTRAINT #6).
    """
    date_str = (as_of_date or "").strip()
    if not date_str:
        return []
    try:
        from data.fmp_client import (
            FMPUnavailable,
            sector_pe_snapshot,
            sector_performance_snapshot,
        )

        # pe_map is now Optional[float]: a sector present in the response but
        # with a missing/unparseable "pe" figure maps to None (via the
        # migrated _safe_float), not NaN -- see the module docstring.
        # change_map stays plain float: it is populated via _pct_to_fraction
        # (a separate function, NOT migrated by the _safe_float dedup), which
        # still returns a NaN float, never None, on a bad/missing value.
        pe_map: Dict[str, Optional[float]] = {}
        change_map: Dict[str, float] = {}

        try:
            pe_raw = sector_pe_snapshot(date_str, exchange=exchange)
        except FMPUnavailable as exc:
            logger.warning(
                "FMP sector PE snapshot unavailable for %s: %s", date_str, exc,
            )
            pe_raw = None
        for row in _as_row_list(pe_raw):
            sector = str(row.get("sector") or "").strip()
            if not sector:
                continue
            pe_map[sector] = _safe_float(row.get("pe"))

        try:
            perf_raw = sector_performance_snapshot(date_str, exchange=exchange)
        except FMPUnavailable as exc:
            logger.warning(
                "FMP sector performance snapshot unavailable for %s: %s",
                date_str, exc,
            )
            perf_raw = None
        for row in _as_row_list(perf_raw):
            sector = str(row.get("sector") or "").strip()
            if not sector:
                continue
            change_map[sector] = _pct_to_fraction(_first_present(row, _CHANGE_PCT_KEYS))

        sectors = sorted(set(pe_map) | set(change_map))
        if not sectors:
            return []

        # NOTE: the `float("nan")` default below (a sector present in only
        # ONE of the two vendor responses) is deliberately left as a NaN
        # literal rather than `None`, even though `pe_map`'s own values are
        # now `Optional[float]` (see above) -- a sector present in `pe_map`
        # with a genuinely bad "pe" value maps to `None`, while a sector
        # entirely absent from `pe_map` maps to this NaN default; the two
        # "missing" representations are not unified. This is a real,
        # disclosed, narrow inconsistency, not an oversight: both are
        # normalized identically by `HistoricalStore._nan_to_null` at the one
        # and only place that consumes this return value
        # (`pipeline/production_steps.py::_apply_fmp_sector`), and unifying
        # them would additionally require changing
        # `test_partial_failure_one_endpoint_down_still_returns_the_other`'s
        # pinned NaN assertion for a case unrelated to this fix's scope.
        return [
            {
                "sector": sector,
                "date": date_str,
                "pe": pe_map.get(sector, float("nan")),
                "change_pct": change_map.get(sector, float("nan")),
                "source": "fmp",
            }
            for sector in sectors
        ]
    except Exception as exc:
        _warn_feed_failure("fetch_sector_snapshot(%s) failed: %s", date_str, exc=exc)
        return []


# NOTE: Intentionally unwired from production pipeline cycles (available for
# on-demand / API lookup only). Wiring this into the automated cycle would
# introduce a second, unreconciled VIX source against the macro kill switch's
# authoritative FRED VIXCLS feed.
def fetch_volatility_benchmarks() -> Dict[str, Optional[float]]:
    """Fetch quotes for major volatility benchmarks: ^VIX, ^VVIX, ^VXN, ^SKEW (``/batch-index-quotes``).

    CONSTRAINT #4: Missing benchmarks return None.
    CONSTRAINT #6: Never raises.
    """
    try:
        from data.fmp_client import FMPUnavailable, batch_index_quotes
        payload = batch_index_quotes()
        rows = _as_row_list(payload)
        out: Dict[str, Optional[float]] = {"VIX": None, "VVIX": None, "VXN": None, "SKEW": None}
        for row in rows:
            sym = str(row.get("symbol") or "").upper().replace("^", "")
            if sym in out:
                price = row.get("price") or row.get("close")
                if price is not None:
                    out[sym] = _safe_float(price)
        return out
    except Exception as exc:
        logger.warning("fetch_volatility_benchmarks failed: %s", exc)
        return {"VIX": None, "VVIX": None, "VXN": None, "SKEW": None}


# ``"{from_date}:{to_date}" -> (stored_at_monotonic, events)``. Bounded in time
# and size (docs/known_issues/data_sweep_quotes_and_fmp_feeds_2026_11.md, P13):
# a day's ``actual`` values arrive after the release, so an entry must expire
# (12 h since FMP PR 6: the feed's one consumer is the "next high-impact US
# event" column, which does not change intraday; the key carries today's ET
# date, so the cache also rolls every day. It was 1 h, i.e. one ~95 KB request
# per hourly cycle), and the daemon adds about one key per day, so only the newest
# _ECON_CALENDAR_CACHE_MAX_KEYS keys are kept (insertion order = recency).
_ECON_CALENDAR_CACHE: Dict[str, Any] = {}
_ECON_CALENDAR_CACHE_TTL_SECONDS = 43200.0
_ECON_CALENDAR_CACHE_MAX_KEYS = 32
_ECON_CALENDAR_CACHE_LOCK = threading.Lock()
_econ_cache_clock = time.monotonic


def reset_econ_calendar_cache() -> None:
    """Clear the in-memory economics calendar cache (used by tests and daily resets)."""
    with _ECON_CALENDAR_CACHE_LOCK:
        _ECON_CALENDAR_CACHE.clear()


def _econ_cache_get(key: str) -> Optional[List[Dict[str, Any]]]:
    with _ECON_CALENDAR_CACHE_LOCK:
        entry = _ECON_CALENDAR_CACHE.get(key)
        if entry is None:
            return None
        stored_at, events = entry
        if _econ_cache_clock() - stored_at >= _ECON_CALENDAR_CACHE_TTL_SECONDS:
            _ECON_CALENDAR_CACHE.pop(key, None)
            return None
        return events


def _econ_cache_put(key: str, events: List[Dict[str, Any]]) -> None:
    with _ECON_CALENDAR_CACHE_LOCK:
        _ECON_CALENDAR_CACHE.pop(key, None)  # re-insert at the newest position
        _ECON_CALENDAR_CACHE[key] = (_econ_cache_clock(), events)
        while len(_ECON_CALENDAR_CACHE) > _ECON_CALENDAR_CACHE_MAX_KEYS:
            _ECON_CALENDAR_CACHE.pop(next(iter(_ECON_CALENDAR_CACHE)), None)


def fetch_economics_calendar(
    from_date: Optional[str] = None, to_date: Optional[str] = None, country: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch macroeconomic events (CPI, PPI, NFP, FOMC rate decisions) (``/economic-calendar``).

    ``country`` (e.g. ``"US"``) is sent as FMP's own filter, so the response
    carries only that country's rows (about 368 KB smaller per call).

    CONSTRAINT #6: Never raises.
    """
    cache_key = f"{from_date}:{to_date}:{country or ''}"
    cached = _econ_cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        from data.fmp_client import FMPUnavailable, economics_calendar
        payload = economics_calendar(from_date=from_date, to_date=to_date, country=country)
        rows = _as_row_list(payload)
        events: List[Dict[str, Any]] = []
        for row in rows:
            event_name = str(row.get("event") or "").strip()
            event_date = str(row.get("date") or "").strip()
            if event_name and event_date:
                # A missing country/impact is None, never a guess: the old
                # "US"/"High" fill made an unrated row outrank real US/High
                # events in _apply_fmp_econ_calendar (CONSTRAINT #4;
                # docs/known_issues/econ_calendar_fabricated_impact_country_2026_11.md).
                country = str(row.get("country") or "").strip() or None
                impact = str(row.get("impact") or "").strip() or None
                events.append({
                    "event": event_name,
                    "date": event_date,
                    "country": country,
                    "actual": _safe_float(row.get("actual")),
                    "estimate": _safe_float(row.get("estimate")),
                    "impact": impact,
                })
        if events:
            _econ_cache_put(cache_key, events)
        return events
    except Exception as exc:
        _warn_feed_failure("fetch_economics_calendar failed: %s", exc=exc)
        return []


def fetch_peer_group(symbol: str) -> List[str]:
    """Fetch peer stock comparison group for a symbol (``/peers``).

    CONSTRAINT #6: Never raises.
    """
    try:
        from data.fmp_client import FMPUnavailable, peers
        payload = peers(symbol)
        rows = _as_row_list(payload)
        if rows and isinstance(rows[0], dict) and "peersList" in rows[0]:
            p_list = rows[0]["peersList"]
            if isinstance(p_list, list):
                return [str(p).strip().upper() for p in p_list if str(p).strip()]
        if isinstance(payload, list):
            return [str(p).strip().upper() for p in payload if isinstance(p, str)]
        return []
    except Exception as exc:
        _warn_feed_failure("fetch_peer_group(%s) failed: %s", symbol, exc=exc)
        return []

