"""
InvestYo Quant Platform - Data Acquisition & Provider Interface
===============================================================
Step 4 of the Modernization Roadmap: Dependency Injection & Decoupling.

This module introduces the IDataProvider Abstract Base Class (ABC) interface,
allowing data consumption layers to be isolated from real-time API integrations.
It provides both the live DataEngine and the deterministic MockDataEngine.
"""

from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
import socket
import threading
import pandas as pd
import numpy as np
from fredapi import Fred
from datetime import datetime, timedelta, timezone
import logging
from typing import Dict, FrozenSet, List, Any, Optional, Tuple

from settings import settings

# Configure module-level logger
logger = logging.getLogger("Data_Engine")
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')


def _iso_date_or_none(value: Any) -> Optional[str]:
    """``YYYY-MM-DD`` for a date-like value, None when it is missing or unparseable."""
    if value is None:
        return None
    try:
        ts = pd.Timestamp(value)
    except Exception:
        return None
    if pd.isna(ts):
        return None
    return ts.date().isoformat()


def _observation_date(series: Any) -> Optional[str]:
    """The index date of a FRED series' last observation, or None.

    None unless the index is a real ``DatetimeIndex``: a positional index is
    not a date, and ``pd.Timestamp(2)`` would read as 1970-01-01 (never guess).
    """
    try:
        if not isinstance(series.index, pd.DatetimeIndex):
            return None
        return _iso_date_or_none(series.index[-1])
    except Exception:
        return None


#: How many of a FRED series' most recent observations the current-snapshot
#: read asks for. FRED marks a missing observation with "." (fredapi turns it
#: into NaN): a market holiday for the daily series, or a skipped release
#: such as UNRATE's October 2025 gap. Ten is enough to step past those to the
#: newest real reading.
FRED_SNAPSHOT_WINDOW = 10

#: Oldest a current-snapshot FRED reading may be, in calendar days (UTC date
#: of the read minus the observation's date), before it counts as NO reading.
#: A paused or discontinued series keeps serving its last value forever, and
#: ``fred_latest_observation`` would otherwise hand that value to the
#: kill switch as if it were current. A stale reading is handled exactly like
#: "no finite observation": a snapshot key degrades to its placeholder and is
#: reported fabricated, SAHMREALTIME falls to the UNRATE computation.
#:
#: The ages are deliberately generous so normal publication lags never trip:
#:
#: * Daily series (T10Y2Y, BAMLH0A0HYM2, VIXCLS) -- 10 days. FRED posts them
#:   one to two business days behind. The longest normal gap is a holiday
#:   weekend (Friday or Monday holiday: 3 missing days) read before the next
#:   post arrives, about 5-6 days; Christmas and New Year fall a week apart
#:   so they never stack into one longer gap. 10 days leaves several days of
#:   margin and still catches a series that has stopped within two weeks.
#: * Monthly series (UNRATE, SAHMREALTIME) -- 100 days. The observation is
#:   dated the 1st of its reference month and published with the jobs report
#:   about 5 weeks later, so just before the next release the newest value is
#:   normally 65-67 days old (worst case ~68). A 75-day bound would leave
#:   only ~8 days of margin: one delayed BLS release (the October 2025
#:   shutdown skip) would force SAHMREALTIME and the manual UNRATE path to
#:   their fallback and the kill switch on for weeks over data merely a few
#:   weeks late. 100 days (~68 + a one-month release slip) tolerates that and
#:   still rejects a series that has really stopped.
#:
#: Gaps beyond these (a discontinued series, a release missing for months)
#: are exactly what this bound is for: the reading is not current, so it is
#: not used. A fail-closed safety bound, not a tunable setting.
FRED_MAX_OBSERVATION_AGE_DAYS: Dict[str, int] = {
    'T10Y2Y': 10,
    'BAMLH0A0HYM2': 10,
    'VIXCLS': 10,
    'UNRATE': 100,
    'SAHMREALTIME': 100,
}


#: The FRED series ``DataEngine.fetch_macro_history()`` fetches, in column
#: order. They are also exactly what the ``HistoricalStore`` macro cache holds:
#: its one writer (``HistoricalStore._upsert_macro``, called from
#: ``get_macro``'s top-up) stores the columns of that method's frame. A reader
#: of the cache (``execution/macro_snapshot.py``) may only read series in this
#: tuple; ``tests/test_macro_snapshot.py`` pins that.
#:
#: SAHMREALTIME (2026-11-18, PR #1186 review F2) is cached so the cache read
#: can use FRED's PUBLISHED Sahm value: FRED publishes it across the
#: unpublished October 2025 UNRATE month, while a Sahm derived from cached
#: UNRATE is NaN for every 15-month window holding that gap (through
#: 2026-12). It is an optional column (``FRED_MACRO_HISTORY_OPTIONAL_SERIES``)
#: and every consumer selects columns by name, so it changes nothing else
#: (``tests/test_data_engine_macro_history.py``).
FRED_MACRO_HISTORY_SERIES: Tuple[str, ...] = (
    'VIXCLS', 'T10Y2Y', 'BAMLH0A0HYM2', 'BAA10Y', 'UNRATE', 'T10YIE',
    'BAMLC0A0CM', 'FEDFUNDS', 'SAHMREALTIME',
)

#: Series in ``FRED_MACRO_HISTORY_SERIES`` whose fetch failure must not cost
#: the frame its other columns. ``fetch_macro_history`` is otherwise
#: all-or-nothing (one failed series -> the empty frame), and the HMM's
#: features and the validation adapters predate SAHMREALTIME: a FRED hiccup on
#: the one series only the cache's Sahm read uses must not blank them. A
#: failed optional series is left OUT of the frame (no NaN column), so the
#: rows already cached for it are kept rather than overwritten with NULL, and
#: they age out through ``FRED_MAX_OBSERVATION_AGE_DAYS`` like any stale read.
FRED_MACRO_HISTORY_OPTIONAL_SERIES: FrozenSet[str] = frozenset({'SAHMREALTIME'})


def _utc_now() -> datetime:
    """The current time, timezone-aware UTC (one place tests can pin)."""
    return datetime.now(timezone.utc)


def _utc_date(now: Optional[Any] = None):
    """The UTC calendar date of ``now`` (default: the current time).

    A naive datetime is taken to be UTC already; a plain ``date`` is used
    as-is.
    """
    if now is None:
        now = _utc_now()
    if isinstance(now, datetime):
        if now.tzinfo is not None:
            now = now.astimezone(timezone.utc)
        return now.date()
    return pd.Timestamp(now).date()


def fred_observation_is_stale(
    series_id: str, as_of: Optional[str], *, now: Optional[Any] = None,
    max_age_days: Optional[int] = None,
) -> bool:
    """True when a FRED observation dated ``as_of`` is too old to be current.

    ``max_age_days`` defaults to ``FRED_MAX_OBSERVATION_AGE_DAYS[series_id]``;
    a series with no bound there is never stale. With a bound, an undatable
    observation (``as_of`` None or unparseable) counts as stale: it cannot be
    shown to be current (fail closed). Real fredapi responses are always
    dated, so this only rejects malformed input.
    """
    if max_age_days is None:
        max_age_days = FRED_MAX_OBSERVATION_AGE_DAYS.get(series_id)
    if max_age_days is None:
        return False
    observed = _iso_date_or_none(as_of)
    if observed is None:
        return True
    age_days = (_utc_date(now) - pd.Timestamp(observed).date()).days
    return age_days > int(max_age_days)


@dataclass(frozen=True)
class MacroRawSnapshot:
    """One current-snapshot macro read, with its own bookkeeping.

    ``values`` is the dict ``fetch_macro_raw()`` returns; ``fabricated_keys``
    are the keys of ``values`` holding a placeholder rather than a real
    reading; ``as_of`` maps each key to the ISO date of the observation its
    value came from (None for a placeholder). All three come from the same
    fetch, so a caller reading them never pairs one fetch's values with
    another fetch's flags or dates, which the ``last_macro_raw_*`` instance
    attributes on a shared engine cannot promise.
    """

    values: Dict[str, Any]
    fabricated_keys: FrozenSet[str] = frozenset()
    as_of: Dict[str, Optional[str]] = field(default_factory=dict)


_FRED_TIMEOUT_LOCK = threading.Lock()
# Active bounds, oldest first: (token, seconds). The socket default is the
# newest active bound, or the saved original once none is active.
_FRED_TIMEOUT_ACTIVE: List[Tuple[object, float]] = []
_FRED_TIMEOUT_SAVED: Optional[float] = None


@contextmanager
def _bounded_fred_timeout(seconds: float):
    """Bounds every socket opened inside the ``with`` block to ``seconds``.

    2026-08 fix: ``fredapi.Fred.get_series()`` calls a bare ``urlopen(url)``
    with no timeout parameter and no session-injection hook anywhere in the
    class (confirmed against the installed library source) -- a stalled FRED
    connection used to block forever, wedging the entire pipeline cycle (see
    docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md).
    ``socket.setdefaulttimeout()`` scoped as narrowly as possible around the
    call is the only lever available short of vendoring fredapi.

    Process-global, not thread-local: the previous default is always restored
    in ``finally``, even on exception, so this can only ever ADD a bound to a
    call that had none -- every other network call in this codebase that
    matters already sets its own explicit ``timeout=`` (FMP, GDELT) rather
    than depending on the socket default, so the narrow window where another
    thread opens an unrelated socket during this block (and would inherit
    this same bound) has no observed downside.

    Re-entrant across threads (codebase review 2026-11-22): the save/restore
    used to be per call, so two overlapping blocks could restore each other's
    value -- leaving one FRED call unbounded and the 10 s default stuck on
    for the whole process. Now the first active block saves the original
    default, each exit falls back to the newest still-active bound, and the
    last exit restores the original.
    """
    global _FRED_TIMEOUT_SAVED
    token = object()
    with _FRED_TIMEOUT_LOCK:
        if not _FRED_TIMEOUT_ACTIVE:
            _FRED_TIMEOUT_SAVED = socket.getdefaulttimeout()
        _FRED_TIMEOUT_ACTIVE.append((token, seconds))
        socket.setdefaulttimeout(seconds)
    try:
        yield
    finally:
        with _FRED_TIMEOUT_LOCK:
            _FRED_TIMEOUT_ACTIVE[:] = [e for e in _FRED_TIMEOUT_ACTIVE if e[0] is not token]
            if _FRED_TIMEOUT_ACTIVE:
                socket.setdefaulttimeout(_FRED_TIMEOUT_ACTIVE[-1][1])
            else:
                socket.setdefaulttimeout(_FRED_TIMEOUT_SAVED)


def fred_series(fred: Any, series_id: str, **kwargs: Any) -> pd.Series:
    """A FRED series' observations, bounded by ``settings.FRED_REQUEST_TIMEOUT_SECONDS``
    and returned in ascending date order.

    For callers that need the full history (or a FRED-side window passed via
    ``**kwargs``, e.g. ``observation_start=``). Values are returned as FRED
    served them: an unpublished observation (FRED's ``'.'``, which fredapi
    turns into NaN) stays NaN, so the caller decides how a gap is handled.
    Raises whatever ``fred.get_series`` raises (fredapi raises ``ValueError``
    for an unknown series; a stalled socket raises ``TimeoutError``).

    Takes the ``fred`` client object itself (``DataEngine.fred``, or any
    stand-in exposing ``get_series``), not a DataEngine.
    """
    with _bounded_fred_timeout(settings.FRED_REQUEST_TIMEOUT_SECONDS):
        series = fred.get_series(series_id, **kwargs)
    if series is None:
        raise ValueError(f"FRED {series_id}: no data returned")
    return series.sort_index()


class FredNoCurrentObservation(ValueError):
    """``fred_latest_observation`` found no usable reading: no finite value
    in the window, or the newest finite one is older than the series'
    ``FRED_MAX_OBSERVATION_AGE_DAYS`` bound (or undated). A ``ValueError``
    subclass, so every caller that catches ``ValueError``/``Exception`` fails
    closed the same way for both cases."""


def fred_latest_observation(
    fred: Any, series_id: str, n: int = FRED_SNAPSHOT_WINDOW, *,
    now: Optional[Any] = None, max_age_days: Optional[int] = None,
) -> Tuple[float, Optional[str]]:
    """The newest finite, current observation of a FRED series and its ISO date.

    2026-11-18 fix (data-pipeline review, #1185): FRED's
    ``series/observations`` endpoint defaults to ``sort_order=asc`` with
    ``limit`` capping the response from the OLDEST end, and fredapi 0.5.2's
    ``get_series`` forwards extra kwargs straight into that request and
    builds its ``pd.Series`` in response order. So ``get_series(id, limit=1)``
    -- what the macro snapshot used to call -- returns the series'
    first-ever observation (T10Y2Y 1976, UNRATE 1948, SAHMREALTIME 1959),
    not the latest one.

    This asks for the newest ``n`` rows (``sort_order='desc', limit=n``),
    which arrive newest-FIRST, then drops non-finite values (an unpublished
    ``'.'`` observation, e.g. a market holiday) and sorts ascending before
    taking the last row -- ``.iloc[-1]`` on the unsorted desc response would
    be the OLDEST of the ``n``. The window lets a holiday or a missing
    release fall back to the previous real observation; the returned date is
    that observation's own date, never the request date.

    Staleness bound (#1186 follow-up): a paused or discontinued series keeps
    serving its last value forever, so the newest finite observation must
    also be no older than ``max_age_days`` calendar days (default
    ``FRED_MAX_OBSERVATION_AGE_DAYS[series_id]``; a series with no bound
    there is never stale), compared as UTC dates against ``now`` (default
    the current time, via ``_utc_now``). With a bound, an undatable
    observation counts as stale (fail closed).

    Raises ``FredNoCurrentObservation`` (a ``ValueError``) when no finite
    value is in the window or the newest one is stale -- never a NaN
    reading, a stale reading or a placeholder -- and whatever
    ``fred.get_series`` raises. Bounded by
    ``settings.FRED_REQUEST_TIMEOUT_SECONDS`` via ``fred_series`` (fredapi
    has no timeout of its own; see ``_bounded_fred_timeout``).
    """
    # The desc window arrives newest-first; fred_series sorts it ascending
    # (and the sort below keeps that true whatever fred_series does).
    raw = fred_series(fred, series_id, sort_order='desc', limit=int(n))
    values = pd.to_numeric(pd.Series(raw), errors='coerce')
    window = values[np.isfinite(values.to_numpy(dtype=float))].sort_index()
    if window.empty:
        raise FredNoCurrentObservation(
            f"FRED {series_id}: no finite observation among the latest {n} rows"
        )
    as_of = _observation_date(window)
    if fred_observation_is_stale(series_id, as_of, now=now, max_age_days=max_age_days):
        bound = (max_age_days if max_age_days is not None
                 else FRED_MAX_OBSERVATION_AGE_DAYS.get(series_id))
        raise FredNoCurrentObservation(
            f"FRED {series_id}: newest finite observation ({as_of or 'undated'}) "
            f"is older than the {bound}-day maximum age as of "
            f"{_utc_date(now).isoformat()} UTC -- treated as no reading"
        )
    return float(window.iloc[-1]), as_of


# =============================================================================
# 1. ABSTRACT DATA PROVIDER INTERFACE
# =============================================================================
class IDataProvider(ABC):
    """
    Abstract contract dictating data requirements for the quantitative engine.
    Allows easy swapping of data vendors (e.g., Yahoo, FMP, Bloomberg, Mock).
    """
    
    @abstractmethod
    def fetch_macro_raw(self) -> Dict[str, Any]:
        """Fetches raw macroeconomic indicators (e.g., FRED indicators)."""
        pass

    def fetch_macro_raw_snapshot(self) -> "MacroRawSnapshot":
        """``fetch_macro_raw()`` plus the fabricated keys and observation
        dates of that same read, as one ``MacroRawSnapshot``.

        Default for providers that only implement ``fetch_macro_raw()``: it
        reads the optional ``last_macro_raw_fabricated_keys`` /
        ``last_macro_raw_as_of`` attributes right after the call (empty when
        a provider has neither). ``DataEngine`` and ``MockDataEngine``
        override it so the snapshot never depends on those attributes.
        """
        values = self.fetch_macro_raw()
        fabricated = getattr(self, "last_macro_raw_fabricated_keys", frozenset())
        as_of = getattr(self, "last_macro_raw_as_of", None)
        return MacroRawSnapshot(
            values=values,
            fabricated_keys=frozenset(fabricated or ()),
            as_of=dict(as_of) if isinstance(as_of, dict) else {},
        )

    @abstractmethod
    def fetch_macro_history(self, observation_start: Optional[str] = None) -> pd.DataFrame:
        """Fetches historical macro series (at least VIXCLS, T10Y2Y; the real
        engine fetches ``FRED_MACRO_HISTORY_SERIES``) for regime models
        (e.g. regime/hmm_regime.py) that need an expanding-window time series rather
        than a single current snapshot. Consumers select columns by name.
        Returns an empty DataFrame (never fabricated defaults) when the
        underlying source is unavailable."""
        pass

    @abstractmethod
    def fetch_technical_raw(self, tickers: List[str]) -> Dict[str, pd.DataFrame]:
        """Fetches historical price series (OHLCV) for a group of assets."""
        pass

    @abstractmethod
    def fetch_fundamentals_raw(self, tickers: List[str]) -> Dict[str, Dict[str, Any]]:
        """Fetches fundamental data, income statements, and balance sheets."""
        pass

    @abstractmethod
    def fetch_options_chain(self, ticker: str, expiration: Optional[str] = None) -> Any:
        """Fetches option chain or options metadata for a ticker.
        If expiration is specified, returns an OptionChain-like object with .calls and .puts.
        If expiration is None, returns a list of expiration date strings.
        """
        pass


def live_data_configured() -> bool:
    """True when the pipeline should use the real ``DataEngine``.

    Real market/macro data needs a FRED key (``DataEngine`` refuses to build
    without one), so that is the switch. Until 2026-09 the switch was
    ``os.path.exists("credentials.json")`` -- the Google Sheets service-account
    file -- which tied the choice of real vs. mock data to an unrelated,
    being-retired integration: removing the Sheets file would silently put the
    daemon on ``MockDataEngine``'s fabricated data. Tests patch this function
    (see ``conftest.py::_force_mock_data_engine_in_tests``).
    """
    return bool(settings.FRED_API_KEY)


def is_synthetic_provider(engine: Any) -> bool:
    """True when ``engine`` serves synthetic (fabricated) market data.

    The one place that decides whether a cycle's data provider is synthetic.
    ``AsyncDataFetchStep`` calls it (through this module attribute, so tests
    can patch it) on the engine the cycle actually uses, whichever way that
    engine got there: picked keyless in the step, built by
    ``OrchestratorDaemon._build_data_engine`` (keyless OR after a FRED check
    failure), or injected by a caller. A synthetic cycle still computes but
    writes no durable or outward output (``pipeline/synthetic_gate.py``).

    Positive identification on purpose: only ``MockDataEngine`` (and its
    subclasses) count, so a test double such as a ``MagicMock`` engine stays
    "real", exactly as before. A future engine that fabricates data must be
    added here (``tests/test_synthetic_data_gate_keyless.py`` classifies every
    ``IDataProvider`` subclass). Never raises.
    """
    try:
        return isinstance(engine, MockDataEngine)
    except Exception:  # pragma: no cover - isinstance cannot realistically raise
        return False


# =============================================================================
# 2. OPERATIONAL YAHOO FINANCE & FRED ENGINE
# =============================================================================
# 2 years of daily bars (2 x 252 trading days): the window
# DataEngine.fetch_technical_raw() has always fetched (``period="2y"`` before
# it moved onto the provider layer), and settings.BARS_BACKFILL_DAYS's default.
_TECHNICAL_LOOKBACK_TRADING_DAYS = 504


def _dividends_for(provider: Any, symbol: str, info: Dict[str, Any]) -> pd.Series:
    """Dividend-per-share history for ``symbol`` with no direct vendor call.

    1. ``info["_dividends_series"]`` when the fundamentals dict carries one
       (FMP served it; an empty Series means FMP reported no dividends) --
       no request at all.
    2. Otherwise ``provider.get_dividends(symbol)`` (``CompositeProvider``:
       FMP first, yfinance only as its logged fallback), through the per-symbol
       TTL cache (:func:`_fetch_dividends_cached`).
    3. An empty float Series when neither yields a Series. The consumer reads
       an empty series as "growth not measured" (NaN), never as 0% growth.

    Never raises: a dividend-history failure must not dead-letter the
    symbol's fundamentals.
    """
    series = info.get("_dividends_series") if isinstance(info, dict) else None
    if isinstance(series, pd.Series):
        return series
    try:
        series = _fetch_dividends_cached(symbol, provider)
    except Exception as e:  # noqa: BLE001 - dividends are optional
        logger.debug(f"No dividend history for {symbol}: {e}")
        series = None
    if isinstance(series, pd.Series):
        return series
    return pd.Series(dtype='float64')


class DataEngine(IDataProvider):
    """
    Production-grade data ingestion engine powered by Yahoo Finance and FRED.
    """
    def __init__(self, fred_api_key: str):
        # Silence yfinance internal logs to keep console output pristine
        logging.getLogger('yfinance').setLevel(logging.CRITICAL)
        
        self.fred_key = fred_api_key
        if fred_api_key:
            try:
                self.fred = Fred(api_key=fred_api_key)
            except Exception as e:
                logger.warning(f"⚠️ FRED Initialization Failed: {e}")
                self.fred = None
        else:
            self.fred = None

        # Which keys of the most recent fetch_macro_raw() return value are
        # fabricated placeholders rather than real FRED/FMP readings -- see
        # fetch_macro_raw_detailed()'s docstring. Read by callers building a
        # MacroEconomicDTO (pipeline/advisory_inputs.py, pipeline/production_steps.py,
        # investyo_mcp_server.py) via
        # getattr(de, "last_macro_raw_fabricated_keys", frozenset()) right
        # after calling fetch_macro_raw(), so they can feed
        # macro_engine.macro_killswitch_data_unavailable(...,
        # fabricated_keys=...) instead of trusting key-presence alone
        # (CONSTRAINT #4/#6: a populated-but-fabricated key must never read
        # as real data for a safety-critical gate).
        self.last_macro_raw_fabricated_keys: FrozenSet[str] = frozenset()
        # Reporting-only: key -> ISO date of the observation each value of the
        # most recent fetch_macro_raw() came from (None for a fabricated
        # placeholder). FRED series are released with a lag (UNRATE monthly,
        # the others daily but a day or more behind), so the snapshot's own
        # as-of is not "now". Read by build_macro_dto -> the regime explainer.
        self.last_macro_raw_as_of: Dict[str, Optional[str]] = {}

    # The hardcoded emergency snapshot -- a known CONSTRAINT #4 violation kept
    # only as the LAST resort when neither FRED nor (if enabled) FMP can serve
    # real data, so a total macro-data outage never crashes the pipeline. Do
    # not "improve" these numbers here -- see settings.FMP_MACRO_ENABLED's
    # docstring and data/fmp_macro.py for the honest replacement path.
    _MACRO_HARDCODED_FALLBACK: Dict[str, float] = {
        'T10Y2Y': 0.5, 'BAMLH0A0HYM2': 3.5, 'UNRATE': 3.8, 'VIXCLS': 15.0,
    }

    def fetch_macro_raw(self) -> Dict[str, Any]:
        """
        Pulls macroeconomic indices from FRED (unchanged, still the primary,
        higher-quality unrevised-vintage source where it works).

        Thin, byte-identical delegate over fetch_macro_raw_snapshot() -- kept
        for every existing caller/test that only wants the plain dict. See
        fetch_macro_raw_detailed()'s docstring for the fabrication-tracking
        this method's callers may want (self.last_macro_raw_fabricated_keys
        is set as a side effect of this call too).
        """
        return self.fetch_macro_raw_snapshot().values

    def fetch_macro_raw_detailed(self) -> Tuple[Dict[str, Any], FrozenSet[str]]:
        """Same computation as fetch_macro_raw, but also reports which of the
        returned dict's keys hold a fabricated placeholder value rather than
        a real FRED/FMP reading.

        Callers that construct a MacroEconomicDTO (pipeline/advisory_inputs.py,
        pipeline/production_steps.py, investyo_mcp_server.py) need this
        second value because macro_engine.macro_killswitch_data_unavailable's
        plain key-presence check can't distinguish "a real reading" from "a
        substituted benign default" once that default is written into the
        same dict key -- CONSTRAINT #4 requires that distinction survive to
        the kill switch, not be silently discarded. Also sets
        self.last_macro_raw_fabricated_keys as a side effect, so a caller
        that only ever calls the plain fetch_macro_raw() (e.g. via
        asyncio.to_thread in a different function than the one that reads
        the result) can still recover this signal afterward via
        getattr(de, "last_macro_raw_fabricated_keys", frozenset()).

        Thin delegate over fetch_macro_raw_snapshot(), which also carries
        the observation dates and is the race-free way to read all three.
        """
        snapshot = self.fetch_macro_raw_snapshot()
        return snapshot.values, snapshot.fabricated_keys

    def fetch_macro_raw_snapshot(self) -> MacroRawSnapshot:
        """The current FRED macro snapshot with its fabricated keys and
        observation dates, all from this one read (see ``MacroRawSnapshot``).

        Each FRED series is read with ``fred_latest_observation``: the
        newest finite observation among the most recent
        ``FRED_SNAPSHOT_WINDOW``, dated by that observation, and no older
        than ``FRED_MAX_OBSERVATION_AGE_DAYS``. A series that errors, returns
        no finite observation, or only a stale one counts as a failed fetch
        of THAT series only (per-key degrade), never as a NaN or stale
        reading: the other series keep their real readings.

        When settings.FMP_MACRO_ENABLED is True (default False -- a complete
        no-op), a T10Y2Y or UNRATE that FRED could not serve falls back to
        data/fmp_macro.py's fetch_treasury_curve / fetch_unemployment_rate
        -- never VIXCLS or BAMLH0A0HYM2, which have no FMP Starter-plan
        equivalent and stay FRED-only-or-fabricated-constant exactly as
        before. A key neither source serves gets its
        ``_MACRO_HARDCODED_FALLBACK`` placeholder, is reported fabricated
        with as-of None, and is logged at WARNING (CONSTRAINT #4 known
        exception, last resort). A total FRED outage produces the same
        result it always has.

        Also sets ``self.last_macro_raw_fabricated_keys`` /
        ``self.last_macro_raw_as_of`` for callers that still read them.
        """
        snapshot = self._compute_macro_raw_snapshot()
        self.last_macro_raw_fabricated_keys = snapshot.fabricated_keys
        self.last_macro_raw_as_of = dict(snapshot.as_of)
        return snapshot

    def _compute_macro_raw_snapshot(self) -> MacroRawSnapshot:
        """The computation behind fetch_macro_raw_snapshot(); touches no
        instance state.

        Per-key degrade: each series is read on its own, so one series that
        errors, has no finite observation, or is stale costs only its own
        key. That key gets the FMP attempt (T10Y2Y / UNRATE, flag on only),
        else its ``_MACRO_HARDCODED_FALLBACK`` placeholder, reported
        fabricated with as-of None; every other key keeps its real reading.
        A total FRED outage therefore still produces exactly the old result:
        the full hardcoded dict (flag off) or FMP's T10Y2Y / UNRATE over it
        (flag on), with the same keys fabricated.
        """
        order = tuple(self._MACRO_HARDCODED_FALLBACK)  # T10Y2Y, OAS, UNRATE, VIX
        values: Dict[str, float] = {}
        as_of: Dict[str, Optional[str]] = {}
        if not self.fred:
            logger.warning("FRED API not initialized. Returning baseline defaults.")
        else:
            errors: List[str] = []
            for series_id in order:
                try:
                    # The NEWEST finite, current observation (2026-11-18: the
                    # old get_series(id, limit=1) read each series' first-ever
                    # row, since FRED sorts ascending by default). Bounded by
                    # settings.FRED_REQUEST_TIMEOUT_SECONDS inside the helper
                    # (fredapi has no per-call timeout; see _bounded_fred_timeout).
                    value, observed = fred_latest_observation(self.fred, series_id)
                except FredNoCurrentObservation as e:
                    # No finite, current observation: a failed fetch of this
                    # series only, never a NaN or stale value that reads as
                    # available.
                    logger.warning("%s.", e)
                    continue
                except Exception as e:
                    errors.append(f"{series_id}: {e}")
                    continue
                values[series_id], as_of[series_id] = float(value), observed
            if errors:
                logger.error("Error fetching economic data from FRED: " + "; ".join(errors))

        # FMP fallback for the keys FRED could not serve, T10Y2Y and UNRATE
        # only (VIXCLS / BAMLH0A0HYM2 have no FMP Starter-plan equivalent).
        # Flag off (the default): ZERO data/fmp_macro.py import and ZERO FMP
        # network activity, exactly as before.
        fred_missing = [k for k in order if k not in values]
        fmp_keys = [k for k in ('T10Y2Y', 'UNRATE') if k in fred_missing]
        fmp_attempted = bool(fmp_keys) and bool(getattr(settings, "FMP_MACRO_ENABLED", False))
        fmp_error: Optional[Exception] = None
        if fmp_attempted:
            try:
                from data.fmp_macro import fetch_treasury_curve, fetch_unemployment_rate

                to_date = datetime.now(timezone.utc).date()
                # A generous window: treasury rates are business-day-only and
                # UNRATE is a monthly release published with a real lag, so a
                # short window can legitimately return zero rows even when FMP
                # itself is healthy.
                from_date = to_date - timedelta(days=45)
                from_str, to_str = from_date.isoformat(), to_date.isoformat()
                fetchers = {'T10Y2Y': fetch_treasury_curve, 'UNRATE': fetch_unemployment_rate}
                for key in fmp_keys:
                    rows = fetchers[key](from_str, to_str)
                    if not rows:
                        continue
                    # The newest DATED row, held to the same staleness bound
                    # as a FRED read (FRED_MAX_OBSERVATION_AGE_DAYS): the
                    # 45-day window alone let a weeks-old T10Y2Y, or an
                    # undatable row, count as a current reading. A stale or
                    # undatable newest row leaves the key fabricated, so
                    # macro_killswitch_data_unavailable still fails closed.
                    observed, obs = None, None
                    for r in rows:  # ascending; ">=" keeps the last of a tie, as rows[-1] did
                        d = _iso_date_or_none(r.get('date'))
                        if d is not None and (observed is None or d >= observed):
                            observed, obs = d, r
                    if obs is None:
                        continue
                    if fred_observation_is_stale(key, observed):
                        logger.warning(
                            "FMP macro fallback: newest %s row (%s) is stale; not used.",
                            key, observed,
                        )
                        continue
                    value = float(obs['value'])
                    if not np.isfinite(value):
                        continue
                    values[key] = value
                    as_of[key] = observed
            except Exception as e:
                # fetch_treasury_curve / fetch_unemployment_rate never raise
                # (CONSTRAINT #6) -- this guards the import itself and any other
                # genuinely unexpected failure, so it never propagates.
                fmp_error = e

        fabricated = [k for k in order if k not in values]
        if fabricated:
            # The hardcoded emergency placeholder: a known CONSTRAINT #4
            # exception, kept only so a macro outage never crashes the cycle.
            # Every placeholder key is reported fabricated, so
            # macro_killswitch_data_unavailable fails closed on T10Y2Y /
            # BAMLH0A0HYM2 / VIXCLS.
            fmp_note = ""
            if fmp_attempted:
                unserved = [k for k in fmp_keys if k not in values]
                if unserved:
                    fmp_note = (
                        " Both FRED and the FMP macro fallback failed to serve "
                        + "/".join(unserved) + "."
                    )
                    if fmp_error:
                        fmp_note += f" FMP fallback error: {fmp_error}."
            logger.warning(
                "FRED could not serve a current reading of %s -- fetch_macro_raw "
                "is returning fabricated placeholder macro values for %s (known "
                "CONSTRAINT #4 exception, last resort).%s",
                "/".join(fred_missing), "/".join(fabricated), fmp_note,
            )
        result = {
            k: values[k] if k in values else self._MACRO_HARDCODED_FALLBACK[k]
            for k in order
        }
        return MacroRawSnapshot(
            values=result,
            fabricated_keys=frozenset(fabricated),
            as_of={k: (as_of.get(k) if k in values else None) for k in order},
        )

    def fetch_macro_history(self, observation_start: Optional[str] = None) -> pd.DataFrame:
        """
        Fetches full historical daily/monthly series for VIXCLS, T10Y2Y,
        BAMLH0A0HYM2 (HY OAS credit spread), BAA10Y (Moody's Seasoned Baa
        Corporate Bond Spread -- a continuous-since-1986 fallback for
        BAMLH0A0HYM2, which only starts 2023-08-08), UNRATE (unemployment
        rate, the Sahm Rule input), T10YIE (10-Year Breakeven Inflation
        Rate, market-implied inflation expectations), BAMLC0A0CM (ICE BofA
        US Corporate Index Option-Adjusted Spread -- investment-grade credit
        OAS, DAILY cadence, same family as BAMLH0A0HYM2 above but for
        investment-grade rather than high-yield issuers), and FEDFUNDS
        (Federal Funds Effective Rate -- MONTHLY average; FRED dates each
        observation the 1st of the month it summarizes but does not publish
        it until early the following month, so downstream consumers must
        lag it accordingly rather than treating it as same-day-available)
        from FRED, plus SAHMREALTIME (FRED's published real-time Sahm Rule
        indicator, MONTHLY; an optional column, see
        ``FRED_MACRO_HISTORY_OPTIONAL_SERIES``: its fetch failing leaves it
        out of the frame instead of emptying the frame; cached for
        ``execution/macro_snapshot.py``'s Sahm read). Used by
        regime/hmm_regime.py to fit/refit on an expanding window (VIXCLS/T10Y2Y only, plus T10YIE when
        settings.HMM_INFLATION_FEATURE_ENABLED is set) AND by
        scripts/refresh_validations.py's macro_regime_pit adapter, which
        needs the first six series to reconstruct
        dto_models.MacroEconomicDTO's market_regime/killSwitch classification
        at any historical date -- a single current-snapshot value
        (fetch_macro_raw) cannot do this. This method is also the source
        HistoricalStore.get_macro() tops up from, which is in turn what
        api/pilots_api.py's get_transformer_forecast endpoint reads
        BAMLC0A0CM/FEDFUNDS from for the transformer volatility
        forecaster's macro conditioning -- previously only 2 of that
        endpoint's 4 requested series (VIXCLS, T10Y2Y) were genuinely
        available here, so BAMLC0A0CM/FEDFUNDS always came back as empty
        Series; this closes that gap. Returns an empty DataFrame (never
        fabricated placeholder rows) if FRED is unavailable or the fetch
        fails.

        ``observation_start`` (``YYYY-MM-DD``, optional): ask FRED only for
        observations on or after that date (``get_series(..., observation_start=...)``)
        for EVERY series, so ``HistoricalStore.get_macro`` can top up just the tail it
        lacks (plus a revision overlap) instead of re-downloading the whole history on
        every refresh. One start for all series keeps the frame dense inside the
        window, so a store upsert never writes NaN over a stored real value for a date
        a series was not asked for. ``None`` (the default) is the full pull below.

        Deliberately FRED-only, unlike fetch_macro_raw() above (2026-07 FMP
        integration): without ``observation_start`` this method pulls the ENTIRE
        available history (self.fred.get_series('T10Y2Y') with no `limit`),
        which HistoricalStore.get_macro()'s top-up and
        regime/hmm_regime.py's expanding-window fit both depend on. FMP's
        /treasury-rates and /economic-indicators endpoints require an explicit
        from/to date range, so a clean FMP supplement here would need to pick
        an arbitrary backfill window rather than "everything FRED has" -- a
        real behavioral question this PR does not answer. Left as a documented
        follow-up rather than forced in; see data/fmp_macro.py for the
        two-series (T10Y2Y/UNRATE) snapshot-only supplement that IS wired, in
        fetch_macro_raw() above.
        """
        _EMPTY_COLUMNS = list(FRED_MACRO_HISTORY_SERIES)
        # Only an explicit start adds a kwarg, so a plain full pull calls
        # get_series(series_id) exactly as before.
        _kw = {"observation_start": observation_start} if observation_start else {}

        if not self.fred:
            logger.warning("FRED API not initialized. Cannot fetch macro history.")
            return pd.DataFrame(columns=_EMPTY_COLUMNS)

        try:
            # Bounded (2026-08), per-call: fredapi has no timeout of its own --
            # see _bounded_fred_timeout's docstring. One call per series in
            # FRED_MACRO_HISTORY_SERIES (9), so the worst case is 9x
            # settings.FRED_REQUEST_TIMEOUT_SECONDS, not a whole-function budget.
            with _bounded_fred_timeout(settings.FRED_REQUEST_TIMEOUT_SECONDS):
                series_list = [
                    self.fred.get_series(series_id, **_kw).rename(series_id)
                    for series_id in FRED_MACRO_HISTORY_SERIES
                    if series_id not in FRED_MACRO_HISTORY_OPTIONAL_SERIES
                ]
            # Optional series: each on its own, a failure leaves its column
            # out (see FRED_MACRO_HISTORY_OPTIONAL_SERIES), never the frame.
            for series_id in FRED_MACRO_HISTORY_SERIES:
                if series_id not in FRED_MACRO_HISTORY_OPTIONAL_SERIES:
                    continue
                try:
                    with _bounded_fred_timeout(settings.FRED_REQUEST_TIMEOUT_SECONDS):
                        series_list.append(self.fred.get_series(series_id, **_kw).rename(series_id))
                except Exception as opt_exc:
                    logger.warning(
                        "fetch_macro_history: optional series %s unavailable (%s); "
                        "leaving it out of the frame (cached rows kept)", series_id, opt_exc,
                    )
            history_df = pd.concat(series_list, axis=1)
            history_df.index = pd.to_datetime(history_df.index)
            return history_df.sort_index()
        except Exception as e:
            logger.error(f"Error fetching macro history from FRED: {e}")
            return pd.DataFrame(columns=_EMPTY_COLUMNS)

    def fetch_technical_raw(self, tickers: List[str], sink: Optional[Any] = None) -> Dict[str, pd.DataFrame]:
        """
        Fetches daily historical pricing (OHLCV) spanning the last 2 years
        (``_TECHNICAL_LOOKBACK_TRADING_DAYS`` = 504 trading days), in parallel
        across tickers (network I/O bound, so a thread pool collapses
        wall-clock time to roughly N/workers instead of N sequential
        round-trips). Each ticker's fetch is isolated in try/except so one bad
        symbol never aborts the batch (dead-letter resilience). Set
        settings.DATA_FETCH_MAX_CONCURRENCY=1 to force the sequential path.

        Every fetch goes through ``data.market_data.get_provider()
        .get_intraday_bars()`` -- the shared ``CompositeProvider``: FMP's
        dividend-adjusted EOD bars when ``MARKET_DATA_PROVIDER=fmp`` and
        ``FMP_BARS_ENABLED`` (the defaults), yfinance only as that chain's
        logged fallback (``FMP_FALLBACK_ENABLED``). Until 2026-11 this called
        ``yf.Ticker(symbol).history(period="2y")`` directly, bypassing FMP
        entirely. FMP's per-account rate limiter lives in
        ``data/fmp_client.py``, so this pool shares it with every other FMP
        consumer. Output contract: columns ``Open, High, Low, Close, Volume``
        and a tz-naive, ascending ``DatetimeIndex`` -- the same shape
        ``HistoricalStore.get_bars()`` returns on the cached path (the old
        direct yfinance frame carried a tz-aware index and extra
        ``Dividends``/``Stock Splits`` columns that nothing read).

        If the provider singleton itself cannot be constructed (e.g. an
        unknown ``MARKET_DATA_PROVIDER`` value), it degrades to a bare
        ``YFinanceProvider`` with an ERROR log rather than fetching nothing.

        ``sink`` (optional, ``data.partial_results.PartialResults``) receives
        each symbol the moment it completes (``mark_no_data`` for one that
        finished empty or failed), so a caller that times out waiting for the
        whole batch can still keep what finished
        (``settings.DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT``). Once the caller
        closes the sink no new symbol is started. Never changes the return
        value of a batch whose sink stays open.
        """
        from data.market_data import MarketDataError, YFinanceProvider, get_provider

        try:
            provider = get_provider()
        except Exception as e:  # noqa: BLE001 - degrade, never crash the cycle
            logger.error(
                f"Market-data provider unavailable ({e}); fetching technical series "
                f"through a bare YFinanceProvider instead."
            )
            provider = YFinanceProvider()

        def _fetch_one(symbol: str) -> tuple[str, Optional[pd.DataFrame]]:
            # The caller closed the sink: it gave up on this batch (timeout),
            # so don't start another request whose result nobody reads.
            if sink is not None and sink.closed:
                return symbol, None
            try:
                # Require historical lookback window to calculate 200-day rolling states & indicators
                df = provider.get_intraday_bars(
                    symbol, lookback_days=_TECHNICAL_LOOKBACK_TRADING_DAYS,
                )
                if df is not None and not df.empty:
                    logger.info(f"Retrieved technical time series for {symbol}")
                    if sink is not None:
                        sink.put(symbol, df)
                    return symbol, df
                logger.warning(f"No technical series found for {symbol}")
            except MarketDataError as e:
                logger.warning(f"No technical series found for {symbol}: {e}")
            except Exception as e:
                logger.error(f"Failed to fetch technical series for {symbol}: {e}")
            if sink is not None:
                sink.mark_no_data(symbol)
            return symbol, None

        workers = max(1, int(getattr(settings, "DATA_FETCH_MAX_CONCURRENCY", 8)))
        if workers == 1 or len(tickers) <= 1:
            pairs = [_fetch_one(symbol) for symbol in tickers]
        else:
            with ThreadPoolExecutor(max_workers=min(workers, len(tickers))) as pool:
                pairs = list(pool.map(_fetch_one, tickers))
        return {symbol: df for symbol, df in pairs if df is not None}

    def fetch_technical_raw_cached(self, tickers: List[str], sink: Optional[Any] = None) -> Dict[str, pd.DataFrame]:
        """
        Like ``fetch_technical_raw()``, but routes each ticker through
        ``data.historical_store.HistoricalStore.get_bars()`` when
        ``settings.HISTORICAL_STORE_ENABLED`` is True, so a symbol whose bars
        are already persisted only needs its delta ``(last_date, today]``
        fetched instead of a full 2-year yfinance re-pull every cycle. This
        closes the one remaining tech-bars call site
        (``main_orchestrator.py::fetch_all_data_async``) that bypassed
        ``HistoricalStore`` entirely, unlike ``pipeline/advisory_inputs.py``'s
        ``fetch_bars_for_universe()`` (ex-``main.py``) which already routes through it.

        Two paths return DIFFERENT shapes, on purpose:

        * ``settings.HISTORICAL_STORE_ENABLED`` False -- exactly
          ``fetch_technical_raw()``: ``yf.Ticker(symbol).history(period="2y")``
          (~502 rows, a tz-aware index, plus yfinance's extra Dividends /
          Stock Splits columns). This intentionally reproduces the pre-store
          behavior and is not normalized.
        * Store path (the default) -- ``HistoricalStore.get_bars_bulk()``: the
          trailing ``data.bars_window.serving_lookback_days()`` CALENDAR days
          (``settings.BARS_BACKFILL_DAYS``, never below 450; ~349 rows for 504)
          as Open/High/Low/Close/Volume with a tz-naive ``DatetimeIndex``.

        A catastrophic ``HistoricalStore``/provider construction or import
        failure falls back to ``fetch_technical_raw()`` but then normalizes
        each frame to the store path's contract -- tz-naive index, rows at or
        after the same calendar cutoff ``HistoricalStore._read_from_db`` uses
        -- so a scoring-parity-sensitive caller sees the same window whichever
        path served it (the frames kept in ``sink`` are the normalized ones).
        The fallback's frames still carry yfinance's extra columns. Never
        modifies ``fetch_technical_raw()`` itself.

        Delegates the actual per-symbol concurrency to
        ``HistoricalStore.get_bars_bulk()``, which already isolates each
        symbol's failure (dead-letter resilience) internally -- so this
        outer ``try/except`` now only ever triggers on a genuinely
        catastrophic failure (e.g. the whole DB unavailable), never on one
        bad symbol.

        ``sink`` (optional, ``data.partial_results.PartialResults``) receives
        each symbol the moment it completes (``mark_no_data`` for one that
        finished empty or failed), so a caller that times out waiting for the
        whole batch can still keep what finished
        (``settings.DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT``). Once the caller
        closes the sink no new symbol is started. Never changes the return
        value of a batch whose sink stays open.
        """
        if not getattr(settings, "HISTORICAL_STORE_ENABLED", True):
            return self.fetch_technical_raw(tickers, sink=sink)

        try:
            from data.historical_store import HistoricalStore
            from data.market_data import get_provider

            _store = HistoricalStore()
            _provider = get_provider()

            # BARS_BACKFILL_DAYS, never below the 450-day floor that keeps the
            # 275-bar cross-sectional momentum clear (data/bars_window.py).
            from data.bars_window import serving_lookback_days

            lookback_days = serving_lookback_days()
            bulk_map = _store.get_bars_bulk(
                tickers, lookback_days=lookback_days, provider=_provider, sink=sink,
            )
            out = {sym: df for sym, df in bulk_map.items() if df is not None and not df.empty}
            # Tag store-served frames so ForecastTracker may reuse them in
            # place of its own HistoricalStore read (never the fallback below).
            try:
                from forecasting.forecast_tracker import CYCLE_BARS_FROM_STORE_ATTR
                for _df in out.values():
                    _df.attrs[CYCLE_BARS_FROM_STORE_ATTR] = True
            except Exception as _tag_exc:  # noqa: BLE001 - tagging is optional
                logger.debug("cycle-bars tag skipped: %s", _tag_exc)
            return out
        except Exception as e:
            logger.error(f"Failed to fetch bulk cached technical series: {e}")
            return _fetch_technical_raw_in_store_window(self, tickers, sink)

    def fetch_fundamentals_raw(self, tickers: List[str], sink: Optional[Any] = None) -> Dict[str, Dict[str, Any]]:
        """
        Fetches equity fundamentals through the shared
        ``data.market_data.CompositeProvider`` singleton (Yahoo
        statement-derived engine, primary — see ``data/yahoo_fundamentals.py``)
        in parallel across tickers, network I/O bound, same rationale as
        fetch_technical_raw. The bounded worker count is also the de-facto
        rate limit, replacing the old serial sleep(0.1)-every-5-tickers
        throttle (which only made sense when fetches ran one at a time). Each
        ticker is isolated in try/except (dead-letter resilience). Set
        settings.DATA_FETCH_MAX_CONCURRENCY=1 to force the original sequential
        path.

        This used to call ``yf.Ticker(symbol).info`` directly, bypassing
        CompositeProvider entirely — the one remaining fundamentals path in
        the codebase that violated the "all fundamentals fetches go through
        CompositeProvider" convention (see CLAUDE.md). Routing through the
        singleton here means the multifactor signal's raw inputs
        (book_to_market, earnings_yield, quality_factor_score, debt_to_equity
        — computed downstream in processing_engine.calculate_fundamental_metrics)
        finally reflect the statement-derived engine instead of stale raw
        yfinance .info data. The provider's ``dividendYield`` is already
        correctly scaled (a fraction) by whichever backend is active
        internally — do NOT re-normalize it here.

        Dividend history (the ``dividends`` key, read by
        ``FundamentalDataDTO._calculate_dividend_growth_rate``) comes from the
        FMP fundamentals payload itself (``info["_dividends_series"]``, built
        by ``data.fmp_fundamentals.map_fundamentals`` from the ``/dividends``
        call ``FMPProvider.get_fundamentals`` already makes), so a symbol FMP
        served costs no extra request. Only when the fundamentals came from a
        fallback (no ``_dividends_series``) is ``CompositeProvider
        .get_dividends`` asked (FMP first, yfinance as its logged fallback).
        Until 2026-11 this called ``yf.Ticker(symbol).dividends`` directly
        for every ticker every cycle -- the main reason Yahoo rate-limited the
        platform. See ``_dividends_for``.

        ``sink`` (optional, ``data.partial_results.PartialResults``) receives
        each symbol the moment it completes (``mark_no_data`` for one that
        finished empty or failed), so a caller that times out waiting for the
        whole batch can still keep what finished
        (``settings.DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT``). Once the caller
        closes the sink no new symbol is started. Never changes the return
        value of a batch whose sink stays open.

        A symbol whose provider returned an empty ``info`` (every source
        failed) is reported to the sink via ``mark_no_data`` -- never ``put``
        -- but is still included in the returned dict, as before.

        Dividend history the fundamentals did not carry comes from
        ``_fetch_dividends_cached()`` (a per-symbol TTL cache around the
        provider's ``get_dividends``): a fallback dividend fetch can download
        the symbol's whole daily price history, so it must not run per cycle.
        """
        from data.market_data import get_provider

        provider = get_provider()
        total = len(tickers)

        def _fetch_one(indexed_symbol: tuple[int, str]) -> tuple[str, Optional[Dict[str, Any]]]:
            idx, symbol = indexed_symbol
            # The caller closed the sink: it gave up on this batch (timeout).
            if sink is not None and sink.closed:
                return symbol, None
            try:
                info = provider.get_fundamentals(symbol) or {}
                dividends = _dividends_for(provider, symbol, info)
                ticker_data = {'info': info, 'dividends': dividends}
                if not info:
                    # CompositeProvider.get_fundamentals() never raises: it
                    # returns {} when every source failed. That is "no data",
                    # not a completed fetch -- recording it with put() let a
                    # timed-out batch's salvage count an outage's empty
                    # entries toward DATA_FETCH_PARTIAL_MIN_COVERAGE. The entry
                    # is still returned so a complete batch's downstream
                    # decisions are unchanged.
                    logger.warning(
                        f"No fundamentals from any source for {symbol} "
                        f"({idx}/{total}); recording as no-data"
                    )
                    if sink is not None:
                        sink.mark_no_data(symbol)
                    return symbol, ticker_data
                logger.info(f"Fund data fetched: {idx}/{total} - {symbol}")
                if sink is not None:
                    sink.put(symbol, ticker_data)
                return symbol, ticker_data
            except Exception as e:
                logger.warning(f"Failed fundamental parsing for {symbol}: {e}")
            if sink is not None:
                sink.mark_no_data(symbol)
            return symbol, None

        workers = max(1, int(getattr(settings, "DATA_FETCH_MAX_CONCURRENCY", 8)))
        indexed = list(enumerate(tickers, 1))
        if workers == 1 or len(tickers) <= 1:
            pairs = [_fetch_one(item) for item in indexed]
        else:
            with ThreadPoolExecutor(max_workers=min(workers, len(tickers))) as pool:
                pairs = list(pool.map(_fetch_one, indexed))
        return {symbol: data for symbol, data in pairs if data is not None}

    def fetch_options_chain(self, ticker: str, expiration: Optional[str] = None) -> Any:
        """
        Fetches yfinance option chain or expirations list.
        """
        import yfinance as yf  # lazy: ~150 ms, and this is the only direct yfinance use here
        try:
            t = yf.Ticker(ticker)
            if expiration is None:
                return list(t.options)
            else:
                return t.option_chain(expiration)
        except Exception as e:
            logger.error(f"Failed to fetch options chain for {ticker} (exp={expiration}): {e}")
            if expiration is None:
                return []
            return None


# -----------------------------------------------------------------------------
# DataEngine helpers: dividends TTL cache + store-window fallback normalizer
# -----------------------------------------------------------------------------
from threading import Lock as _ThreadLock  # noqa: E402  (helper region; keeps the top import block untouched)

# A dividend-history fetch the fundamentals did not already carry (the provider's
# ``get_dividends``: FMP first; its yfinance fallback downloads the symbol's
# ENTIRE daily price history each time) runs outside the 6 h fundamentals cache. The only consumer is
# FundamentalDataDTO.from_raw_dict (display-only dividend-growth columns), so the
# Series is cached per symbol with the fundamentals TTLs. Same data, same period.
_DIVIDENDS_CACHE: Dict[str, Tuple[float, pd.Series]] = {}  # key -> (expires_at, Series)
_DIVIDENDS_CACHE_LOCK = _ThreadLock()
_DIVIDENDS_CACHE_PURGE_THRESHOLD = 1024


def _dividends_clock() -> float:
    """Monotonic seconds for the dividends cache (a seam tests replace)."""
    import time

    return time.monotonic()


def reset_dividends_cache() -> None:
    """Drop every cached dividends Series (tests; also safe to call at runtime)."""
    with _DIVIDENDS_CACHE_LOCK:
        _DIVIDENDS_CACHE.clear()


def _raw_dividends(symbol: str, provider: Any = None) -> Any:
    """One uncached dividend-history fetch through the market-data provider
    (``CompositeProvider``: FMP first, yfinance only as its logged fallback;
    ``get_provider()`` when no provider is passed). The fetch seam
    :func:`_fetch_dividends_cached` wraps -- feature code never calls
    ``yfinance`` directly (``tests/test_no_direct_yfinance_in_feature_code.py``)."""
    if provider is None:
        from data.market_data import get_provider
        provider = get_provider()
    return provider.get_dividends(symbol)


def _fetch_dividends_cached(symbol: str, provider: Any = None) -> pd.Series:
    """The symbol's dividend history, cached per upper-cased symbol.

    TTL is ``settings.FUNDAMENTALS_CACHE_TTL_SECONDS`` for a non-empty Series and
    ``settings.FUNDAMENTALS_NEG_CACHE_TTL_SECONDS`` for an empty one or a failed
    fetch (a failure is an empty Series, exactly as before the cache existed, so
    a briefly-down source is retried sooner than a real payer's history).
    A cache hit returns a copy, and the stored Series is its own copy, so a
    consumer mutating what it was handed can never poison the cache. The lock
    guards only the dict -- the network call runs outside it. A value that is not
    a ``pd.Series`` is passed through untouched and never cached.
    """
    key = str(symbol).upper()
    now = _dividends_clock()
    with _DIVIDENDS_CACHE_LOCK:
        hit = _DIVIDENDS_CACHE.get(key)
        if hit is not None:
            if hit[0] > now:
                return hit[1].copy()
            del _DIVIDENDS_CACHE[key]

    try:
        dividends = _raw_dividends(symbol, provider)
    except Exception as e:
        logger.debug(f"No dividend history for {symbol}: {e}")
        dividends = pd.Series(dtype='float64')

    if isinstance(dividends, pd.Series):
        ttl = float(
            (settings.FUNDAMENTALS_NEG_CACHE_TTL_SECONDS if dividends.empty
             else settings.FUNDAMENTALS_CACHE_TTL_SECONDS) or 0
        )
        if ttl > 0:
            with _DIVIDENDS_CACHE_LOCK:
                if len(_DIVIDENDS_CACHE) >= _DIVIDENDS_CACHE_PURGE_THRESHOLD:
                    for stale in [k for k, (exp, _) in _DIVIDENDS_CACHE.items() if exp <= now]:
                        del _DIVIDENDS_CACHE[stale]
                _DIVIDENDS_CACHE[key] = (now + ttl, dividends.copy())
    return dividends


def _store_window_cutoff(lookback_days: int) -> pd.Timestamp:
    """The calendar cutoff ``HistoricalStore._read_from_db`` applies (``date >= cutoff``)."""
    return pd.Timestamp(
        (pd.Timestamp.now(tz=None) - pd.Timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    )


def _to_store_window(df: pd.DataFrame, cutoff: pd.Timestamp) -> pd.DataFrame:
    """A tz-naive copy of ``df`` holding only rows dated on/after ``cutoff``."""
    if getattr(df.index, "tz", None) is not None:
        df = df.tz_localize(None)
    return df.loc[df.index >= cutoff]


class _StoreWindowSink:
    """Sink adapter for ``fetch_technical_raw`` that normalizes each frame to the
    store window before it is recorded, so the frames kept in the caller's sink
    and the frames returned to the caller are the very same objects.

    ``fetch_technical_raw`` only touches ``closed``, ``put`` and ``mark_no_data``.
    ``inner`` may be None (no caller sink). A frame that is empty after trimming,
    or that cannot be normalized, is recorded as no-data rather than kept.
    """

    def __init__(self, inner: Optional[Any], cutoff: pd.Timestamp) -> None:
        self._inner = inner
        self._cutoff = cutoff
        self._lock = _ThreadLock()
        self.frames: Dict[str, pd.DataFrame] = {}

    @property
    def closed(self) -> bool:
        return bool(self._inner is not None and self._inner.closed)

    def put(self, symbol: str, df: Optional[pd.DataFrame]) -> None:
        if df is None:
            return
        try:
            windowed = _to_store_window(df, self._cutoff)
        except Exception as e:
            logger.warning(f"Could not normalize fallback bars for {symbol}: {e}")
            windowed = None
        if windowed is None or windowed.empty:
            self.mark_no_data(symbol)
            return
        with self._lock:
            self.frames[symbol] = windowed
        if self._inner is not None:
            self._inner.put(symbol, windowed)

    def mark_no_data(self, symbol: str) -> None:
        if self._inner is not None:
            self._inner.mark_no_data(symbol)


def _fetch_technical_raw_in_store_window(
    engine: "DataEngine", tickers: List[str], sink: Optional[Any]
) -> Dict[str, pd.DataFrame]:
    """``engine.fetch_technical_raw`` whose frames honour the store path's contract.

    Used only by ``fetch_technical_raw_cached``'s catastrophic-failure fallback:
    tz-naive index and the trailing ``serving_lookback_days()`` CALENDAR days, the
    same cutoff ``HistoricalStore._read_from_db`` applies. Result order follows
    ``tickers``.
    """
    from data.bars_window import serving_lookback_days

    lookback_days = serving_lookback_days()
    adapter = _StoreWindowSink(sink, _store_window_cutoff(lookback_days))
    raw = engine.fetch_technical_raw(tickers, sink=adapter)
    return {sym: adapter.frames[sym] for sym in raw if sym in adapter.frames}


# =============================================================================
# 3. HIGH-FIDELITY MOCK DATA ENGINE (DETERMINISTIC UNIT TESTING)
# =============================================================================
class MockDataEngine(IDataProvider):
    """
    Deterministic data engine used to isolate math calculations from external networks.
    """
    def __init__(self, preset_prices: Optional[List[float]] = None, 
                 preset_macro: Optional[Dict[str, float]] = None,
                 preset_fund: Optional[Dict[str, Any]] = None):
        self.preset_prices = preset_prices if preset_prices is not None else [10.0] * 30
        self.preset_macro = preset_macro if preset_macro is not None else {
            'T10Y2Y': 0.5,
            'BAMLH0A0HYM2': 3.5,
            'UNRATE': 4.0
        }
        self.preset_fund = preset_fund if preset_fund is not None else {
            'AAPL': {
                'info': {
                    'shortName': 'Mock Apple Corp',
                    'sector': 'Technology',
                    'trailingPE': 28.5,
                    'priceToBook': 15.2,
                    'bookValue': 12.50,
                    'trailingEps': 6.20,
                    'dividendYield': 0.005,
                    'payoutRatio': 0.15
                }
            }
        }
        # Mirrors DataEngine's interface (getattr(de, "last_macro_raw_fabricated_keys",
        # frozenset()) is used defensively by callers) -- always empty since
        # preset_macro is an explicit test fixture, never a live-data outage
        # fallback, so it's never "fabricated" in the CONSTRAINT #4 sense.
        self.last_macro_raw_fabricated_keys: FrozenSet[str] = frozenset()
        # Fixture data has no observation dates: nothing to report.
        self.last_macro_raw_as_of: Dict[str, Optional[str]] = {}

    def fetch_macro_raw(self) -> Dict[str, Any]:
        return self.preset_macro

    def fetch_macro_raw_snapshot(self) -> MacroRawSnapshot:
        """``fetch_macro_raw()``'s fixture dict, with nothing fabricated and no
        observation dates (see the attributes set in ``__init__``). Goes
        through ``self.fetch_macro_raw()`` so a test that patches that method
        on an instance still controls the snapshot."""
        return MacroRawSnapshot(values=self.fetch_macro_raw(), fabricated_keys=frozenset(), as_of={})

    def fetch_macro_history(self, observation_start: Optional[str] = None) -> pd.DataFrame:
        """Deterministic synthetic VIXCLS/T10Y2Y history for tests -- long enough
        (500 trading days) for HMM fitting without requiring network access."""
        rng = np.random.RandomState(42)
        n = 500
        dates = pd.date_range(end=datetime.now(), periods=n, freq='B')
        vix = pd.Series(15.0 + rng.normal(0, 3.0, n).cumsum() * 0.05, index=dates).clip(lower=9.0)
        yield_curve = pd.Series(0.5 + rng.normal(0, 0.05, n).cumsum() * 0.02, index=dates)
        return pd.DataFrame({'VIXCLS': vix, 'T10Y2Y': yield_curve})

    def fetch_technical_raw(self, tickers: List[str]) -> Dict[str, pd.DataFrame]:
        # Synthesize a highly standardized Pandas DataFrame tracking pricing days
        results = {}
        for ticker in tickers:
            dates = pd.date_range(end=datetime.now(), periods=len(self.preset_prices))
            df = pd.DataFrame({
                'Open': self.preset_prices,
                'High': [p * 1.02 for p in self.preset_prices],
                'Low': [p * 0.98 for p in self.preset_prices],
                'Close': self.preset_prices,
                'Volume': [1000000] * len(self.preset_prices)
            }, index=dates)
            results[ticker] = df
        return results

    def fetch_technical_raw_cached(self, tickers: List[str]) -> Dict[str, pd.DataFrame]:
        """
        Deterministic-test alias for ``fetch_technical_raw()``. MockDataEngine
        has no real per-ticker network fetch to cache against a DB -- its
        bars are synthesized fresh from ``datetime.now()`` on every call, so
        there is nothing to incrementally "top up" and no HistoricalStore
        involvement makes sense here. Exists purely so callers that
        unconditionally call ``fetch_technical_raw_cached()``
        (``main_orchestrator.py``'s ``fetch_all_data_async``) work identically
        whether ``de`` is a real ``DataEngine`` or this engine. The fallback to
        a fresh ``MockDataEngine()`` (no FRED key, or the price fetch came back
        empty) lives in ``pipeline/production_steps.py::AsyncDataFetchStep``
        and ``desktop/daemon_runtime.py::_build_data_engine``, not in
        ``fetch_all_data_async``.
        """
        return self.fetch_technical_raw(tickers)

    def fetch_fundamentals_raw(self, tickers: List[str]) -> Dict[str, Dict[str, Any]]:
        results = {}
        for ticker in tickers:
            results[ticker] = self.preset_fund.get(ticker, {
                'info': {
                    'shortName': f'Mock {ticker} Corp',
                    'sector': 'Technology',
                    'trailingPE': 15.0,
                    'priceToBook': 1.5,
                    'bookValue': 10.0,
                    'trailingEps': 2.0,
                    'dividendYield': 0.02,
                    'payoutRatio': 0.30
                }
            })
        return results

    def fetch_options_chain(self, ticker: str, expiration: Optional[str] = None) -> Any:
        """
        Deterministic mock options chain generator.
        """
        today = datetime.now()
        # Front month (15 days out) and second month (45 days out)
        exp1 = (today + timedelta(days=15)).strftime("%Y-%m-%d")
        exp2 = (today + timedelta(days=45)).strftime("%Y-%m-%d")
        
        if expiration is None:
            return [exp1, exp2]
        
        # Get spot price
        spot = 100.0
        try:
            tech = self.fetch_technical_raw([ticker])
            if ticker in tech and not tech[ticker].empty:
                spot = float(tech[ticker]['Close'].iloc[-1])
        except Exception:
            pass

        # Generate strikes around spot
        strikes = [round(spot * factor * 2) / 2 for factor in [0.8, 0.85, 0.9, 0.95, 1.0, 1.05, 1.1, 1.15, 1.2]]
        
        calls_data = []
        puts_data = []
        
        for k in strikes:
            # Deterministic IV smile
            iv = 0.25 + 0.15 * ((k - spot) / spot) ** 2
            # Add small difference for front vs second month to test interpolation
            if expiration == exp2:
                iv += 0.05
            
            # Simple call/put pricing
            calls_data.append({
                'strike': float(k),
                'impliedVolatility': float(iv),
                'lastPrice': max(0.1, spot - k),
                'bid': max(0.05, spot - k - 0.05),
                'ask': max(0.15, spot - k + 0.05)
            })
            puts_data.append({
                'strike': float(k),
                'impliedVolatility': float(iv),
                'lastPrice': max(0.1, k - spot),
                'bid': max(0.05, k - spot - 0.05),
                'ask': max(0.15, k - spot + 0.05)
            })
            
        class MockOptionChain:
            def __init__(self, c, p):
                self.calls = pd.DataFrame(c)
                self.puts = pd.DataFrame(p)
                
        return MockOptionChain(calls_data, puts_data)

