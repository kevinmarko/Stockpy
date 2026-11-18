"""Zero-network, DB-cache-only ``MacroEconomicDTO`` loader for the preview-only
queue-builder bridges (``execution/queue_builder.py``,
``execution/options_queue_builder.py`` via ``execution/compose.py``, and
``execution/flatten_proposal.py``).

Why this exists
----------------
Each of those three bridges builds a ``RiskContext`` for
``execution.risk_gate.PreTradeRiskGate`` purely to ANNOTATE a preview
intent's ``gate_allowed``/``gate_reasons`` for a human/agent reviewer — none
of them ever place a real order. Historically all three hardcoded
``RiskContext(macro=None, ...)``, which makes ``macro_kill_switch_check``,
``stress_scenario_check``, and ``hmm_regime_check`` unconditionally PASS
("no macro context — skipping") regardless of real VIX/Sahm/regime state —
not a direct fail-open on capital (every one of these bridges structurally
forbids live placement outside narrow, already-gated conditions), but a
misleading annotation shown to whoever reviews the queue.

The daemon's advisory cycle already builds a real ``MacroEconomicDTO`` once
per cycle (``pipeline.advisory_inputs.build_macro_dto()``) and now threads it explicitly into
``compose_and_emit``/``emit_options_execution_queue``. But two callers have
no such value in scope: ``execution/kill_switch.py``'s
``GlobalKillSwitch.activate()`` (which can fire from a CLI invocation, a
watchdog, or an operator action — no pipeline ``RunResult`` anywhere nearby)
and, until its 2026-09 archive, ``pilots/mirror.py``'s follow-composer path.
This module gives such callers a
lightweight fallback: read whatever macro data is already cached in
``HistoricalStore`` (populated by the advisory cycle's own FRED fetches) with
**zero network calls**, matching the zero-network invariant
``flatten_proposal._load_current_positions()`` already has for positions.

Honesty contract (CONSTRAINT #4 / #6)
--------------------------------------
* What the cache holds. The ``macro_history`` table has exactly one writer,
  ``HistoricalStore._upsert_macro`` (from ``get_macro``'s top-up), which
  stores the columns of ``DataEngine.fetch_macro_history()``:
  ``data_engine.FRED_MACRO_HISTORY_SERIES``. This reader reads only
  ``CACHE_SERIES`` (VIXCLS, T10Y2Y, BAMLH0A0HYM2, SAHMREALTIME, UNRATE), and
  ``tests/test_macro_snapshot.py`` pins that set as a subset of what the
  writer stores. (Until 2026-11-18 it required SAHMREALTIME, which the writer
  did not store then, so in production it always returned ``None`` and the
  risk gate's macro checks passed silently -- PR #1186 review.)
* Sahm, publisher first (PR #1186 review F2). The newest cached SAHMREALTIME
  observation -- FRED's own published value, which FRED publishes across
  the unpublished October 2025 UNRATE month -- is used when it passes the
  staleness bound. Otherwise Sahm is derived from the cached monthly UNRATE
  with ``macro_engine.sahm_from_unrate`` (the function the live UNRATE
  fallback in ``MacroEngine._calculate_sahm_rule_detailed`` uses; it puts
  the series on a one-row-per-month grid itself, so a month FRED never
  published is a NaN in the window, never a silently stretched window, and
  rounds to FRED's two decimals). UNRATE is therefore only needed when
  SAHMREALTIME is missing or stale: the DTO carries no UNRATE value of its
  own, so requiring it beside a fresh published Sahm would add nothing. The
  source used is recorded in ``macro_data_as_of`` (the other Sahm series
  maps to None) and logged at INFO.
* Staleness. Each series' newest finite cached observation must pass
  ``data_engine.fred_observation_is_stale`` against ``now`` (default
  ``data_engine._utc_now()``): 10 days for the daily series, 100 for
  SAHMREALTIME and UNRATE (``FRED_MAX_OBSERVATION_AGE_DAYS``; undated counts
  as stale). Rows dated after ``now`` are ignored, so a pinned ``now`` reads
  the cache as of then.
* No cache at all -- the SQLite DB file does not exist yet, the
  ``macro_history`` table does not exist, or it holds no row for any of
  ``CACHE_SERIES`` (a fresh install, or the macro engine has never run):
  returns ``None`` and logs a WARNING. The gate then skips its macro checks
  as ``risk_gate.py`` documents (fail open, but audible).
* A read error is NOT an empty cache (PR #1186 review F5): when the store
  cannot be opened although its DB file exists (or the backend is not a
  SQLite file), when the table check fails, or when any series read raises
  or returns rows that cannot be parsed, the result is the all-NaN
  ``data_unavailable=True`` DTO (fail closed), with a WARNING.
* A cache that exists but where any direct series is missing, stale or
  non-finite, or where no Sahm source is usable: returns a DTO with
  ``data_unavailable=True`` and NaN for each unusable value (never a
  placeholder). ``MacroEconomicDTO.killSwitch`` is then True and
  ``market_regime`` is RECESSION, ``macro_kill_switch_check`` blocks BUYs
  with its "macro data unavailable" wording and ``stress_scenario_check``
  blocks premium selling; both return before formatting a NaN.
* ``macro_data_as_of`` maps each of ``CACHE_SERIES`` to the ISO date of the
  observation actually used, None for an unusable or unused one -- the
  convention ``pipeline/advisory_inputs.build_macro_dto`` uses.
  ``sahm_used_fallback`` keeps its DTO meaning: False for a real reading
  (published or UNRATE-derived), True when no Sahm reading was available.
* ``inflation_rate``/``nominal_10y`` are NaN: the cache holds neither CPI
  YoY nor DGS10, and none of the three risk-gate macro checks read them.
* ``hmm_risk_on_probability``/``hmm_regime_state`` stay ``None`` -- computing
  the HMM's second opinion needs ~504 days of SPY bars and a fitted
  ``HMMRegimeDetector``, out of scope for a lightweight cache read.
  ``dto_models.MacroEconomicDTO``'s own docstring already treats ``None``
  here as "the HMM did not run this cycle" -- a pre-existing, sanctioned
  degradation, not a new one.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from dto_models import MacroEconomicDTO

logger = logging.getLogger(__name__)

# FRED series read directly from the cache -> MacroEconomicDTO constructor
# kwargs. Mirrors pipeline/advisory_inputs.py::build_macro_dto()'s mapping, so
# a cached value here means what it would mean coming from a live fetch.
_DIRECT_SERIES: Dict[str, str] = {
    "VIXCLS": "vix_value",
    "T10Y2Y": "yield_curve_10y_2y",
    "BAMLH0A0HYM2": "high_yield_oas",
}
#: FRED's published Sahm Rule indicator: the preferred Sahm source.
_SAHM_PUBLISHED_SERIES = "SAHMREALTIME"
#: The Sahm Rule input, used only when no fresh SAHMREALTIME is cached
#: (sahm_rule_indicator is then derived with macro_engine.sahm_from_unrate).
_SAHM_INPUT_SERIES = "UNRATE"
#: The Sahm sources in order of preference; the first usable one is used.
SAHM_SOURCE_SERIES: Tuple[str, ...] = (_SAHM_PUBLISHED_SERIES, _SAHM_INPUT_SERIES)

#: Every series this reader reads from the HistoricalStore macro cache: the
#: three direct series (each required) plus the Sahm sources (one usable
#: source required). Must stay a subset of data_engine.FRED_MACRO_HISTORY_SERIES,
#: the columns the cache's only writer stores (pinned by
#: tests/test_macro_snapshot.py).
CACHE_SERIES: Tuple[str, ...] = tuple(_DIRECT_SERIES) + SAHM_SOURCE_SERIES
#: Backward-compatible name for ``CACHE_SERIES``.
REQUIRED_CACHE_SERIES: Tuple[str, ...] = CACHE_SERIES

_MACRO_TABLE = "macro_history"


class _CacheReadError(Exception):
    """A cache read failed in a way that is not "there is no cache"."""


def _read_cached_series(store: Any, series_id: str) -> pd.Series:
    """The cached finite observations of ``series_id`` (ascending, tz-naive
    DatetimeIndex; possibly empty). Raises ``_CacheReadError`` when the read
    itself fails or its rows cannot be parsed.

    Private, cache-only read -- deliberately NOT the public ``get_macro()``,
    which can trigger a live FRED top-up fetch: this path stays zero-network.
    """
    try:
        df = store._read_macro_series(series_id)
    except Exception as exc:
        raise _CacheReadError(f"{series_id}: cache read failed ({exc})") from exc
    if df is None or df.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]), name=series_id)
    try:
        index = pd.to_datetime(df["date"], errors="coerce")
        values = pd.to_numeric(df["value"], errors="coerce").astype(float)
        series = pd.Series(values.to_numpy(), index=pd.DatetimeIndex(index), name=series_id)
        series = series[series.index.notna() & np.isfinite(series.to_numpy())]
        return series.sort_index()
    except Exception as exc:
        raise _CacheReadError(f"{series_id}: cached rows unreadable ({exc})") from exc


def _absent_database_reason(db_url: str) -> Optional[str]:
    """Why there can be no cache at ``db_url`` yet, or None when there may be.

    Only a SQLite FILE that does not exist is "absent"; any other backend
    (Postgres) or form is left to the store, whose failures fail closed.
    """
    try:
        from sqlalchemy.engine import make_url

        url = make_url(db_url) if "://" in db_url else None
    except Exception:
        return None
    if url is None:
        path = db_url  # a bare file path, as HistoricalStore accepts
    elif url.get_backend_name() == "sqlite":
        path = url.database or ""
        if path in ("", ":memory:"):
            return "in-memory SQLite (no persistent cache)"
        if path.startswith("file:"):
            return None  # URI form: let the store decide
    else:
        return None
    if not os.path.exists(path):
        return "the SQLite database file does not exist yet"
    return None


def _macro_table_exists(store: Any) -> bool:
    """True when the store's database has the ``macro_history`` table.
    Raises on a failed check (the caller fails closed)."""
    from sqlalchemy import inspect

    return bool(inspect(store.engine).has_table(_MACRO_TABLE))


def _newest_date(series: pd.Series) -> str:
    return series.index[-1].date().isoformat()


def load_cached_macro_dto(now: Optional[datetime] = None) -> "Optional[MacroEconomicDTO]":
    """Build a ``MacroEconomicDTO`` from the macro data already cached in
    ``HistoricalStore``, with ZERO network calls. See the module docstring.

    * No cache (no DB file, no ``macro_history`` table, or no row for any
      of ``CACHE_SERIES``): ``None`` and a WARNING.
    * A failed read (store unopenable although its file exists, table check
      or any series read raising, unparseable rows): the all-NaN
      ``data_unavailable=True`` DTO and a WARNING.
    * Otherwise a DTO. Any direct series missing, stale (relative to
      ``now``, default UTC now) or non-finite, or no usable Sahm source
      (fresh SAHMREALTIME, else a computable Sahm from fresh UNRATE), gives
      ``data_unavailable=True`` with NaN for the unusable values and a
      WARNING naming each problem.

    Never raises. An unexpected failure degrades to the all-NaN
    ``data_unavailable=True`` DTO, so a bug in this reader can never turn a
    cache that may exist into a silent fail-open; only if even that DTO
    cannot be built is the result ``None``. Both log a WARNING.
    """
    try:
        import data.historical_store as historical_store
        from data_engine import _utc_date, _utc_now, fred_observation_is_stale
        from dto_models import MacroEconomicDTO

        now = _utc_now() if now is None else now
        cutoff = pd.Timestamp(_utc_date(now))

        # The same resolution HistoricalStore(db_path=None) does, made here
        # so "no DB file yet" (no cache) can be told apart from a store that
        # exists but cannot be opened (a read error).
        db_url = historical_store.resolve_database_url()
        absent = _absent_database_reason(db_url)
        if absent is not None:
            return _no_cache(absent)
        try:
            store = historical_store.HistoricalStore(db_path=db_url, readonly=True)
            if not _macro_table_exists(store):
                return _no_cache(f"no {_MACRO_TABLE} table")
            cached: Dict[str, pd.Series] = {}
            for series_id in CACHE_SERIES:
                series = _read_cached_series(store, series_id)
                # As of `now`: an observation dated after it is not visible.
                cached[series_id] = series[series.index <= cutoff]
        except Exception as exc:
            logger.warning(
                "macro_snapshot: the macro cache exists but could not be read (%s); "
                "returning a data_unavailable DTO (fail closed)", exc,
            )
            return _all_unavailable_dto()

        if all(s.empty for s in cached.values()):
            return _no_cache(f"no cached observation for any of {list(CACHE_SERIES)}")

        problems: Dict[str, str] = {}
        values: Dict[str, float] = {}
        as_of: Dict[str, Optional[str]] = {sid: None for sid in CACHE_SERIES}

        for series_id, field in _DIRECT_SERIES.items():
            series = cached[series_id]
            if series.empty:
                problems[series_id] = "no cached observation"
                continue
            newest = _newest_date(series)
            if fred_observation_is_stale(series_id, newest, now=now):
                problems[series_id] = f"stale (newest cached observation {newest})"
                continue
            values[field] = float(series.iloc[-1])
            as_of[series_id] = newest

        sahm, sahm_source, sahm_notes = _resolve_sahm(cached, now, fred_observation_is_stale)
        if sahm_source is None:
            problems["Sahm"] = "; ".join(sahm_notes)
        else:
            values["sahm_rule_indicator"] = sahm
            as_of[sahm_source] = _newest_date(cached[sahm_source])
            logger.info(
                "macro_snapshot: Sahm %.2f from cached %s (%s)%s", sahm, sahm_source,
                "FRED's published value" if sahm_source == _SAHM_PUBLISHED_SERIES
                else "derived with macro_engine.sahm_from_unrate",
                f" [{'; '.join(sahm_notes)}]" if sahm_notes else "",
            )

        nan = float("nan")
        data_unavailable = bool(problems)
        if data_unavailable:
            logger.warning(
                "macro_snapshot: cached macro data incomplete (%s); building the "
                "DTO with data_unavailable=True (macro kill switch on, fail closed)",
                "; ".join(f"{sid}: {why}" for sid, why in problems.items()),
            )
        return MacroEconomicDTO(
            yield_curve_10y_2y=values.get("yield_curve_10y_2y", nan),
            high_yield_oas=values.get("high_yield_oas", nan),
            inflation_rate=nan,
            nominal_10y=nan,
            vix_value=values.get("vix_value", nan),
            sahm_rule_indicator=values.get("sahm_rule_indicator", nan),
            data_unavailable=data_unavailable,
            sahm_used_fallback="sahm_rule_indicator" not in values,
            macro_data_as_of=as_of,
        )
    except Exception as exc:  # belt-and-suspenders dead-letter
        logger.warning(
            "macro_snapshot: load_cached_macro_dto failed (%s); returning a "
            "data_unavailable DTO (fail closed)", exc,
        )
        return _all_unavailable_dto()


def _resolve_sahm(
    cached: Dict[str, pd.Series], now: Any, is_stale: Any,
) -> Tuple[float, Optional[str], list]:
    """``(value, source_series, notes)`` for the first usable Sahm source in
    ``SAHM_SOURCE_SERIES``; ``(nan, None, notes)`` when none is usable. The
    notes say why each skipped source was skipped."""
    notes = []
    published = cached[_SAHM_PUBLISHED_SERIES]
    if published.empty:
        notes.append(f"no cached {_SAHM_PUBLISHED_SERIES}")
    else:
        newest = _newest_date(published)
        if is_stale(_SAHM_PUBLISHED_SERIES, newest, now=now):
            notes.append(f"{_SAHM_PUBLISHED_SERIES} stale (newest {newest})")
        else:
            return float(published.iloc[-1]), _SAHM_PUBLISHED_SERIES, notes

    unrate = cached[_SAHM_INPUT_SERIES]
    if unrate.empty:
        notes.append(f"no cached {_SAHM_INPUT_SERIES}")
        return float("nan"), None, notes
    newest = _newest_date(unrate)
    if is_stale(_SAHM_INPUT_SERIES, newest, now=now):
        notes.append(f"{_SAHM_INPUT_SERIES} stale (newest {newest})")
        return float("nan"), None, notes
    from macro_engine import SAHM_MIN_UNRATE_ROWS, sahm_from_unrate

    sahm = sahm_from_unrate(unrate)
    if not np.isfinite(sahm):
        notes.append(
            f"Sahm not computable from cached {_SAHM_INPUT_SERIES} (needs "
            f"{SAHM_MIN_UNRATE_ROWS} consecutive monthly observations, newest {newest})"
        )
        return float("nan"), None, notes
    return float(sahm), _SAHM_INPUT_SERIES, notes


def _no_cache(why: str) -> None:
    logger.warning(
        "macro_snapshot: no cached macro data available (%s); "
        "RiskContext.macro will be None -- macro_kill_switch/hmm_regime/"
        "stress_scenario checks fail-open as documented", why,
    )
    return None


def _all_unavailable_dto() -> "Optional[MacroEconomicDTO]":
    """Every value NaN, ``data_unavailable=True``; None only if the DTO
    itself cannot be built."""
    try:
        from dto_models import MacroEconomicDTO

        nan = float("nan")
        return MacroEconomicDTO(
            yield_curve_10y_2y=nan, high_yield_oas=nan, inflation_rate=nan,
            nominal_10y=nan, vix_value=nan, sahm_rule_indicator=nan,
            data_unavailable=True, sahm_used_fallback=True,
            macro_data_as_of={sid: None for sid in CACHE_SERIES},
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("macro_snapshot: could not build a data_unavailable DTO (%s)", exc)
        return None
