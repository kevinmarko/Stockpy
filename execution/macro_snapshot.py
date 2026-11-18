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
  ``data_engine.FRED_MACRO_HISTORY_SERIES``. SAHMREALTIME is NOT one of them
  (that history feeds the HMM's features). Until 2026-11-18 this reader
  required SAHMREALTIME, so in production it always found it missing and
  returned ``None``, and the risk gate's macro checks passed silently on
  every path that used it (PR #1186 review). It now reads only
  ``REQUIRED_CACHE_SERIES`` (VIXCLS, T10Y2Y, BAMLH0A0HYM2, UNRATE), and
  ``tests/test_macro_snapshot.py`` pins that set as a subset of what the
  writer stores.
* Sahm is derived from the cached monthly UNRATE through
  ``macro_engine.sahm_from_unrate``, the same function the live UNRATE
  fallback in ``MacroEngine._calculate_sahm_rule_detailed`` uses. The cached
  UNRATE is put on a one-row-per-month grid first, so a month FRED never
  published (stored as NULL, dropped by ``_read_macro_series``) is a NaN in
  the window, exactly as it is on the live path, never a silently
  stretched window.
* Staleness. Each series' newest finite cached observation must pass
  ``data_engine.fred_observation_is_stale`` against ``now`` (default
  ``data_engine._utc_now()``): 10 days for the daily series, 100 for UNRATE
  (``FRED_MAX_OBSERVATION_AGE_DAYS``; undated counts as stale). Rows dated
  after ``now`` are ignored, so a pinned ``now`` reads the cache as of then.
* No cache at all (every required series empty or unreadable -- a fresh
  install, or the macro engine has never run): returns ``None`` and logs a
  WARNING. The gate then skips its macro checks as ``risk_gate.py``
  documents (fail open, but audible).
* A cache that exists but where any required series is missing, stale or
  non-finite, or where Sahm cannot be computed: returns a DTO with
  ``data_unavailable=True`` and NaN for each unusable value (never a
  placeholder). ``MacroEconomicDTO.killSwitch`` is then True and
  ``market_regime`` is RECESSION, ``macro_kill_switch_check`` blocks BUYs
  with its "macro data unavailable" wording and ``stress_scenario_check``
  blocks premium selling; both return before formatting a NaN.
* ``macro_data_as_of`` maps each required series to the ISO date of the
  observation actually used (UNRATE for Sahm), None for an unusable one --
  the convention ``pipeline/advisory_inputs.build_macro_dto`` uses.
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
# The Sahm Rule input (sahm_rule_indicator is derived from it, see
# macro_engine.sahm_from_unrate).
_SAHM_INPUT_SERIES = "UNRATE"

#: Every series this reader requires from the HistoricalStore macro cache.
#: Must stay a subset of data_engine.FRED_MACRO_HISTORY_SERIES, the columns
#: the cache's only writer stores (pinned by tests/test_macro_snapshot.py).
REQUIRED_CACHE_SERIES: Tuple[str, ...] = tuple(_DIRECT_SERIES) + (_SAHM_INPUT_SERIES,)


def _read_cached_series(store: Any, series_id: str) -> Tuple[Optional[pd.Series], Optional[str]]:
    """``(series, None)`` with the cached finite observations of
    ``series_id`` (ascending, tz-naive DatetimeIndex; possibly empty), or
    ``(None, reason)`` when the read itself failed.

    Private, cache-only read -- deliberately NOT the public ``get_macro()``,
    which can trigger a live FRED top-up fetch: this path stays zero-network.
    """
    try:
        df = store._read_macro_series(series_id)
    except Exception as exc:
        return None, f"cache read failed ({exc})"
    if df is None or df.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]), name=series_id), None
    try:
        index = pd.to_datetime(df["date"], errors="coerce")
        values = pd.to_numeric(df["value"], errors="coerce").astype(float)
        series = pd.Series(values.to_numpy(), index=pd.DatetimeIndex(index), name=series_id)
        series = series[series.index.notna() & np.isfinite(series.to_numpy())]
        return series.sort_index(), None
    except Exception as exc:
        return None, f"cached rows unreadable ({exc})"


def _monthly_grid(unrate: pd.Series) -> Optional[pd.Series]:
    """UNRATE on a one-row-per-month grid from its first to its last month,
    NaN for a month with no cached observation. None when the series is not
    one observation per month (fail closed: the Sahm windows are positional).
    """
    periods = unrate.index.to_period("M")
    if periods.has_duplicates:
        return None
    monthly = pd.Series(unrate.to_numpy(), index=periods)
    return monthly.reindex(pd.period_range(periods.min(), periods.max(), freq="M"))


def load_cached_macro_dto(now: Optional[datetime] = None) -> "Optional[MacroEconomicDTO]":
    """Build a ``MacroEconomicDTO`` from the macro data already cached in
    ``HistoricalStore``, with ZERO network calls. See the module docstring.

    * No cached rows for any of ``REQUIRED_CACHE_SERIES`` (or none readable):
      ``None`` and a WARNING.
    * Otherwise a DTO. Any required series missing, stale (relative to
      ``now``, default UTC now) or non-finite, or a Sahm value that cannot
      be computed from the cached UNRATE, gives ``data_unavailable=True``
      with NaN for the unusable values and a WARNING naming each problem.

    Never raises. An unexpected failure before any cached row was seen
    degrades to ``None``; one after (the cache exists) degrades to an all-NaN
    ``data_unavailable=True`` DTO, so a bug in this reader can never turn a
    present cache back into a silent fail-open. Both log a WARNING.
    """
    cache_present = False
    try:
        from data.historical_store import HistoricalStore  # lazy -- avoid cycles
        from data_engine import _utc_date, _utc_now, fred_observation_is_stale
        from dto_models import MacroEconomicDTO

        now = _utc_now() if now is None else now
        cutoff = pd.Timestamp(_utc_date(now))
        store = HistoricalStore(readonly=True)

        cached: Dict[str, Optional[pd.Series]] = {}
        problems: Dict[str, str] = {}
        for series_id in REQUIRED_CACHE_SERIES:
            series, read_error = _read_cached_series(store, series_id)
            if series is not None:
                # As of `now`: an observation dated after it is not visible.
                series = series[series.index <= cutoff]
            cached[series_id] = series
            if read_error is not None:
                problems[series_id] = read_error
            elif series is None or series.empty:
                problems[series_id] = "no cached observation"

        if all(s is None or s.empty for s in cached.values()):
            logger.warning(
                "macro_snapshot: no cached macro data available (series=%s: %s); "
                "RiskContext.macro will be None -- macro_kill_switch/hmm_regime/"
                "stress_scenario checks fail-open as documented",
                list(REQUIRED_CACHE_SERIES), problems,
            )
            return None
        cache_present = True

        values: Dict[str, float] = {}
        as_of: Dict[str, Optional[str]] = {sid: None for sid in REQUIRED_CACHE_SERIES}
        for series_id in REQUIRED_CACHE_SERIES:
            series = cached[series_id]
            if series_id in problems or series is None or series.empty:
                continue
            newest = series.index[-1].date().isoformat()
            if fred_observation_is_stale(series_id, newest, now=now):
                problems[series_id] = f"stale (newest cached observation {newest})"
                continue
            if series_id in _DIRECT_SERIES:
                values[_DIRECT_SERIES[series_id]] = float(series.iloc[-1])
                as_of[series_id] = newest
                continue
            # UNRATE -> the Sahm Rule indicator, through the one shared function.
            try:
                from macro_engine import SAHM_MIN_UNRATE_ROWS, sahm_from_unrate

                monthly = _monthly_grid(series)
                sahm = float("nan") if monthly is None else sahm_from_unrate(monthly)
            except Exception as exc:
                problems[series_id] = f"Sahm computation failed ({exc})"
                continue
            if not np.isfinite(sahm):
                problems[series_id] = (
                    f"Sahm not computable from cached UNRATE (needs "
                    f"{SAHM_MIN_UNRATE_ROWS} consecutive monthly observations, "
                    f"newest {newest})"
                )
                continue
            values["sahm_rule_indicator"] = sahm
            as_of[series_id] = newest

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
        if cache_present:
            logger.warning(
                "macro_snapshot: load_cached_macro_dto failed after reading the cache "
                "(%s); returning a data_unavailable DTO (fail closed)", exc,
            )
            return _all_unavailable_dto()
        logger.warning("macro_snapshot: load_cached_macro_dto failed (%s); returning None", exc)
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
            macro_data_as_of={sid: None for sid in REQUIRED_CACHE_SERIES},
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("macro_snapshot: could not build a data_unavailable DTO (%s)", exc)
        return None
