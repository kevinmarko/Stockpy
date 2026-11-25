"""
data/portfolio_sync.py
======================
Task 1.4 — Portfolio & Watchlist Synchronization Engine.

Single-purpose module that takes the **union** of (a) every active Robinhood
holding and (b) every plain-text watchlist file, and reconciles it against the platform's market-data feeds
(``data.market_data`` → FMP/yfinance quotes/bars + Yahoo/FMP fundamentals).

Why this exists
---------------
Without an explicit reconciliation pass the pipeline silently drops idiosyncratic
positions held in the brokerage account but absent from market-data coverage,
producing dashboards that mis-state total equity (the holding is invisible) or
recommend cash-out on a symbol the operator deliberately holds.  Task 1.4 makes
that situation **explicit**: every symbol from the operator's portfolio surfaces
in a structured ``SyncReport`` with a typed coverage status; coverage gaps are
logged once (non-blocking) and excluded from price-dependent metrics while
remaining present in the equity view.

Public API
----------
- :class:`CoverageStatus` — enum of per-symbol classifications:
    * ``FULL``           — quote + bars + fundamentals all reachable.
    * ``EQUITY_ONLY``    — held in Robinhood but no quote/bar from the active
                            market-data provider (e.g. delisted, OTC, foreign).
    * ``QUOTES_ONLY``    — quote/bars reachable but fundamentals empty.
    * ``UNCOVERED``      — neither quote nor fundamentals reachable.
    * ``UNKNOWN``        — probe was skipped (offline mode, etc.).

- :class:`SymbolStatus` — frozen dataclass: symbol, coverage status, "held"
    flag, watchlist memberships, cost-basis delta (current_price − avg_cost),
    market value, forecast availability flag, and a short diagnostic string.

- :class:`SyncReport` — frozen dataclass with ``positions``, ``watchlists``
    ``symbols`` (dict[str, SymbolStatus]), ``generated_at`` UTC timestamp, and
    a ``to_dict()`` round-trip for JSON cache persistence.

- :func:`build_sync_report(snapshot, *, watchlist_files=None,
  forecast_symbols=None, probe_market=True)` — compose a complete report.
  Market probing is delegated to ``data.market_data.get_provider()`` and is
  wrapped per-symbol so one bad symbol never aborts the run.

- :func:`async_sync_now(...)` — async wrapper around ``build_sync_report`` that
  also persists the resulting universe to ``DEFAULT_TICKERS`` via
  :mod:`shared.env_io` so the operator's GUI choice survives the next launch.

CONSTRAINTS honoured
--------------------
* No new dependencies — FMP / yfinance via the existing
  ``data.market_data`` layer; no new vendors.
* No fabricated metrics — when a quote / bar / fundamental fetch fails the
  symbol is marked ``UNCOVERED`` / ``EQUITY_ONLY`` and a NaN is propagated
  rather than a synthetic placeholder.
* No bare ``except Exception: return 0.0`` — every catch logs context and
  records the exception's message into the symbol's diagnostic field.
* Source-of-truth separation (CONSTRAINT #4): Robinhood is the source of truth
  for holdings & cost basis; market data is the source of truth for prices.
  Cost-basis deltas combine the two but never overwrite either.

Robinhood "Lists" are not read. The old ``client`` argument folded them in
through ``data.robinhood_client``, but nothing in production ever passed a
client, and that module's login only worked inside the isolated login worker.
The module was removed in 2026-11; the plain-text watchlist helpers it held
(``_sanitize_tickers``, ``_file_tickers``, ``_watchlist_files_from_env``) live
here now.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from settings import settings

# Worker threads for build_sync_report's per-symbol coverage probes.
_SYNC_PROBE_WORKERS = 8

logger = logging.getLogger(__name__)

# Cache for the most recent SyncReport — readable by the GUI Live Inventory
# panel after the orchestrator has run, so a panel render does not need to
# block on a fresh probe.  Atomic write-then-rename, same convention as
# data/robinhood_portfolio.py's account cache.  Lives under
# settings.LOCAL_DATA_ROOT, shared across every git worktree on this machine
# (see docs/architecture/data-layer.md).
_CACHE_PATH: Path = settings.LOCAL_DATA_ROOT / "robinhood_cache" / "sync_report.json"

# Synthetic watchlist key for universe-retention symbols (settings.
# CLOSED_POSITION_RETENTION_DAYS) — symbols whose most recent real Robinhood
# SELL fill is within the retention window, injected the same way a
# `file:<name>` watchlist is. MUST be excluded from what async_sync_now()
# persists to DEFAULT_TICKERS (see that function) — DEFAULT_TICKERS never
# expires, so persisting a retained symbol there would silently convert a
# bounded retention window into forever.
CLOSED_RECENT_LIST_KEY = "closed:recent"


# ---------------------------------------------------------------------------
# Plain-text watchlist helpers (moved from data/robinhood_client.py, 2026-11)
# ---------------------------------------------------------------------------


def _sanitize_tickers(raw: Iterable[object]) -> List[str]:
    """Uppercase, strip, dedupe, sort an iterable of ticker-like values.

    Non-string entries and ``#``-prefixed entries are dropped. Order is
    deterministic (sorted) so callers can diff runs.
    """
    out: set = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        sym = item.strip().upper()
        if sym and not sym.startswith("#"):
            out.add(sym)
    return sorted(out)


def _file_tickers(path: Path) -> List[str]:
    """Read tickers from a plain-text file (one per line, '#' = comment).

    A missing or unreadable file yields ``[]`` (logged), never an exception.
    """
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read watchlist file %s: %s", path, exc)
        return []
    return _sanitize_tickers(lines)


def _watchlist_files_from_env() -> List[Path]:
    """Parse ``settings.SYNC_WATCHLIST_FILES`` (colon-separated) into Paths.

    Read via the ``settings`` singleton, not ``os.environ``: pydantic-settings
    loads ``.env`` into Settings only. Missing files are not validated here.
    """
    raw = (settings.SYNC_WATCHLIST_FILES or "").strip()
    if not raw:
        return []
    return [Path(p.strip()).expanduser() for p in raw.split(":") if p.strip()]


# ---------------------------------------------------------------------------
# Enums + frozen dataclasses
# ---------------------------------------------------------------------------


class CoverageStatus(str, Enum):
    """Per-symbol cross-source reconciliation outcome.

    Subclassing ``str`` makes the enum JSON-serialisable without a custom
    encoder — ``json.dumps`` will emit the literal string value.
    """

    FULL = "full"               # quote + bars + fundamentals, quote fresh
    STALE = "stale"             # quote + bars + fundamentals, but quote is STALE
    QUOTES_ONLY = "quotes_only"  # quote + bars but no fundamentals
    EQUITY_ONLY = "equity_only"  # held in Robinhood but no quote/bar
    UNCOVERED = "uncovered"     # neither quote nor fundamentals
    UNKNOWN = "unknown"         # probe was skipped (e.g. offline mode)


@dataclass(frozen=True)
class SymbolStatus:
    """Immutable per-symbol sync-report row.

    ``cost_basis_delta`` is signed: positive = unrealized gain per share,
    negative = unrealized loss per share.  ``float('nan')`` when either side
    of the subtraction is unknown (no holding OR no live quote) — never a
    synthetic zero, per CONSTRAINT #4.
    """

    symbol: str
    coverage: CoverageStatus
    held: bool
    quantity: float                          # 0.0 when not held; NaN when held with an unknown share count
    avg_cost: float                          # NaN when not held
    current_price: float                     # NaN when no quote
    cost_basis_delta_per_share: float        # current_price - avg_cost (signed)
    market_value: float                      # quantity * current_price (NaN if either side NaN)
    is_stale_quote: bool                     # surfaced from MarketDataProvider.Quote.is_stale
    quote_source: str                        # "fmp"/"yfinance"/"" when no quote
    has_fundamentals: bool
    forecast_available: bool                 # True when a Forecast_30 (or analogous) value exists
    watchlists: tuple[str, ...]              # names of RH lists containing this symbol
    diagnostic: str                          # short non-blocking error / annotation

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "coverage": self.coverage.value,
            "held": self.held,
            "quantity": self.quantity,
            "avg_cost": self.avg_cost,
            "current_price": self.current_price,
            "cost_basis_delta_per_share": self.cost_basis_delta_per_share,
            "market_value": self.market_value,
            "is_stale_quote": self.is_stale_quote,
            "quote_source": self.quote_source,
            "has_fundamentals": self.has_fundamentals,
            "forecast_available": self.forecast_available,
            "watchlists": list(self.watchlists),
            "diagnostic": self.diagnostic,
        }


@dataclass(frozen=True)
class SyncReport:
    """Composite output of one reconciliation pass.

    ``symbols`` is the dict keyed by ticker; ``positions`` and ``watchlists``
    are kept on the report so the GUI can compute additional cuts (held-only,
    watchlist-only, by-list) without re-probing the broker.
    """

    generated_at: datetime
    positions: tuple[str, ...]
    watchlists: Mapping[str, tuple[str, ...]]
    symbols: Mapping[str, SymbolStatus]
    provider_source: str
    fundamentals_source: str

    # ---- summary properties (cheap derived metrics for the GUI) ----

    @property
    def n_full(self) -> int:
        return sum(1 for s in self.symbols.values() if s.coverage is CoverageStatus.FULL)

    @property
    def n_stale(self) -> int:
        """Count of symbols with otherwise-full coverage but a stale quote."""
        return sum(1 for s in self.symbols.values() if s.coverage is CoverageStatus.STALE)

    @property
    def n_equity_only(self) -> int:
        return sum(1 for s in self.symbols.values() if s.coverage is CoverageStatus.EQUITY_ONLY)

    @property
    def n_uncovered(self) -> int:
        return sum(1 for s in self.symbols.values() if s.coverage is CoverageStatus.UNCOVERED)

    @property
    def n_total(self) -> int:
        return len(self.symbols)

    def held_total_equity(self) -> float:
        """Sum of market_value across all held symbols (NaN-safe).

        Held positions whose live price is unknown contribute their cost basis
        (``quantity * avg_cost``) so the equity view remains accurate at
        cost — never fabricates a current-price proxy.
        """
        total = 0.0
        for s in self.symbols.values():
            if not s.held:
                continue
            if _isfinite(s.market_value):
                total += s.market_value
            elif _isfinite(s.avg_cost) and _isfinite(s.quantity):
                # An unknown share count (NaN) has no cost basis either.
                total += s.quantity * s.avg_cost
        return total

    # ---- serialization ----

    def to_dict(self) -> Dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "positions": list(self.positions),
            "watchlists": {k: list(v) for k, v in self.watchlists.items()},
            "symbols": {k: v.to_dict() for k, v in self.symbols.items()},
            "provider_source": self.provider_source,
            "fundamentals_source": self.fundamentals_source,
        }


def _isfinite(x: float) -> bool:
    """True iff *x* is not NaN and not infinite (stdlib-free check)."""
    return x == x and x not in (float("inf"), float("-inf"))


# ---------------------------------------------------------------------------
# Coverage probe — per-symbol, never raises
# ---------------------------------------------------------------------------


def _probe_symbol_coverage(
    symbol: str,
    provider: Any,
    *,
    fundamentals_lookup: Optional[Callable[[str], Tuple[bool, str]]] = None,
    price_lookup: Optional[Callable[[str], Optional[Tuple[float, bool]]]] = None,
) -> Dict[str, Any]:
    """Probe one symbol against the market-data provider.

    Returns a dict (NOT a SymbolStatus) with the raw fields the caller will
    fold into a finished SymbolStatus, including:
      - ``coverage``     : CoverageStatus enum
      - ``current_price``: float, NaN on failure
      - ``is_stale``     : bool, False on no-quote
      - ``source``       : str, "" on no-quote
      - ``has_funds``    : bool
      - ``diagnostic``   : str, "" on full success

    ``fundamentals_lookup``, when given, replaces the live
    ``provider.get_fundamentals`` call. It returns ``(has_funds, diag)``,
    where ``diag`` is "" on success. Read endpoints pass a database-only
    lookup so a page load never waits on per-symbol FMP fundamentals calls.

    ``price_lookup``, when given, is tried first for the quote and bars legs.
    It returns ``(last_close, is_outdated)`` from the stored daily bars, or
    ``None`` when the symbol has no stored bars. A stored close is reported
    with ``is_stale=True`` and source ``"price_bars (stored close)"``, because
    it is not a live price. Coverage is downgraded to STALE only when the
    stored bar itself is outdated (``is_outdated``), so a symbol whose bars
    are current still counts as FULL. A ``None`` result falls back to the
    live quote and bars probes for that symbol only.
    """
    diag: List[str] = []
    quote_ok = False
    bars_ok = False
    fund_ok = False
    price = float("nan")
    is_stale = False
    source = ""
    coverage_stale: Optional[bool] = None  # None = follow is_stale

    stored = None
    if price_lookup is not None:
        try:
            stored = price_lookup(symbol)
        except Exception as exc:  # noqa: BLE001 - fall back to the live probe
            logger.debug("sync probe: stored price read failed for %s: %s", symbol, exc)
            stored = None

    if stored is not None:
        price, coverage_stale = float(stored[0]), bool(stored[1])
        quote_ok = bars_ok = True
        is_stale = True
        source = "price_bars (stored close)"

    # --- quote probe (skipped when the stored close already answered it) ---
    if stored is None:
        try:
            q = provider.get_latest_quote(symbol)
            quote_ok = True
            price = float(q.price)
            is_stale = bool(q.is_stale)
            source = str(q.source)
        except Exception as exc:  # noqa: BLE001 - per-symbol dead-letter
            diag.append(f"quote:{type(exc).__name__}")

    # --- bars probe (only if quote succeeded — bar fetch is the heavier call
    # and we don't pay it for symbols we already know aren't covered) ---
    if stored is None and quote_ok:
        try:
            bars = provider.get_intraday_bars(symbol, lookback_days=5)
            bars_ok = bars is not None and not bars.empty
            if not bars_ok:
                diag.append("bars:empty")
        except Exception as exc:  # noqa: BLE001
            diag.append(f"bars:{type(exc).__name__}")

    # --- fundamentals probe — empty dict is a legitimate "no coverage"
    # outcome (the get_fundamentals contract never raises). ---
    if fundamentals_lookup is not None:
        try:
            fund_ok, fund_diag = fundamentals_lookup(symbol)
            if fund_diag:
                diag.append(fund_diag)
        except Exception as exc:  # noqa: BLE001 - per-symbol dead-letter
            fund_ok = False
            diag.append(f"fundamentals:{type(exc).__name__}")
    else:
        try:
            funds = provider.get_fundamentals(symbol) or {}
            fund_ok = bool(funds)
            if not fund_ok:
                diag.append("fundamentals:empty")
        except Exception as exc:  # noqa: BLE001 - defensive; provider says it doesn't raise
            diag.append(f"fundamentals:{type(exc).__name__}")

    # --- classify ---
    if quote_ok and bars_ok and fund_ok:
        # Coverage is nominally FULL, but a stale quote (delayed feed, or
        # older than the provider's own staleness threshold) is downgraded
        # to STALE so pricing-dependent consumers can tell "everything
        # works, and it's fresh" apart from "everything works, but don't
        # trust this price for time-sensitive decisions". Bars/fundamentals
        # coverage is unaffected -- only the quote leg drives this flag.
        # A stored close sets coverage_stale from the bar's own age instead.
        stale_for_coverage = is_stale if coverage_stale is None else coverage_stale
        coverage = CoverageStatus.STALE if stale_for_coverage else CoverageStatus.FULL
    elif quote_ok and bars_ok and not fund_ok:
        coverage = CoverageStatus.QUOTES_ONLY
    elif not quote_ok and not fund_ok:
        coverage = CoverageStatus.UNCOVERED
    else:
        # quote failed but fundamentals reachable, OR quote OK but no bars.
        # Treat as uncovered for pricing-dependent metrics; the diagnostic
        # records exactly which leg failed.
        coverage = CoverageStatus.UNCOVERED

    return {
        "coverage": coverage,
        "current_price": price,
        "is_stale": is_stale,
        "source": source,
        "has_funds": fund_ok,
        "diagnostic": ",".join(diag),
    }


def _stored_fundamentals_lookup() -> Callable[[str], Tuple[bool, str]]:
    """Return a database-only fundamentals check for the coverage probe.

    Reads the newest ``fundamentals_history`` row through a read-only
    ``HistoricalStore``; it never calls a provider. The daemon pipeline keeps
    these rows current every cycle. A symbol counts as having fundamentals
    when its newest row carries at least one real typed value or a non-empty
    raw payload. A symbol with no row reports ``fundamentals:not_in_store``,
    and an unreadable store reports ``fundamentals:store_unavailable``.
    Neither is ever reported as covered.
    """
    try:
        from data.historical_store import HistoricalStore

        store = HistoricalStore(readonly=True)
    except Exception as exc:  # noqa: BLE001 - degrade honestly, never fetch live
        logger.warning("sync probe: fundamentals store unavailable: %s", exc)

        def _unavailable(_symbol: str) -> Tuple[bool, str]:
            return False, "fundamentals:store_unavailable"

        return _unavailable

    def _lookup(symbol: str) -> Tuple[bool, str]:
        try:
            row = store._read_fundamentals_row(symbol.upper())
        except Exception as exc:  # noqa: BLE001 - per-symbol dead-letter
            logger.debug("sync probe: fundamentals row read failed for %s: %s", symbol, exc)
            return False, "fundamentals:store_unavailable"
        if row is None:
            return False, "fundamentals:not_in_store"
        _as_of, typed, raw_json = row
        has_value = any(
            isinstance(v, (int, float)) and _isfinite(float(v)) for v in typed.values()
        )
        has_raw = bool(raw_json) and str(raw_json).strip() not in ("", "{}", "null")
        if has_value or has_raw:
            return True, ""
        return False, "fundamentals:empty"

    return _lookup


# A stored bar counts as current when it is no more than this many business
# days old. Two, not one, so the session after an exchange holiday (whose
# previous business day had no bar) does not read as outdated.
_STORED_BAR_MAX_AGE_BDAYS = 2


def _stored_price_lookup(
    *, today: Optional[Any] = None
) -> Callable[[str], Optional[Tuple[float, bool]]]:
    """Return a database-only last-close lookup for the coverage probe.

    Reads the newest ``price_bars`` row through a read-only
    ``HistoricalStore``; it never calls a provider. The daemon pipeline tops
    these bars up every cycle. Returns ``(close, is_outdated)``, where
    ``is_outdated`` is True when the bar is older than
    ``_STORED_BAR_MAX_AGE_BDAYS`` business days before *today* (US/Eastern).
    Returns ``None`` when the symbol has no usable stored bar, or the store
    is unreadable; the probe then falls back to live calls for that symbol.
    """
    import pandas as pd

    if today is None:
        today = pd.Timestamp.now(tz="America/New_York").tz_localize(None)
    cutoff = (pd.Timestamp(today).normalize()
              - pd.tseries.offsets.BDay(_STORED_BAR_MAX_AGE_BDAYS))

    try:
        from data.historical_store import HistoricalStore

        store = HistoricalStore(readonly=True)
    except Exception as exc:  # noqa: BLE001 - live probe takes over
        logger.warning("sync probe: price store unavailable: %s", exc)
        return lambda _symbol: None

    def _lookup(symbol: str) -> Optional[Tuple[float, bool]]:
        try:
            with store._lock:
                row = store._get_conn().execute(
                    "SELECT date, close FROM price_bars WHERE symbol = ? "
                    "AND close IS NOT NULL ORDER BY date DESC LIMIT 1",
                    (symbol.upper(),),
                ).fetchone()
        except Exception as exc:  # noqa: BLE001 - per-symbol dead-letter
            logger.debug("sync probe: stored close read failed for %s: %s", symbol, exc)
            return None
        if not row:
            return None
        try:
            close = float(row[1])
            bar_date = pd.Timestamp(row[0]).normalize()
        except Exception:  # noqa: BLE001 - unparseable row, use live probe
            return None
        if not (_isfinite(close) and close > 0):
            return None
        return close, bool(bar_date < cutoff)

    return _lookup


# ---------------------------------------------------------------------------
# Report builder
# ---------------------------------------------------------------------------


def _watchlists_to_symbol_map(
    watchlists: Mapping[str, Iterable[str]]
) -> Dict[str, List[str]]:
    """Invert ``{list_name: [symbols]}`` to ``{symbol: [list_names]}``."""
    inverted: Dict[str, List[str]] = {}
    for name, syms in watchlists.items():
        for s in syms:
            inverted.setdefault(s.upper().strip(), []).append(name)
    return inverted


def build_sync_report(
    snapshot: Optional[Any],
    *,
    watchlist_files: Optional[Iterable[Path]] = None,
    forecast_symbols: Optional[Iterable[str]] = None,
    probe_market: bool = True,
    fundamentals_from_store: bool = False,
    prices_from_store: bool = False,
) -> SyncReport:
    """Build a :class:`SyncReport` reconciling all sources for the current run.

    Parameters
    ----------
    snapshot:
        :class:`data.robinhood_portfolio.AccountSnapshot` (or any object with a
        ``positions`` mapping yielding objects that expose ``symbol``,
        ``quantity``, ``average_cost``, ``current_price``, ``market_value``,
        ``unrealized_pl``).  ``None`` is tolerated — we proceed with an empty
        holdings set.
    watchlist_files:
        Iterable of plain-text watchlist file paths (one ticker per line).
        Combined with the ``SYNC_WATCHLIST_FILES`` setting (read via
        :func:`_watchlist_files_from_env`).
    forecast_symbols:
        Iterable of symbols for which a forecast (``Forecast_30`` or
        equivalent) is known to exist in the latest pipeline run.  The GUI
        uses this to colour-code "forecast available?" without re-running the
        forecasting engine.
    probe_market:
        When ``False``, skip the market-data probe entirely and return all
        symbols as ``CoverageStatus.UNKNOWN``.  Useful for fast offline
        sanity tests.
    fundamentals_from_store:
        When ``True``, the fundamentals leg of each probe reads the stored
        ``fundamentals_history`` rows instead of calling the provider.
        Read endpoints set this: after a restart the in-process fundamentals
        cache is empty, and live per-symbol FMP fundamentals calls made the
        first ``GET /data/sync-report`` take about 95 s. Quote and bars
        probes stay live unless ``prices_from_store`` is also set. Default
        ``False`` keeps the explicit sync path (``async_sync_now``), the MCP
        and Gravity on live probes.
    prices_from_store:
        When ``True``, the quote and bars legs use the last stored daily close
        from ``price_bars`` (reported as a stale quote) and only fall back to
        live calls for symbols with no stored bar. This plan has no bulk
        quote endpoint, so live quotes cost one throttled FMP call per symbol
        (about 23 s for 29 symbols on a cold start). Read endpoints set this.

    Returns
    -------
    SyncReport
        Fully populated report ready to render or cache.  Never raises on
        per-symbol failures — diagnostics are recorded on each SymbolStatus.
    """
    # ----- holdings -----
    positions_map: Dict[str, Any] = {}
    if snapshot is not None and hasattr(snapshot, "positions"):
        positions_map = dict(getattr(snapshot, "positions") or {})

    # ----- watchlists (file-backed) -----
    # Each file is folded in as a synthetic list named "file:<name>" so the GUI
    # can attribute its entries to a source.
    watchlists: Dict[str, List[str]] = {}
    file_paths: List[Path] = list(_watchlist_files_from_env())
    if watchlist_files:
        file_paths.extend(Path(p) for p in watchlist_files)
    for path in file_paths:
        syms = _file_tickers(path)
        if syms:
            watchlists[f"file:{path.name}"] = syms

    # Universe retention (settings.CLOSED_POSITION_RETENTION_DAYS): keep a
    # fully-sold symbol visible for a bounded window after its most recent
    # real Robinhood SELL fill, injected as a synthetic watchlist so it gets
    # coverage probing, GUI attribution, and resolve_universe() inclusion for
    # free — the same mechanism `file:<name>` watchlists already use. Never
    # allowed to shrink the universe: any failure degrades to an empty list.
    try:
        retention_days = int(getattr(settings, "CLOSED_POSITION_RETENTION_DAYS", 0) or 0)
    except (TypeError, ValueError):
        retention_days = 0
    if retention_days > 0:
        try:
            from data.broker_fills_store import recently_closed_symbols

            held_now = {s.upper() for s in positions_map.keys()}
            recent = [
                s
                for s in recently_closed_symbols(
                    retention_days=retention_days,
                    max_symbols=settings.CLOSED_POSITION_RETENTION_MAX_SYMBOLS,
                )
                if s not in held_now
            ]
            if recent:
                watchlists[CLOSED_RECENT_LIST_KEY] = recent
        except Exception as exc:  # noqa: BLE001 - never shrinks the universe
            logger.warning("build_sync_report: recently-closed lookup failed (%s).", exc)

    sym_to_lists = _watchlists_to_symbol_map(watchlists)

    # ----- universe = holdings ∪ all watchlists -----
    universe: set[str] = set()
    universe.update(s.upper() for s in positions_map.keys())
    for syms in watchlists.values():
        universe.update(s.upper() for s in syms)

    # ----- provider -----
    provider = None
    provider_source = ""
    fundamentals_source = ""
    if probe_market and universe:
        try:
            from data.market_data import get_provider

            provider = get_provider()
            provider_source = getattr(provider, "quote_source", "unknown")
            # Fundamentals now come from the Yahoo statement-computed engine
            # (source_name "yahoo_computed"), not Finnhub. Read the label
            # off the active provider so the sync-report provenance stays honest.
            fundamentals_source = getattr(provider, "source_name", "yfinance")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Market-data provider unavailable for sync probe: %s", exc)
            provider = None
            probe_market = False

    forecast_set = {s.upper() for s in (forecast_symbols or [])}

    # ----- per-symbol coverage probes, in parallel -----
    # Each probe is three network calls (quote, intraday bars, fundamentals)
    # and used to run one symbol at a time: ~2.5 s x 29 symbols made
    # GET /data/sync-report take over a minute. FMP's module-level throttle
    # still paces FMP calls across threads; each probe dead-letters its own
    # failures, and the wrapper below catches anything else per symbol.
    probes: Dict[str, Dict[str, Any]] = {}
    if provider is not None and probe_market:
        fund_lookup = _stored_fundamentals_lookup() if fundamentals_from_store else None
        if fundamentals_from_store:
            fundamentals_source = "fundamentals_history (stored)"

        price_lookup = _stored_price_lookup() if prices_from_store else None

        def _safe_probe(sym: str) -> Dict[str, Any]:
            try:
                return _probe_symbol_coverage(
                    sym,
                    provider,
                    fundamentals_lookup=fund_lookup,
                    price_lookup=price_lookup,
                )
            except Exception as exc:  # noqa: BLE001 - per-symbol dead-letter
                logger.warning("sync probe failed for %s: %s", sym, exc)
                return {
                    "coverage": CoverageStatus.UNKNOWN,
                    "current_price": float("nan"),
                    "is_stale": False,
                    "source": "",
                    "has_funds": False,
                    "diagnostic": f"probe:{type(exc).__name__}",
                }

        ordered = sorted(universe)
        with ThreadPoolExecutor(max_workers=_SYNC_PROBE_WORKERS) as pool:
            probes = dict(zip(ordered, pool.map(_safe_probe, ordered)))

    # ----- per-symbol assembly -----
    symbols: Dict[str, SymbolStatus] = {}
    for sym in sorted(universe):
        pos = positions_map.get(sym)
        held = pos is not None
        qty = float(getattr(pos, "quantity", 0.0) or 0.0) if held else 0.0
        # A held position with no positive share count has an UNKNOWN count:
        # the live fetch and HistoricalStore both read a missing/NULL quantity
        # as 0 shares (PortfolioPosition's "not held" sentinel), and a real
        # Robinhood holding is never 0 shares. Carry it as NaN so its market
        # value is unavailable, never 0 * price = a fabricated $0.00
        # (CONSTRAINT #4); held_total_equity() then skips it.
        qty_known = (not held) or (_isfinite(qty) and qty > 0)
        if not qty_known:
            qty = float("nan")
        # average_cost is None when unknown (data/robinhood_portfolio.py);
        # NaN is this module's "no average cost" (see held_total_equity), and
        # float(None) would raise inside the per-symbol loop.
        raw_avg = getattr(pos, "average_cost", None) if held else None
        avg = float(raw_avg) if raw_avg is not None else float("nan")

        if sym in probes:
            probe = probes[sym]
        else:
            probe = {
                "coverage": CoverageStatus.UNKNOWN,
                "current_price": float("nan"),
                "is_stale": False,
                "source": "",
                "has_funds": False,
                "diagnostic": "probe_skipped",
            }

        price = probe["current_price"]
        # Held but uncovered = upgrade to EQUITY_ONLY so the operator knows the
        # position is recognised even though pricing is unavailable.
        coverage: CoverageStatus = probe["coverage"]
        if held and coverage is CoverageStatus.UNCOVERED:
            coverage = CoverageStatus.EQUITY_ONLY

        if _isfinite(price) and _isfinite(avg):
            delta = price - avg
        else:
            delta = float("nan")

        if held and qty_known and _isfinite(price):
            mkt_val = qty * price
        elif held:
            # No live quote (or no share count to multiply it by): surface
            # the Robinhood-reported market_value only
            # when it is strictly positive (a 0.0 reading on a held position
            # almost always means RH didn't refresh the field — treat it as
            # unknown so held_total_equity() falls back to cost basis instead
            # of fabricating an at-zero valuation).
            # None = an unpriced Robinhood holding (never coerced to 0.0).
            rh_mv_raw = getattr(pos, "market_value", None)
            rh_mv = float(rh_mv_raw) if rh_mv_raw is not None else float("nan")
            mkt_val = rh_mv if (_isfinite(rh_mv) and rh_mv > 0) else float("nan")
        else:
            mkt_val = float("nan")

        symbols[sym] = SymbolStatus(
            symbol=sym,
            coverage=coverage,
            held=held,
            quantity=qty,
            avg_cost=avg,
            current_price=price,
            cost_basis_delta_per_share=delta,
            market_value=mkt_val,
            is_stale_quote=bool(probe["is_stale"]),
            quote_source=str(probe["source"]),
            has_fundamentals=bool(probe["has_funds"]),
            forecast_available=sym in forecast_set,
            watchlists=tuple(sym_to_lists.get(sym, [])),
            diagnostic=str(probe["diagnostic"]),
        )

        # One-shot non-blocking diagnostic log so the operator sees coverage
        # gaps in the launch log without scrolling the GUI.
        if coverage in (CoverageStatus.EQUITY_ONLY, CoverageStatus.UNCOVERED):
            logger.info(
                "PortfolioSync: %s classified %s (held=%s, diagnostic=%s)",
                sym, coverage.value, held, probe["diagnostic"] or "n/a",
            )

    return SyncReport(
        generated_at=datetime.now(timezone.utc),
        positions=tuple(sorted(positions_map.keys())),
        watchlists={k: tuple(v) for k, v in watchlists.items()},
        symbols=symbols,
        provider_source=provider_source,
        fundamentals_source=fundamentals_source,
    )


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------


def write_cache(report: SyncReport, path: Optional[Path] = None) -> None:
    """Atomically persist *report* to a JSON cache file (write-then-rename)."""
    target = path or _CACHE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
        tmp.replace(target)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to write sync-report cache to %s: %s", target, exc)
        tmp.unlink(missing_ok=True)


def read_cache(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Return the most recently cached sync report as a dict, or ``None``."""
    target = path or _CACHE_PATH
    if not target.exists():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("sync-report cache unreadable: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Shared universe-builder primitives for pipeline/advisory_inputs.py's
# ``build_universe_detailed()`` and pipeline/production_steps.py's
# ``AsyncDataFetchStep`` — the advisory and data-fetch paths of the persistent
# orchestrator daemon (main_orchestrator.py / desktop/daemon_runtime.py). See
# docs/known_issues/daemon_universe_watchlist_divergence.md for the incident
# these two functions close: before this, ``AsyncDataFetchStep`` reimplemented
# its own narrower union inline and never read WATCHLIST/watchlist.txt at all,
# so a symbol added via watchlist.txt (or POST /agentic/watch) never reached
# the daemon's actual per-cycle universe.
# ---------------------------------------------------------------------------


_MAX_PLAUSIBLE_TICKER_LEN = 15


def _is_plausible_ticker(candidate: str) -> bool:
    """Reject a string that can never be a real ticker symbol before it ever
    reaches a live market-data fetch.

    Deliberately permissive on real ticker shape (short upper-case tokens of
    letters/digits/``.``/``-``, e.g. ``AAPL``, ``BRK.B``, ``BTC-USD``) --
    this exists only to catch garbage, not to validate legitimate symbols.
    It rejects anything containing whitespace or ``#``, or implausibly long.

    Concrete incident this guards against (2026-08): python-dotenv does not
    strip an inline ``KEY=   # comment`` trailing a blank value the way it
    strips a whole-line ``# comment`` (verified directly against the
    installed library) -- so a ``.env`` line like
    ``WATCHLIST=                    # Plain text comma-separated fallback
    ticker list`` sets the real ``WATCHLIST`` env var to the literal comment
    text, not empty. ``load_env_watchlist`` filters `#`-prefixed *lines* from
    the file source but, before this guard, applied no such filter to the
    env-var source -- so that comment text was split into one bogus "ticker"
    and handed straight to a 504-day cold-start bars backfill, hanging the
    orchestrator daemon on a bad-symbol network fetch for over an hour (no
    per-symbol timeout bounds that fetch). See
    ``docs/known_issues/watchlist_env_inline_comment_hang.md``.
    """
    if not candidate or len(candidate) > _MAX_PLAUSIBLE_TICKER_LEN:
        return False
    return "#" not in candidate and not any(ch.isspace() for ch in candidate)


def load_env_watchlist(watchlist_file: str) -> List[str]:
    """Return the union of uppercase tickers from the ``WATCHLIST`` env var and
    a plain-text watchlist file (one ticker per line, ``#`` = comment).

    Verbatim port of the retired ``main.py``'s original ``_load_watchlist()`` body,
    parameterized by file path so both ``pipeline/advisory_inputs.py`` and
    ``pipeline/production_steps.py`` share one implementation instead of
    drifting. Neither source takes precedence — both are read (when present)
    and merged/deduped, env-var tickers first. Returns ``[]`` when neither
    source is configured; never raises.

    Every candidate from both sources is run through
    :func:`_is_plausible_ticker` before being added -- a rejected candidate
    is dropped (dead-letter: logged at WARNING with the exact raw value,
    never silently swallowed) rather than entering the universe. See that
    function's docstring for the incident this protects against.
    """
    # dict.fromkeys preserves first-seen order while deduping -- env-var
    # tickers first, then file tickers, matching the order each source is read.
    tickers: Dict[str, None] = {}
    rejected: List[str] = []

    env_val = settings.WATCHLIST.strip()
    # python-dotenv keeps an inline comment: ``WATCHLIST=   # note`` arrives as
    # the literal "# note". A value that starts with "#" is a blank list (no
    # warning -- it is the documented placeholder, not a bad ticker). A token
    # with a trailing " # note" loses the note below; a bare "#..." token
    # elsewhere in the list is still rejected loudly by _is_plausible_ticker.
    if env_val.startswith("#"):
        env_val = ""
    if env_val:
        for t in env_val.split(","):
            t = re.split(r"\s#", t, maxsplit=1)[0].strip().upper()
            if not t:
                continue
            if _is_plausible_ticker(t):
                tickers[t] = None
            else:
                rejected.append(t)

    wl_path = Path(watchlist_file)
    if wl_path.exists():
        try:
            file_tickers = [
                line.strip().upper()
                for line in wl_path.read_text().splitlines()
                if line.strip() and not line.startswith("#")
            ]
        except OSError as exc:  # dead-letter: unreadable file, not a crash
            logger.warning("load_env_watchlist: could not read %s (%s).", watchlist_file, exc)
            file_tickers = []
        else:
            logger.info("Loaded %d tickers from %s.", len(file_tickers), watchlist_file)
        for t in file_tickers:
            if _is_plausible_ticker(t):
                tickers[t] = None
            else:
                rejected.append(t)

    if rejected:
        logger.warning(
            "load_env_watchlist: rejected %d implausible ticker(s), never fetched: %r. "
            "If this came from WATCHLIST in .env, check for a trailing inline "
            "'# comment' on that line -- python-dotenv folds it into the value "
            "instead of stripping it; move the comment to its own line.",
            len(rejected), rejected,
        )

    return list(tickers.keys())


def compute_tracked_universe(
    *,
    held: Iterable[str] = (),
    watchlist: Iterable[str] = (),
    discovered: Iterable[str] = (),
    default_tickers: Iterable[str] = (),
    apply_rating_exclusion: bool = True,
) -> List[str]:
    """Resolve one cycle's evaluation universe: ``held ∪ watchlist ∪ discovered``,
    optionally rating-excluded, falling back to ``default_tickers`` only when
    that whole union is empty.

    This is the shared core of ``pipeline.advisory_inputs.build_universe_detailed()``
    (used by the daemon's ``AsyncDataFetchStep`` since step 5.1), which layers its own
    Robinhood-snapshot ``held`` set, ``pilots.discovery.discovery()`` call and
    closed-position retention on top of this function's result. It intentionally does
    **not** attempt to also cover ``resolve_universe()``'s CLI/MCP semantics
    above, whose ``DEFAULT_TICKERS`` handling is unconditional-union rather
    than fallback-only by design (see that function's own docstring) — the
    two are related but genuinely different universes, and unifying them is
    out of scope for the divergence this function fixes.

    When ``apply_rating_exclusion`` and ``settings.SYMBOL_RATING_AUTO_DROP_ENABLED``
    are both true, the combined set is additionally subtracted by whatever
    ``rating.symbol_rating_store.SymbolRatingStore.get_excluded_symbols``
    reports (a non-held symbol on a long enough consecutive-BAD streak — see
    ``rating/symbol_rating.py::should_exclude``). Held symbols are never
    dropped, and the lookup fails OPEN: any exception leaves the set
    untouched and only logs a warning (CONSTRAINT #6). Never raises.
    """
    held_set = {s.upper().strip() for s in held if s and s.strip()}
    watchlist_set = {s.upper().strip() for s in watchlist if s and s.strip()}
    discovered_set = {s.upper().strip() for s in discovered if s and s.strip()}
    combined = held_set | watchlist_set | discovered_set

    if apply_rating_exclusion and settings.SYMBOL_RATING_AUTO_DROP_ENABLED:
        try:
            from rating.symbol_rating_store import SymbolRatingStore

            excluded = SymbolRatingStore(readonly=True).get_excluded_symbols(
                threshold_cycles=settings.SYMBOL_RATING_DROP_THRESHOLD_CYCLES,
                known_symbols=combined,
            )
            # held is never dropped regardless of get_excluded_symbols()'s own
            # is_held handling -- defensive subtraction, matches the precedent
            # already established in resolve_universe() above.
            combined -= (excluded - held_set)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "compute_tracked_universe: symbol-rating exclusion lookup failed (%s) — universe unaffected.",
                exc,
            )

    if not combined:
        default_set = {s.upper().strip() for s in default_tickers if s and s.strip()}
        if default_set:
            logger.info("compute_tracked_universe: using %d DEFAULT_TICKERS as fallback universe.", len(default_set))
            combined = default_set

    return sorted(combined)


# ---------------------------------------------------------------------------
# Universe resolution — the "all" sentinel shared by the EDGAR backfill CLI
# (scripts/backfill_edgar_fundamentals.py) and the trigger_edgar_backfill MCP
# tool, so the two can never drift on what "all" means (they used to: the MCP
# meant DEFAULT_TICKERS while the CLI meant a literal ticker named "ALL").
# ---------------------------------------------------------------------------


def resolve_universe(
    spec: Optional[str] = "all",
    *,
    snapshot: Optional[Any] = None,
    allow_live_broker_fetch: bool = True,
) -> List[str]:
    """Resolve a ``--tickers`` spec to a concrete sorted symbol list. Never raises.

    Two forms:

    * An explicit comma-separated list (``"AAPL,MSFT"``) → sanitized verbatim.
      **No network, no DB, no snapshot** — the explicit path stays free.
    * The ``"all"`` sentinel (also ``""`` / ``None``, case-insensitive) → the
      operator's *tracked* universe: held positions ∪ every watchlist ∪
      ``settings.DEFAULT_TICKERS``.

    The tracked-universe path is deliberately built to be safe under cron /
    headless invocation (CONSTRAINT #6 — never raises, never blocks on stdin):

    * It reads the Robinhood account via
      :func:`data.robinhood_portfolio.fetch_account_snapshot` (three-tier
      DB→JSON→live cache), never an interactive login.
    * The snapshot fetch is wrapped in try/except → ``None`` on any failure.
    * :func:`build_sync_report` is called with ``probe_market=False`` so it does
      zero per-symbol market I/O (a market probe inside a universe-resolve is
      pure waste).
    * ``settings.DEFAULT_TICKERS`` is ALWAYS unioned in, which is what makes the
      no-snapshot / no-watchlist case degrade *structurally* to
      ``DEFAULT_TICKERS`` rather than through a special-case fallback branch.
      Only when ``DEFAULT_TICKERS`` is also empty does this return ``[]``, and
      the caller is expected to emit an explicit "empty universe" abort message.

    Parameters
    ----------
    allow_live_broker_fetch:
        Threaded straight through to
        :func:`data.robinhood_portfolio.fetch_account_snapshot`'s
        ``allow_live_fetch``. Default ``True`` preserves the exact prior
        behaviour (a live Robinhood login is attempted when the cache is
        stale). Set ``False`` for a headless/backfill caller that only needs
        *a* universe, not a fresh one, and must never attempt an interactive
        TOTP/MFA login (which — absent ``RH_MFA_SECRET`` — falls back to a
        blocking terminal prompt on a real TTY, or raises immediately
        headless; either way it is wasted work when a stale cache is fine).
        The best available cached snapshot is used regardless of staleness;
        an "account snapshot unavailable" WARNING (not an ERROR) is logged
        instead of the noisier live-fetch-failure ERROR this path would
        otherwise produce.

    When ``settings.SYMBOL_RATING_AUTO_DROP_ENABLED`` is on, the resolved
    tracked set is additionally subtracted by whatever
    ``rating.symbol_rating_store.SymbolRatingStore.get_excluded_symbols``
    reports (a non-held symbol on a long enough consecutive-BAD streak — see
    ``rating/symbol_rating.py::should_exclude``). Held symbols are never
    subtracted, and the lookup fails OPEN: any exception leaves ``tracked``
    untouched and only logs a warning (CONSTRAINT #6).
    """
    normalized = (spec or "").strip().lower()
    if normalized not in ("", "all"):
        # Explicit list — no snapshot, no network, no DB.
        return _sanitize_tickers(str(spec).split(","))

    # --- "all" sentinel: the operator's tracked universe ---
    if snapshot is None:
        try:
            from data.robinhood_portfolio import fetch_account_snapshot

            snapshot = fetch_account_snapshot(allow_live_fetch=allow_live_broker_fetch)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "resolve_universe: account snapshot unavailable (%s) — "
                "falling back to DEFAULT_TICKERS only.",
                exc,
            )
            snapshot = None

    tracked: set[str] = set()
    report = None
    try:
        report = build_sync_report(snapshot, probe_market=False)
        tracked.update(report.symbols.keys())
    except Exception as exc:  # noqa: BLE001
        logger.warning("resolve_universe: build_sync_report failed (%s).", exc)

    from settings import settings

    tracked.update(str(t) for t in (settings.DEFAULT_TICKERS or []))

    if settings.SYMBOL_RATING_AUTO_DROP_ENABLED:
        try:
            from rating.symbol_rating_store import SymbolRatingStore

            excluded = SymbolRatingStore(readonly=True).get_excluded_symbols(
                threshold_cycles=settings.SYMBOL_RATING_DROP_THRESHOLD_CYCLES,
                known_symbols=tracked,
            )
            # held is already unioned into `tracked` above and get_excluded_symbols()
            # never marks a held symbol excluded, but subtract defensively anyway --
            # a symbol's held status can change between when it was last rated and
            # right now, and a held position must never be dropped (see module docstring).
            # Unlike advisory_inputs.build_universe_detailed (which unions its retention
            # source AFTER this subtraction, making it structurally immune),
            # `tracked` here already includes CLOSED_RECENT_LIST_KEY symbols
            # (folded into report.symbols by build_sync_report) BEFORE this
            # point -- a recently-closed symbol has held=False, so without
            # this explicit protection it would be re-subtracted right back
            # out, reproducing the exact "sold symbol silently disappears"
            # bug this feature exists to fix, through a different door.
            held_now = set(snapshot.positions.keys()) if snapshot is not None else set()
            retained = (
                {s.upper() for s in report.watchlists.get(CLOSED_RECENT_LIST_KEY, ())}
                if report is not None
                else set()
            )
            protected = held_now | retained
            tracked -= (excluded - protected)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "resolve_universe: symbol-rating exclusion lookup failed (%s) — tracking unaffected.",
                exc,
            )

    return _sanitize_tickers(tracked)


# ---------------------------------------------------------------------------
# On-demand async refresh (used by GUI Sync Now button)
# ---------------------------------------------------------------------------


def _sync_default_tickers_store_override(tickers: List[str]) -> None:
    """After the ``.env`` write of ``DEFAULT_TICKERS``, rewrite a stored
    runtime-flags override of the same key (if there is one), or the stored
    list silently wins over the one just written (precedence: shell env >
    store > ``.env``; CLAUDE.md "Runtime flags store"). Logged, never raised."""
    try:
        from runtime_flags_writer import sync_override_after_env_write

        result = sync_override_after_env_write(
            "DEFAULT_TICKERS", tickers, actor="portfolio_sync:sync_now",
        )
    except Exception as exc:  # noqa: BLE001 - store sync failure is non-fatal
        logger.warning(
            "sync_now: DEFAULT_TICKERS runtime-flags override sync failed: %s",
            type(exc).__name__,
        )
        return
    if result is not None and not result.ok:
        logger.warning(
            "sync_now: .env DEFAULT_TICKERS written, but the stored runtime-flags "
            "override could not be updated (%s); the stored list still wins.",
            result.reason,
        )


def _persist_sync_report(report: SyncReport, persist_default_tickers: bool) -> None:
    """Write the sync cache and, when asked, ``DEFAULT_TICKERS`` (see
    :func:`async_sync_now`). Each write's failure is logged, never raised."""
    # Persist cache regardless — the GUI panel reads it on the next render.
    try:
        write_cache(report)
    except Exception as exc:  # noqa: BLE001 - cache write failure is non-fatal
        logger.warning("sync_now cache persist failed: %s", exc)

    if persist_default_tickers:
        try:
            from shared.env_io import write_setting

            # Only the symbols we actually probed (or pre-classified) — sorted
            # for diff-friendliness. Recently-closed retention symbols
            # (CLOSED_RECENT_LIST_KEY) are deliberately EXCLUDED here:
            # DEFAULT_TICKERS never expires, and resolve_universe() unions it
            # in unconditionally, so persisting a retained symbol would
            # silently convert a bounded CLOSED_POSITION_RETENTION_DAYS
            # window into a permanent universe addition -- surviving even
            # after retention is later disabled.
            retained = {s.upper() for s in report.watchlists.get(CLOSED_RECENT_LIST_KEY, ())}
            tickers = sorted(s for s in report.symbols.keys() if s.upper() not in retained)
            if tickers:
                write_setting("DEFAULT_TICKERS", tickers)
                logger.info(
                    "sync_now: wrote %d tickers to DEFAULT_TICKERS in .env.",
                    len(tickers),
                )
                _sync_default_tickers_store_override(tickers)
        except Exception as exc:  # noqa: BLE001 - env write errors are non-fatal
            logger.warning("sync_now DEFAULT_TICKERS persist failed: %s", exc)


async def async_sync_now(
    snapshot: Optional[Any],
    *,
    watchlist_files: Optional[Iterable[Path]] = None,
    forecast_symbols: Optional[Iterable[str]] = None,
    persist_default_tickers: bool = True,
    probe_market: bool = True,
) -> SyncReport:
    """Run :func:`build_sync_report` off-thread and (optionally) persist tickers.

    Parameters
    ----------
    persist_default_tickers:
        When ``True`` the resulting full universe is written to ``.env`` as
        ``DEFAULT_TICKERS`` via :func:`shared.env_io.write_setting` so the
        operator's discovered universe survives the next launch.  Set ``False``
        to dry-run the sync without touching ``.env`` (used in tests and from
        CI).  Secret-write/disallowed-key errors from env_io are caught and
        logged rather than propagated — a failed persist must not crash the
        GUI's refresh handler.
    """
    loop = asyncio.get_event_loop()
    report: SyncReport = await loop.run_in_executor(
        None,
        lambda: build_sync_report(
            snapshot,
            watchlist_files=watchlist_files,
            forecast_symbols=forecast_symbols,
            probe_market=probe_market,
        ),
    )

    # The cache and .env writes are small but synchronous file I/O: run them
    # off the event loop (the API handlers awaiting this share it).
    await asyncio.to_thread(_persist_sync_report, report, persist_default_tickers)
    return report
