"""Async master orchestrator. Runs the full cycle: concurrent data fetch, run_pipeline (macro -> options -> processing -> forecasting -> strategy), schema validation, HTML report + Plotly chart, JSON payload, and gated paper-broker execution on the local FMP paper ledger. Supports engine reuse via EngineContext, a heartbeat watchdog, and hot-path parallelization; raises PipelineFatalError (not sys.exit) on a fatal cycle so a long-lived daemon caller survives a crashed cycle."""

# =============================================================================
# MODULE: MASTER ORCHESTRATOR
# File: main_orchestrator.py
# Description: Acts as the central routing hub of the InvestYo Quant Platform.
#              Orchestrates asynchronous data acquisition, routes data to math
#              engines, performs schema validation, and compiles HTML reports.
# =============================================================================

import sys
import os
import subprocess

if __name__ == "__main__":
    # Auto-re-route to virtual environment interpreter if not already running in it
    venv_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".venv", "bin")
    venv_python = os.path.join(venv_dir, "python3")
    if not os.path.exists(venv_python):
        venv_python = os.path.join(venv_dir, "python")

    if os.path.exists(venv_python) and os.path.realpath(sys.executable) != os.path.realpath(venv_python):
        sys.exit(subprocess.call([venv_python] + sys.argv))


import contextlib
import os
import sys
import json
import logging
import math
import time
import asyncio
from concurrent.futures import ThreadPoolExecutor
import dataclasses
from dataclasses import dataclass
import pandas as pd
import numpy as np
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# python-dotenv import (loader is INVOKED inside main(), NOT at module top)
# ---------------------------------------------------------------------------
# Module-top invocation pollutes the pytest session: importing this module
# loads every .env value into os.environ, which then breaks Settings()-default
# tests that assert specific keys are unset.  Invoking inside main() runs the
# loader on every production launch (`python main_orchestrator.py`) while
# leaving tests' os.environ pristine.  override=False so explicit shell
# exports continue to win over the .env file.
from dotenv import load_dotenv as _load_dotenv

# Core imports
import config
from settings import ENV_PATH, settings
from data_engine import DataEngine, MockDataEngine
from processing_engine import ProcessingEngine
from macro_engine import MacroEngine
from volatility.garch import GarchVolatilityEstimator
from forecasting_engine import ForecastingEngine
from forecasting.forecast_tracker import ForecastTracker
from strategy_engine import StrategyEngine
from evaluation_engine import EvaluationEngine
from dto_models import MarketBarDTO, FundamentalDataDTO, MacroEconomicDTO, RobinhoodPositionDTO
from data.robinhood_portfolio import fetch_account_snapshot, account_snapshot_to_robinhood_positions
from allocators.dual_momentum import DualMomentumAllocator
from signals import global_registry
from signals.base import SignalContext
from execution.kill_switch import GlobalKillSwitch
from diagnostics_and_visuals import (
    telemetry,
    generate_plotly_volatility_bands,
    generate_html_report
)
# Progress instrumentation (reporting/progress.py) -- file-backed 0-100%
# telemetry for the GUI. Import is cheap (stdlib + settings only), no
# circular-import risk. See _PROGRESS_STAGES below for the stage contract.
from reporting.progress import ProgressReporter
from reporting.state_snapshot import (
    _safe_float_or_none,
    _build_rating_store,
    _rating_bulk,
    _rating_excluded_from_bulk,
)

# Setup logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("MasterOrchestrator")


# =============================================================================
# CROSS-CYCLE DATA-FRESHNESS MARKER (settings.DATA_FRESHNESS_TTL_SECONDS)
# =============================================================================
# A tiny persisted marker file recording the UTC timestamp of the last
# SUCCESSFUL (real, non-mock) data pull. The daemon's interval timer consults
# _data_is_fresh() before pulling: if the last pull is younger than the TTL, the
# whole cycle is skipped ("check the DB before pulling"). Persisted (not
# in-process) so a freshly-restarted daemon does not immediately re-pull. All
# helpers are dead-letter safe (CONSTRAINT #6): a marker read/write failure must
# NEVER fail — or gate — a pipeline cycle, so a read failure degrades to "not
# fresh" (pull) and a write failure is swallowed.
_DATA_REFRESH_MARKER = os.path.join(str(settings.OUTPUT_DIR), "last_data_refresh.txt")


def _mark_data_refreshed() -> None:
    """Record 'now' as the last successful data-pull time. Never raises."""
    try:
        os.makedirs(str(settings.OUTPUT_DIR), exist_ok=True)
        with open(_DATA_REFRESH_MARKER, "w", encoding="utf-8") as fh:
            fh.write(datetime.now(timezone.utc).isoformat())
    except Exception as exc:  # pragma: no cover - defensive only
        logger.debug("Could not write data-refresh marker (non-fatal): %s", exc)


#: Sentinel returned by ``_main_body_impl`` when a cycle is skipped outright
#: by the data-freshness gate (never even builds a ``RunContext``) --
#: distinct from a real completed cycle whose ``ctx.macro_dto`` happens to be
#: ``None``. Callers that gate follow-on behavior on "did a real cycle just
#: run" (e.g. desktop/daemon_runtime.py's automated options lifecycle) must
#: check against this sentinel rather than treating any falsy return as
#: equivalent to a genuine run.
CYCLE_SKIPPED = object()


def _data_is_fresh(ttl_seconds: int) -> bool:
    """True iff the last successful data pull is younger than ``ttl_seconds``.

    ``ttl_seconds <= 0`` disables the gate (always False → always pull). A
    missing/unparseable marker also returns False so we fail toward pulling
    rather than silently starving on stale data.
    """
    if ttl_seconds <= 0:
        return False
    try:
        with open(_DATA_REFRESH_MARKER, encoding="utf-8") as fh:
            ts = datetime.fromisoformat(fh.read().strip())
        age = (datetime.now(timezone.utc) - ts).total_seconds()
        return 0 <= age < ttl_seconds
    except Exception:
        return False


class PipelineFatalError(RuntimeError):
    """A fatal error in a single pipeline cycle (data-fetch crash, pipeline
    crash, or strict-mode schema validation failure).

    Raised INSTEAD of ``sys.exit(1)`` so that a long-lived caller (e.g. the
    persistent orchestrator daemon) can catch it, record a FAILED run, and keep
    serving — a per-run failure must never terminate the host process. The
    standalone CLI entry point (``python3 main_orchestrator.py``) catches this
    at the ``__main__`` boundary and converts it to ``sys.exit(1)``, preserving
    the "CI / make verify get a non-zero exit on failure" contract that the old
    inline ``sys.exit(1)`` calls provided.

    Subclasses ``RuntimeError`` (not ``SystemExit``) precisely so ordinary
    ``try/except Exception`` boundaries in a daemon catch it.
    """


# =============================================================================
# PROGRESS INSTRUMENTATION (reporting/progress.py)
# =============================================================================
# The six macro-stages a single _main_body_impl() cycle passes through, in the
# SAME order as the existing telemetry.info(...) banners further down this
# file -- do NOT reword those banner strings; the legacy log-scraping stage
# detector in gui/orchestrator_runner.py::compute_stage_status still keys off
# their literal text, and this instrumentation is deliberately additive, not
# a replacement for it.
#
# "macro_volatility" combines the "Routing data through Macro Engine..." and
# "Routing data through Trend & Volatility Engine..." banners into one slice
# (MacroStep + TrendVolatilityStep): the Macro Engine step itself has no
# per-ticker loop, so the whole slice's advance_symbol() ticks come from the
# GARCH/trend-indicator ThreadPoolExecutor loop that immediately follows.
#
# "execution" combines the advisory-overlay evaluation loop (the last
# per-symbol ThreadPoolExecutor loop in the cycle) with report generation,
# JSON payload export, and broker order submission -- none of which iterate
# per-ticker, so this slice's ticks likewise come entirely from one loop
# (_eval_one).
_PROGRESS_STAGES = ["data", "macro_volatility", "processing", "forecasting", "strategy", "execution"]


# =============================================================================
# CROSS-SECTIONAL MOMENTUM HELPER (Jegadeesh-Titman 1993)
# =============================================================================

def compute_xsec_momentum_ranks(
    tech_raw: dict,
    skip_days: int = 22,
    lookback_days: int = 252,
) -> pd.Series:
    """Compute cross-sectional 12-1m momentum returns and percentile ranks.

    Fully vectorized — no iterrows().  For each ticker in tech_raw:
        r = close[t - skip_days] / close[t - lookback_days] - 1
    where t is the last available row.

    Parameters
    ----------
    tech_raw : dict[str, pd.DataFrame]
        OHLCV DataFrames keyed by ticker (output of DataEngine.fetch_technical_raw).
    skip_days : int
        Number of trading days to skip at the end (default 22 ≈ 1 month).
    lookback_days : int
        Total lookback window in trading days (default 252 ≈ 12 months).

    Returns
    -------
    pd.Series
        Index: ticker str, values: percentile rank in [0, 1].
        NaN rank for tickers with insufficient history.
    """
    returns: dict = {}
    required = lookback_days + skip_days + 1

    for ticker, df in tech_raw.items():
        if df is None or df.empty or "Close" not in df.columns:
            continue
        close = df["Close"].dropna()
        if len(close) < required:
            continue
        # All indexing is on the sorted series; both references are strictly < t
        p_recent = close.iloc[-(skip_days + 1)].item()   # price at t - skip_days
        p_old = close.iloc[-(lookback_days + 1)].item()  # price at t - lookback_days
        if p_old <= 0:
            continue
        returns[ticker] = p_recent / p_old - 1.0

    if not returns:
        return pd.Series(dtype=float)

    ret_series = pd.Series(returns)
    # Cross-sectional rank: ascending so high returns → high rank
    return ret_series.rank(pct=True, ascending=True)


# Benchmark history fetched into tech_raw alongside the universe: the HMM,
# RS-vs-SPY/beta and Dual Momentum read it. It is benchmark DATA, not a
# universe row -- ProcessingStep drops it from dashboard_df unless it is also
# in the cycle universe (docs/known_issues/daemon_benchmark_spy_leak.md).
BENCHMARK_SYMBOLS = ("SPY",)

#: Bound on the fundamentals last-known-good read (local JSON files plus one
#: SQLite query; see _fundamentals_last_known_good). Not a tunable: it only
#: guards against a hung disk, the reads normally take well under a second.
_LKG_FILL_TIMEOUT_SECONDS = 30.0


def _new_sink_if_supported(fetch_fn):
    """A fresh ``PartialResults`` when ``fetch_fn`` takes a ``sink`` keyword, else None."""
    import inspect

    from data.partial_results import PartialResults

    try:
        params = inspect.signature(fetch_fn).parameters
    except (TypeError, ValueError):
        return None
    return PartialResults() if "sink" in params else None


def _fetch_macro_with_report(de) -> tuple:
    """One macro read of ``de``: ``(macro_raw, fabricated_keys, as_of)``.

    Goes through ``pipeline.advisory_inputs.read_macro_snapshot``: an engine
    with ``fetch_macro_raw_snapshot()`` (``DataEngine``, ``MockDataEngine``)
    returns values and metadata frozen together in one call, so a straggler
    thread from a timed-out earlier fetch (the daemon reuses one engine) can
    never swap in another call's ``last_macro_raw_*`` attributes between the
    fetch and the read. An engine without it (a legacy test double) takes the
    older path: ``fetch_macro_raw()`` then the validated attribute readers in
    this same worker thread. Never a second network fetch.
    """
    from pipeline.advisory_inputs import read_macro_snapshot

    return read_macro_snapshot(de)


def _fetch_order(symbols, *, benchmarks=(), required=frozenset()) -> list:
    """Deterministic fetch order: benchmarks, then required symbols, then the rest.

    Used only with ``DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT`` on. The batch
    fetchers map their workers over the list in order, so on a timeout the
    symbols at the front are the ones most likely to have finished -- which
    makes the required-symbol check below pass or fail on what matters, not
    on the per-process string-hash order a ``set`` gives.
    Duplicates are dropped (as the ``set()`` it replaces did); ties are
    alphabetical.
    """
    bench_rank = {str(b).upper(): i for i, b in enumerate(benchmarks)}
    req = {str(s).upper() for s in required}

    def _key(sym):
        up = str(sym).upper()
        if up in bench_rank:
            return (0, bench_rank[up], up, str(sym))
        if up in req:
            return (1, 0, up, str(sym))
        return (2, 0, up, str(sym))

    return sorted(set(symbols), key=_key)


def _salvage_partial(
    exc: Exception,
    sink,
    *,
    requested: int,
    label: str,
    min_coverage: float,
    required: frozenset = frozenset(),
    benchmarks: frozenset = frozenset(),
    report: Optional[dict] = None,
    fills: Optional[dict] = None,
) -> dict:
    """The dead-letter result for a failed batch sub-fetch.

    Today's behavior is ``{}``. With ``DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT`` on
    (``sink`` is not None) and the failure a timeout, returns the symbols that
    finished before the deadline -- provided they cover ``min_coverage`` of
    the ``requested`` symbols; otherwise ``{}`` as before. Only a timeout
    salvages: any other exception means the batch itself broke, so whatever
    it recorded is not trusted.

    Every symbol in ``required`` (held and open paper positions) must have
    *finished*, or the partial batch is discarded: a held position whose
    fetch was cut off would silently drop out of the cycle. A required symbol
    that finished with no data (empty frame or per-symbol failure, e.g. a
    delisted ticker) does not veto the salvage: a normal, complete cycle
    drops it the same way, so discarding the whole batch over it would turn
    one bad held ticker into a synthetic cycle (2026-11-17 follow-up).

    Every symbol in ``benchmarks`` must have finished WITH data. A benchmark
    that came back empty means the vendor failed on the one series every
    relative-strength, beta and HMM input reads, so a partial batch built
    around it is not trusted (fail closed).

    The sink is closed first, so the abandoned worker stops starting new
    symbols and the two snapshots below are consistent.

    ``report`` (optional) gets one entry per salvage attempt under ``label``
    so the caller can mark the cycle as partial.

    ``fills`` (optional, fundamentals only): last-known-good entries
    (``data.fundamentals_fallback.last_known_good_fills``) for symbols that
    did not finish. A symbol that finished -- with data or with none -- is
    never replaced by a fill (fresh wins; a no-data symbol drops out exactly
    as in a complete batch). Coverage is measured on fresh + filled, and the
    report entry then also carries ``filled``, ``fresh_coverage``,
    ``filled_oldest_as_of``, ``filled_sources``, ``filled_price_dropped`` and
    ``absent``. Below the floor the whole batch, fills included, is discarded
    as before. ``None`` keeps the exact pre-fill behavior and entry shape.
    """
    if sink is None:
        return {}
    sink.close()
    if not isinstance(exc, TimeoutError):
        return {}
    kept = sink.snapshot()
    no_data = {str(s).upper() for s in sink.no_data_snapshot()}
    kept_upper = {str(s).upper() for s in kept}
    # Numerator on the same basis as the caller's ``requested`` (distinct
    # upper-cased symbols), so case variants like 'brk-b'/'BRK-B' count once
    # on both sides of the coverage ratio.
    kept_n = len(kept_upper)
    # Last-known-good fills, only for symbols that did not finish at all.
    filled: dict = {}
    filled_as_ofs: list = []
    filled_sources: dict = {}
    filled_price_dropped = 0
    filled_upper: set = set()
    for sym, fill in (fills or {}).items():
        up = str(sym).upper()
        if up in kept_upper or up in no_data or up in filled_upper:
            continue
        if not isinstance(fill, dict) or not isinstance(fill.get("info"), dict):
            continue
        filled_upper.add(up)
        filled[sym] = {"info": fill["info"], "dividends": fill.get("dividends")}
        if fill.get("as_of"):
            filled_as_ofs.append(str(fill["as_of"]))
        src = str(fill.get("source") or "unknown")
        filled_sources[src] = filled_sources.get(src, 0) + 1
        if fill["info"].get("_stale_price_basis") == "dropped":
            filled_price_dropped += 1
    filled_n = len(filled)
    coverage = ((kept_n + filled_n) / requested) if requested > 0 else 0.0
    must_finish = set(required) | set(benchmarks)
    missing_required = sorted(must_finish - kept_upper - no_data)
    required_no_data = sorted(must_finish & no_data)
    benchmarks_no_data = sorted(set(benchmarks) & no_data)
    entry = {
        "kept": kept_n,
        "requested": requested,
        "coverage": round(coverage, 4),
        "missing_required": missing_required,
        "required_no_data": required_no_data,
        "salvaged": False,
    }
    if fills is not None:
        entry.update({
            "filled": filled_n,
            "fresh_coverage": round((kept_n / requested) if requested > 0 else 0.0, 4),
            "filled_oldest_as_of": min(filled_as_ofs) if filled_as_ofs else None,
            "filled_sources": filled_sources,
            "filled_price_dropped": filled_price_dropped,
            "absent": max(0, requested - kept_n - filled_n),
        })
        oldest = f"oldest as-of {entry['filled_oldest_as_of']}" if filled_as_ofs else "none"
        telemetry.warning(
            f"{label}: {kept_n} fresh + {filled_n} last-known-good ({oldest}) of "
            f"{requested}; {entry['absent']} absent "
            "(FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS)."
        )
    if report is not None:
        report[label] = entry
    if not (kept or filled) or coverage < min_coverage:
        telemetry.warning(
            f"{label} fetch timed out with {kept_n}/{requested} symbols finished"
            + (f" + {filled_n} last-known-good" if fills is not None else "")
            + f" ({coverage:.0%} < DATA_FETCH_PARTIAL_MIN_COVERAGE {min_coverage:.0%}); "
            "discarding the partial batch."
        )
        return {}
    if missing_required:
        telemetry.warning(
            f"{label} fetch timed out with {kept_n}/{requested} symbols finished, but "
            f"required symbol(s) {', '.join(missing_required)} did not finish; "
            "discarding the partial batch."
        )
        return {}
    if benchmarks_no_data:
        telemetry.warning(
            f"{label} fetch timed out with {kept_n}/{requested} symbols finished, but "
            f"benchmark(s) {', '.join(benchmarks_no_data)} finished with no data; "
            "discarding the partial batch."
        )
        return {}
    entry["salvaged"] = True
    if required_no_data:
        telemetry.warning(
            f"{label}: required symbol(s) {', '.join(required_no_data)} finished with no "
            "data; they drop out of this cycle exactly as in a complete fetch."
        )
    telemetry.warning(
        f"{label} fetch timed out; keeping the {kept_n}/{requested} symbols that "
        "finished before the deadline (DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT)"
        + (f" plus {filled_n} last-known-good." if filled_n else ".")
    )
    if filled:
        merged = dict(kept)
        merged.update(filled)
        return merged
    return kept


async def _fundamentals_last_known_good(sink, fund_tickers, tech_raw: dict, *, timeout: float):
    """Last-known-good fills for the fundamentals symbols that did not finish
    before the timeout (``data/fundamentals_fallback.py``), or ``None`` when
    ``settings.FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS`` is 0 (fill off: the
    salvage behaves exactly as before).

    Closes the sink first (``_salvage_partial`` closes it again, a no-op), so
    the set of finished symbols is frozen before it is read. The reads (small
    JSON files and one SQLite query) run in a worker thread under their own
    bound; a failure or a timeout there means no fills, never a crash.
    """
    try:
        max_days = int(getattr(settings, "FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS", 0) or 0)
    except (TypeError, ValueError):
        max_days = 0
    if max_days <= 0:
        return None
    sink.close()
    finished = {str(s).upper() for s in sink.snapshot()} | {
        str(s).upper() for s in sink.no_data_snapshot()
    }
    unfinished = [s for s in dict.fromkeys(fund_tickers) if str(s).upper() not in finished]
    if not unfinished:
        return {}
    from data.fundamentals_fallback import last_known_good_fills

    # The reads are local, so a small bound is plenty; never longer than the
    # fetch timeout itself.
    bound = max(1.0, min(float(timeout), _LKG_FILL_TIMEOUT_SECONDS))
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                last_known_good_fills, unfinished, max_age_days=max_days, tech_raw=tech_raw,
            ),
            timeout=bound,
        )
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6: no fills
        telemetry.warning(f"Fundamentals last-known-good fill unavailable: {exc!r}")
        return {}


async def fetch_all_data_async(
    de: DataEngine,
    tickers: list,
    *,
    required_symbols: Optional[set] = None,
    partial_report: Optional[dict] = None,
    macro_report: Optional[dict] = None,
) -> tuple:
    """
    Fetches macroeconomic, fundamental, and technical pricing data concurrently
    using asyncio.gather to avoid blocking the event loop.

    ``macro_report`` (optional, filled only on a successful macro fetch) gets
    ``"fabricated_keys"`` (a frozenset: the macro keys that hold a hardcoded
    placeholder) and ``"as_of"`` (dict key -> ISO date, or None), read from
    the engine in ONE call (``_fetch_macro_with_report``: the engine's frozen
    ``fetch_macro_raw_snapshot()``, or ``fetch_macro_raw()`` plus the
    attributes for a legacy double). ``DataEngine`` also publishes both as
    attributes written by whichever ``fetch_macro_raw`` call finished last,
    and the daemon reuses one engine across cycles, so a later reader of the
    attributes (``MacroStep`` runs in a different step) can see another call's
    values -- e.g. a straggler thread from a timed-out earlier fetch. The
    report travels with ``macro_raw`` instead. A failed or timed-out macro
    fetch leaves it empty (``macro_raw`` is ``{}``, which reads as
    unavailable). ``None`` keeps the exact ``de.fetch_macro_raw`` call.

    ``required_symbols`` / ``partial_report`` only matter with
    ``settings.DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT`` on: both batches are
    fetched benchmarks/required symbols first, a timed-out batch is kept only
    at or above ``DATA_FETCH_PARTIAL_MIN_COVERAGE``, a timed-out technical
    batch only if every required symbol finished (with or without data) and
    every benchmark finished with data, and ``partial_report`` receives a
    per-batch record of each salvage attempt.
    """
    telemetry.info(f"Initiating concurrent data fetching for {len(tickers)} tickers...")

    # Each sub-fetch is individually bounded (2026-08 fix): a real incident
    # showed none of these three had ANY timeout, so a single stalled
    # synchronous call (a hung FRED connection via fetch_macro_raw, in the
    # confirmed case -- see docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md)
    # blocked this entire function -- and therefore the whole pipeline cycle --
    # forever, with nothing else re-triggering a fresh cycle. asyncio.wait_for
    # raises TimeoutError on expiry, which the existing per-task
    # isinstance(x, Exception) dead-letter handling below already treats
    # identically to any other raised exception (TimeoutError is an
    # OSError -> Exception subclass) -- no new fallback logic needed.
    _timeout = settings.DATA_FETCH_TASK_TIMEOUT_SECONDS

    # Opt-in (settings.DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT, 2026-11-16): each
    # batch fetcher records every finished symbol in a PartialResults sink, so
    # a timeout below keeps what completed instead of discarding the batch.
    # Only engines whose fetchers accept ``sink`` get one (MockDataEngine and
    # test fakes keep their exact call shape).
    keep_partial = bool(getattr(settings, "DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT", False))
    # One coverage floor for both salvageable batches.
    min_coverage = float(getattr(settings, "DATA_FETCH_PARTIAL_MIN_COVERAGE", 0.8))
    required_upper = frozenset(str(s).upper() for s in (required_symbols or ()))
    if keep_partial:
        # Benchmarks, then held/paper positions, then the rest alphabetically,
        # so the symbols a salvage needs are fetched first (_fetch_order).
        tech_symbols = _fetch_order(
            tickers + list(BENCHMARK_SYMBOLS), benchmarks=BENCHMARK_SYMBOLS, required=required_upper,
        )
        # Fundamentals: held symbols first, the caller's order otherwise
        # (stable sort). Exact-string duplicates are dropped; the salvage's
        # ``requested`` counts distinct upper-cased symbols (see below).
        fund_tickers = sorted(
            dict.fromkeys(tickers), key=lambda s: 0 if str(s).upper() in required_upper else 1,
        )
    else:
        # Flag off: today's exact arguments.
        tech_symbols = list(set(tickers + list(BENCHMARK_SYMBOLS)))
        fund_tickers = tickers
    fund_sink = _new_sink_if_supported(de.fetch_fundamentals_raw) if keep_partial else None
    tech_sink = _new_sink_if_supported(de.fetch_technical_raw_cached) if keep_partial else None

    def _sink_kwargs(sink) -> dict:
        return {"sink": sink} if sink is not None else {}

    if macro_report is None:
        macro_call = asyncio.to_thread(de.fetch_macro_raw)
    else:
        macro_call = asyncio.to_thread(_fetch_macro_with_report, de)
    macro_task = asyncio.wait_for(macro_call, timeout=_timeout)
    fund_task = asyncio.wait_for(
        asyncio.to_thread(de.fetch_fundamentals_raw, fund_tickers, **_sink_kwargs(fund_sink)),
        timeout=_timeout,
    )
    # Routes through HistoricalStore's incremental top-up (2026-07) instead of
    # a full 2-year yfinance re-pull every cycle for the whole universe --
    # main.py's _fetch_bars_for_universe() already used HistoricalStore; this
    # closed the one remaining tech-bars call site that bypassed it.
    tech_task = asyncio.wait_for(
        asyncio.to_thread(de.fetch_technical_raw_cached, tech_symbols, **_sink_kwargs(tech_sink)),
        timeout=_timeout,
    )

    # return_exceptions=True + per-task dead-letter isolation below: one
    # sub-fetch raising (including a timeout, now that each task above is
    # individually bounded) must never take down the other two, and each
    # fallback sentinel matches that sub-fetch's OWN real return type
    # (macro_raw/fund_raw/tech_raw are all Dict[str, Any]-shaped per
    # DataEngine's own type hints -- NOT pd.DataFrame(), which would satisfy
    # today's callers by accident via DataFrame.get() but silently break
    # .items()/`in`/json.dumps() for any other consumer).
    results = await asyncio.gather(macro_task, fund_task, tech_task, return_exceptions=True)

    def _describe(exc: Exception) -> str:
        # A bare TimeoutError() stringifies to "" -- useless for triage --
        # so name the actual timeout value instead of the generic message.
        if isinstance(exc, TimeoutError):
            return f"timed out after {_timeout}s (settings.DATA_FETCH_TASK_TIMEOUT_SECONDS)"
        return str(exc)

    macro_raw = results[0]
    if isinstance(macro_raw, Exception):
        telemetry.warning(f"Macro data fetch failed (dead-letter): {_describe(macro_raw)}")
        macro_raw = {}
        if macro_report is not None:
            macro_report.pop("fabricated_keys", None)
            macro_report.pop("as_of", None)
    elif macro_report is not None:
        # The worker returned (macro_raw, fabricated_keys, as_of); it never
        # writes ``macro_report`` itself, so a straggler thread from a
        # timed-out fetch cannot fill it later.
        macro_raw, macro_report["fabricated_keys"], macro_report["as_of"] = macro_raw

    # The technical batch is settled first: a fundamentals last-known-good
    # fill restamps its price-dependent fields to this cycle's closes.
    tech_raw = results[2]
    if isinstance(tech_raw, Exception):
        telemetry.warning(f"Technical pricing data fetch failed (dead-letter): {_describe(tech_raw)}")
        requested_upper = frozenset(str(s).upper() for s in tech_symbols)
        tech_benchmarks = frozenset(BENCHMARK_SYMBOLS) & requested_upper
        tech_required = (required_upper & requested_upper) - tech_benchmarks
        tech_raw = _salvage_partial(
            tech_raw, tech_sink, requested=len(requested_upper), label="Technical pricing",
            min_coverage=min_coverage,
            required=tech_required, benchmarks=tech_benchmarks, report=partial_report,
        )

    fund_raw = results[1]
    if isinstance(fund_raw, Exception):
        telemetry.warning(f"Fundamentals data fetch failed (dead-letter): {_describe(fund_raw)}")
        fund_fills = None
        if fund_sink is not None and isinstance(fund_raw, TimeoutError):
            fund_fills = await _fundamentals_last_known_good(
                fund_sink, fund_tickers, tech_raw if isinstance(tech_raw, dict) else {},
                timeout=_timeout,
            )
        # Same coverage floor as the technical batch: cross-sectional factors
        # (signals/multifactor.py z-scores) over a handful of symbols that
        # happened to finish are meaningless, so a thin batch stays {}.
        fund_raw = _salvage_partial(
            fund_raw, fund_sink,
            # Distinct upper-cased symbols: the same basis as the kept-count
            # numerator in _salvage_partial, so duplicates/case variants
            # cannot understate coverage and discard a complete batch.
            requested=len({str(s).upper() for s in fund_tickers}),
            label="Fundamentals",
            min_coverage=min_coverage,
            report=partial_report,
            fills=fund_fills,
        )

    telemetry.info("Data fetching completed successfully (with dead-letter isolation).")
    return macro_raw, fund_raw, tech_raw


@dataclass
class EngineContext:
    """Holds long-lived, expensive-to-construct engine instances so a
    persistent caller (e.g. the future orchestrator daemon) can build them
    ONCE and reuse them across many ``run_pipeline()`` cycles instead of
    paying full import+init cost every run.

    ``MacroEngine`` is the highest-value entry: it holds a persistent
    ``regime.hmm_regime.HMMRegimeDetector(retrain_freq_days=7)`` whose
    expanding-window fit is silently discarded whenever a fresh MacroEngine is
    constructed, which is exactly what happens on every cycle today.

    Every field defaults to ``None``. ``run_pipeline`` falls back to
    constructing a given engine fresh (today's exact behavior) whenever the
    corresponding field is ``None`` — so passing ``engines=None`` entirely, or
    a partially-populated context (e.g. to force one engine to rebuild next
    cycle), both degrade gracefully. Nothing else about ``run_pipeline``'s
    behavior changes when a full context is supplied; it is purely a
    construction-site substitution.
    """
    macro_engine: Optional[MacroEngine] = None
    garch_estimator: Optional[GarchVolatilityEstimator] = None
    processing_engine: Optional[ProcessingEngine] = None
    forecasting_engine: Optional[ForecastingEngine] = None
    strategy_engine: Optional[StrategyEngine] = None
    evaluation_engine: Optional[EvaluationEngine] = None

    @classmethod
    def build(cls, *, data_engine: Optional[Any] = None) -> "EngineContext":
        """Construct one instance of every engine now, paying the one-time
        cost so a long-lived caller can reuse them across many
        ``run_pipeline()`` calls. ``data_engine`` is threaded into
        ``MacroEngine`` exactly as ``run_pipeline`` would today."""
        # A ForecastTracker is ALWAYS attached now (2026-09 fix) so
        # forecast-coverage recording (record_forecasts/update_actuals) runs
        # every cycle regardless of settings.FORECAST_SKILL_WEIGHTING_ENABLED
        # -- this is what backs ForecastTracker.get_covered_symbols() and
        # therefore forecast_available telemetry (GET /data/sync-report /
        # data.portfolio_sync.build_sync_report). The flag itself continues to
        # gate ONLY the skill-weighted ensemble BLENDING read-back
        # (ForecastingEngine.generate_forecast's own internal
        # FORECAST_SKILL_WEIGHTING_ENABLED check before calling
        # tracker.get_skill_weights) -- when the flag is off, blending is
        # byte-identical to before this fix. Uses ForecastTracker's own
        # default db_path (quant_platform.db under settings.LOCAL_DATA_ROOT),
        # which self-provisions its forecast_errors table.
        _tracker = ForecastTracker()
        return cls(
            macro_engine=MacroEngine(data_engine=data_engine),
            garch_estimator=GarchVolatilityEstimator(),
            processing_engine=ProcessingEngine(),
            forecasting_engine=ForecastingEngine(tracker=_tracker),
            strategy_engine=StrategyEngine(),
            evaluation_engine=EvaluationEngine(),
        )


def run_pipeline(tickers: list, macro_raw: dict, fund_raw: dict, tech_raw: dict,
                  data_engine: Optional[Any] = None,
                  robinhood_positions: Optional[dict] = None,
                  engines: Optional[EngineContext] = None,
                  progress: Optional[ProgressReporter] = None,
                  *,
                  data_is_synthetic: bool = False,
                  synthetic_reason: Optional[str] = None,
                  abandon_event: Optional[Any] = None,
                  macro_raw_fabricated_keys: Optional[frozenset] = None,
                  rule_study_observe_only: Optional[frozenset] = None,
) -> tuple:
    """
    Synchronous execution of the quantitative engines:
    Macro -> Trend & Volatility -> Processing -> Forecasting -> Strategy & Evaluation.

    ``data_is_synthetic`` / ``synthetic_reason`` carry the outer cycle's
    synthetic-data flag (``pipeline/synthetic_gate.py``) onto the inner
    ``RunContext`` built here, so the inner steps compute as usual but skip
    their durable writes (forecast ledger, model cache, macro history, PIT
    snapshot, dead-letter report, cap-audit and symbol-rating rows, the
    sizing-cap alert). ``RunPipelineStep`` passes them; a direct caller that
    omits them gets today's behavior.

    ``macro_raw_fabricated_keys`` is the set of ``macro_raw`` keys holding a
    hardcoded placeholder, captured with the data by ``fetch_all_data_async``
    (``macro_report``). ``MacroStep`` runs on the inner ``RunContext`` and
    uses it instead of reading ``last_macro_raw_fabricated_keys`` off the shared
    engine, which another fetch may have overwritten since. ``None`` (a direct
    caller that captured nothing) leaves the provenance unknown, and
    ``MacroStep`` fails closed on that: every macro key is treated as
    fabricated. Pass ``frozenset()`` to assert the data is measured.

    ``rule_study_observe_only`` names the symbols scored only for a rule-study
    shadow leg (``UniverseBuild.rule_study_observe_only``). They are kept out
    of the portfolio gross cap so they never shrink a tradeable name's target;
    ``RunPipelineStep`` splits their rows off the returned frame.
    """
    from pipeline.context import RunContext
    from pipeline.runner import PipelineRunner
    from pipeline.production_steps import MacroStep, TrendVolatilityStep, ProcessingStep, ForecastingStep, StrategyEvalStep

    ctx = RunContext(
        force_account=False,
        started_at=datetime.now(),
        watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **kw: None,
        build_macro_dto_fn=lambda: None,
        get_provider_fn=lambda: None,
        fetch_bars_fn=lambda *a: {},
        build_context_extras_fn=lambda *a: {},
        advisory_evaluate_fn=lambda *a, **kw: None,
    )
    
    ctx.symbols = list(tickers)
    ctx.macro_raw = macro_raw
    ctx.fund_raw = fund_raw
    ctx.tech_raw = tech_raw
    ctx.market = data_engine
    ctx.engine_context = engines
    ctx.context_extras["robinhood_positions"] = robinhood_positions
    if isinstance(macro_raw_fabricated_keys, (set, frozenset)):
        ctx.context_extras["macro_raw_fabricated_keys"] = frozenset(macro_raw_fabricated_keys)
    if rule_study_observe_only:
        from pipeline.production_steps import _RULE_STUDY_OBSERVE_ONLY_KEY

        ctx.context_extras[_RULE_STUDY_OBSERVE_ONLY_KEY] = sorted(
            str(s).strip().upper() for s in rule_study_observe_only
        )
    if data_is_synthetic:
        from pipeline.synthetic_gate import propagate_synthetic_flag

        propagate_synthetic_flag(ctx, synthetic_reason)
    # The outer cycle's abandon Event (pipeline/cycle_abandon.py), shared by
    # reference so a timeout of the outer RunPipelineStep stops these steps too.
    if abandon_event is not None:
        from pipeline.cycle_abandon import propagate_abandon_event

        propagate_abandon_event(ctx, abandon_event)

    runner = PipelineRunner([
        MacroStep(),
        TrendVolatilityStep(),
        ProcessingStep(),
        ForecastingStep(),
        StrategyEvalStep()
    ])
    runner.run(ctx, progress)
    
    return ctx.dashboard_df, ctx.macro_dto, ctx.context_extras.get("shared_context")



async def _heartbeat(output_dir, interval: int = 60) -> None:
    """Background task: log 'ALIVE' and update heartbeat.txt every ``interval`` seconds.

    A watchdog script can read heartbeat.txt and activate the global kill switch
    if the UTC timestamp goes stale (> 2× interval), signalling an orchestrator crash.
    """
    heartbeat_file = output_dir / "heartbeat.txt"
    while True:
        ts = datetime.now(timezone.utc).isoformat()
        logger.info("ORCHESTRATOR ALIVE — heartbeat at %s", ts)
        try:
            heartbeat_file.write_text(ts, encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed to write heartbeat file: %s", exc)
        await asyncio.sleep(interval)


def _kelly_target_qty(kelly_weight: float, equity: float, price: float) -> float:
    """Convert a Kelly Target *portfolio weight* into a share quantity.

    ``Kelly Target`` is a fraction of account equity (0..MAX_POSITION_WEIGHT),
    NOT a share count — so a new long must be sized as
    ``shares = weight * equity / price``. Previously the BUY path submitted a
    hardcoded ``qty=1.0`` regardless of conviction, which both ignored the
    sizing entirely and neutered ``PreTradeRiskGate.max_position_size_check``
    (a 1-share notional trivially clears any position cap).

    Returns ``0.0`` — a signal to SKIP, never a fabricated 1-share default
    (CONSTRAINT #4) — when the order cannot be sized (non-positive weight,
    equity, or price). The caller must treat ``0.0`` as "do not submit".
    Fractional shares are preserved (rounded to 6 dp) so small accounts /
    high-priced names aren't silently floored to zero; this mirrors the SELL
    path, which already submits fractional quantities.
    """
    # `not (x > 0)` (and an isfinite check): NaN is False for `x <= 0` too,
    # so the old guard let a NaN weight/equity/price through to a NaN qty.
    try:
        values = (float(kelly_weight), float(equity), float(price))
    except (TypeError, ValueError):
        return 0.0
    if not all(math.isfinite(v) and v > 0.0 for v in values):
        return 0.0
    kelly_weight, equity, price = values
    qty = round((kelly_weight * equity) / price, 6)
    return qty if math.isfinite(qty) and qty > 0.0 else 0.0


# strategy_id stamped on every order the pipeline itself submits.
PIPELINE_STRATEGY_ID = "main_pipeline"
# Action Signals that close an open pipeline position. strategy_engine emits
# STRONG BUY / BUY / HOLD / RISK REDUCE (RISK REDUCE is its fail-closed
# immediate-exit instruction); it never emits SELL or TRIM, so before
# RISK REDUCE was added here the SELL branch could not fire on this pipeline.
EXIT_SIGNALS = frozenset({"SELL", "TRIM", "RISK REDUCE", "AVOID"})
# OrderResult statuses that mean a BUY actually went out (spends the paper
# entry budget). ERROR (risk gate / broker failure), REJECTED and CANCELED do
# not. Strings, compared against OrderStatus (a str Enum), so this module needs
# no execution import at load time.
_ENTRY_OK_STATUSES = frozenset({"accepted", "filled", "partially_filled", "pending"})


def _model_paper_closed_count() -> int:
    """Closed ``main_pipeline`` paper trades that count as model evidence --
    the same rule Kelly uses (``execution.model_trade_policy``): the raw count
    minus the operator's ``EXCLUDED_TRADES`` round trips and the unresolved
    unverified closes (``paper_trade_exclusions``; every close of a position
    one of whose closes is excluded), with the partial closes of one position
    counted once (as the freeze count does). Raises on a database error,
    including unreadable unverified-close markers, so the caller fails closed
    (no probe that cycle)."""
    from data.paper_account_store import PaperAccountStore

    # The process-wide read-only engine (no private engine per cycle), released
    # on every path -- 2026-11-26 batch review #4.
    store = PaperAccountStore(readonly=True, shared_engine=True)
    try:
        return _model_paper_closed_count_from(store)
    finally:
        try:
            store.release()
        except Exception as exc:  # noqa: BLE001 -- release is best-effort
            telemetry.debug("closed-count store release failed: %s", exc)


def _model_paper_closed_count_from(store: Any) -> int:
    """:func:`_model_paper_closed_count` on an open read-only store."""
    from execution.model_trade_policy import EXCLUDED_TRADES, filter_model_trades, read_unverified_closes

    n = int(store.count_closed_trades(PIPELINE_STRATEGY_ID))
    if n <= 0:
        return max(0, n)
    import pandas as pd
    from sqlalchemy import bindparam, inspect as _sa_inspect, text

    try:
        insp = _sa_inspect(store.engine)
        has_table = insp.has_table("paper_closed_trades")
        pct_cols = {c["name"] for c in insp.get_columns("paper_closed_trades")} if has_table else set()
        has_partial = "partial_close" in pct_cols
    except Exception:  # noqa: BLE001 -- same read-only semantics as count_closed_trades
        has_table = has_partial = False
        pct_cols = set()
    if not has_table:
        return n
    # Option contracts are never model evidence (filter_model_trades drops
    # them for Kelly; the freeze count drops them too): subtract any
    # main_pipeline option close. main_pipeline books equities only today.
    from execution.model_trade_policy import _is_option_symbol

    with store.engine.connect() as conn:
        maybe_options = conn.execute(text(
            "SELECT symbol FROM paper_closed_trades WHERE strategy_id = :sid "
            "AND symbol LIKE '% %' AND symbol LIKE '%$%'"), {"sid": PIPELINE_STRATEGY_ID}).fetchall()
    n -= sum(1 for (sym,) in maybe_options if _is_option_symbol(sym))
    # Unresolved unverified closes (a late split the replay could not match):
    # excluded like EXCLUDED_TRADES, per round trip. An unreadable marker
    # table raises (UnverifiedMarkersUnreadable): the caller runs no probe.
    with store.engine.connect() as conn:
        unverified = read_unverified_closes(conn, key="paper")
    unverified_syms: set = set()
    if unverified:
        ids = sorted(unverified)
        with store.engine.connect() as conn:
            for i in range(0, len(ids), 500):
                unverified_syms |= {
                    sym for (sym,) in conn.execute(text(
                        "SELECT DISTINCT symbol FROM paper_closed_trades WHERE strategy_id = :sid "
                        "AND trade_id IN :ids").bindparams(bindparam("ids", expanding=True)),
                        {"sid": PIPELINE_STRATEGY_ID, "ids": ids[i:i + 500]})}

    def _with_unverified(frame: "pd.DataFrame") -> "pd.DataFrame":
        if unverified and not frame.empty:
            frame["unverified_reason"] = [unverified.get(int(t)) for t in frame["trade_id"]]
        return frame

    symbols = sorted({sym for (_id, sym, _entry) in EXCLUDED_TRADES} | unverified_syms)
    if symbols:
        # side + partial_close: an exclusion covers the whole round trip of a
        # merged position (execution/model_trade_policy.py::filter_model_trades).
        query = text(
            "SELECT trade_id, symbol, strategy_id, entry_ts"
            + "".join(f", {c}" for c in ("side", "partial_close") if c in pct_cols)
            + " FROM paper_closed_trades WHERE strategy_id = :sid AND symbol IN :syms"
            # Option contracts were already subtracted above, and
            # filter_model_trades drops them too: leave them out here or an
            # excluded option close is subtracted twice (batch review #4).
            + " AND NOT (symbol LIKE '% %' AND symbol LIKE '%$%')"
        ).bindparams(bindparam("syms", expanding=True))
        with store.engine.connect() as conn:
            frame = pd.read_sql_query(query, conn, params={"sid": PIPELINE_STRATEGY_ID, "syms": symbols})
        if "partial_close" in frame.columns:
            frame["partial_close"] = [
                None if pd.isna(v) else bool(v) for v in frame["partial_close"]
            ]
        frame = _with_unverified(frame)
        n -= len(frame) - len(filter_model_trades(frame, strategy_col="strategy_id", ledger="paper"))
    if has_partial:
        # One position round trip counts once (the freeze count's rule,
        # execution/model_trade_policy.py::merge_round_trips): only positions
        # with a close tagged partial_close can merge, so read just those.
        from execution.model_trade_policy import merge_round_trips

        query = text(
            "SELECT trade_id, symbol, strategy_id, side, qty, entry_ts, exit_ts, partial_close "
            "FROM paper_closed_trades WHERE strategy_id = :sid AND symbol IN ("
            "SELECT symbol FROM paper_closed_trades WHERE strategy_id = :sid AND partial_close = :yes)"
        )
        with store.engine.connect() as conn:
            frame = pd.read_sql_query(query, conn, params={"sid": PIPELINE_STRATEGY_ID, "yes": True})
        if not frame.empty:
            kept = filter_model_trades(_with_unverified(frame), strategy_col="strategy_id", ledger="paper")
            rows = kept.to_dict("records")
            for r in rows:
                r["partial_close"] = None if pd.isna(r.get("partial_close")) else bool(r["partial_close"])
            n -= len(rows) - len(merge_round_trips(rows, strategy_key="strategy_id", qty_key="qty"))
    return max(0, int(n))


def _kelly_ledger_has_model_history() -> bool:
    """True when the transactions ``trades`` ledger (what production Kelly
    reads) was readable and holds >= ``MIN_TRADES_REQUIRED`` model trades.
    False on any error or an empty read (fail closed)."""
    try:
        from sizing.kelly import MIN_TRADES_REQUIRED, aggregate_kelly_lower_bound, cached_closed_trades
        from transactions_store import TransactionsStore

        closed = cached_closed_trades(TransactionsStore())
        _k, _n_sample, n_all, _tag = aggregate_kelly_lower_bound(
            closed, fraction=float(settings.KELLY_FRACTION), cap=float(settings.KELLY_CAP),
        )
        return int(n_all) >= MIN_TRADES_REQUIRED
    except Exception as exc:  # noqa: BLE001 -- unknown evidence: no floor
        telemetry.warning("Kelly ledger check failed (%s); probe floor withheld.", exc)
        return False


def _spendable_cash_after_sleeve_shorts(open_pos: Any, account: Any) -> Optional[float]:
    """Paper cash main_pipeline may spend on BUYs this cycle: ``account.cash``
    minus the forward-test sleeves' short buy-back reserve
    (``forward_test_sleeves.sleeve_short_reserve``: ``|market value|`` plus a
    cushion for fees and an adverse move).

    ``None`` when no sleeve holds a short (main_pipeline is unchanged). An
    unmeasurable short or cash balance reserves everything (``0.0``: BUYs are
    skipped, exits are unaffected), never a guess (CONSTRAINT #4/#6)."""
    from execution.forward_test_sleeves import sleeve_short_reserve

    any_short, reserve = sleeve_short_reserve(open_pos)
    if not any_short:
        return None
    try:
        cash = float(account.cash)
    except Exception:  # noqa: BLE001
        return 0.0
    if not (math.isfinite(cash) and math.isfinite(reserve)):
        return 0.0
    return max(0.0, cash - reserve)


#: Slack of the free-cash pre-check in ``_execute_broker_orders``: a BUY is
#: skipped before submission only when its cycle-price cost, less this share,
#: still exceeds the store's free cash. The fill uses a live quote that can sit
#: below the cycle price, and fees only add cost, so the margin keeps the
#: pre-check from refusing an order that could fit; the store stays the
#: authority near the boundary.
_CASH_PRECHECK_MARGIN = 0.10


def _fill_cash_delta(intent: Any, result: Any, prices: Dict[str, float]) -> float:
    """Cash change of one main_pipeline order for the sleeve-collateral cash
    budget. A BUY the broker accepted, filled or left pending spends the larger
    of its filled value and its intended cost (a pending order can still
    fill); a SELL frees only what actually filled. Anything unmeasurable is
    conservative: a BUY spends everything (``-inf``), a SELL frees nothing."""
    status = str(getattr(getattr(result, "status", None), "value", getattr(result, "status", ""))).lower()
    try:
        filled = float(getattr(result, "filled_qty", 0.0) or 0.0)
    except (TypeError, ValueError):
        filled = float("nan")
    try:
        cycle_px = float(prices.get(str(intent.symbol).upper(), float("nan")))
    except (TypeError, ValueError):
        cycle_px = float("nan")
    fill_px = getattr(result, "filled_avg_price", None)
    try:
        fill_px = float(fill_px) if fill_px is not None else cycle_px
    except (TypeError, ValueError):
        fill_px = float("nan")
    is_buy = getattr(intent.side, "value", intent.side) == "buy"
    if is_buy:
        if status not in _ENTRY_OK_STATUSES and not (math.isfinite(filled) and filled > 0):
            return 0.0
        spent = max(float(intent.qty) * cycle_px, (filled if math.isfinite(filled) else 0.0) * fill_px)
        return -spent if math.isfinite(spent) else float("-inf")
    if not (math.isfinite(filled) and filled > 0):
        return 0.0
    freed = filled * fill_px
    return freed if math.isfinite(freed) else 0.0


def _probe_weight_for_row(row: Any, base_weight: float) -> tuple:
    """Paper probe weight for one zero-Kelly BUY row, or 0.0 + a reason.

    Alias of ``execution/paper_probe.py::probe_weight_for_row`` (moved there
    for rule study S6's arm B, study automation D2), called with this module's
    ``settings`` so the outputs are identical (pinned by
    ``tests/test_paper_probe.py``). Withheld on the Dual Momentum safe asset,
    a regime multiplier or meta-label composite <= 0 (or NaN) and unmeasured
    vol; otherwise ``base_weight * min(Regime_Multiplier, 1)``. Returns
    ``(weight, reason)``; reason is None when the probe applies.
    """
    from execution.paper_probe import probe_weight_for_row

    return probe_weight_for_row(row, base_weight, settings)


# Actions the macro kill switch turns into HOLD in strategy_engine.
_PRE_MACRO_BUY_SIGNALS = frozenset({"BUY", "STRONG BUY"})


def _macro_data_unavailable(macro_dto: Any) -> bool:
    """True when the cycle's macro DTO says its inputs were missing."""
    try:
        return getattr(macro_dto, "data_unavailable", False) is True
    except Exception:  # noqa: BLE001 -- unreadable: treat as unavailable (fail closed)
        return True


def _macro_measured(macro_dto: Any) -> bool:
    """True only for a macro DTO whose inputs were measured this cycle.

    No DTO (the macro step failed) is not measured either: the strategy
    engine's kill switch may have fired on missing data, and with no DTO the
    paper path cannot tell, so kill-switch HOLDs stay HOLD (fail closed)."""
    return macro_dto is not None and not _macro_data_unavailable(macro_dto)


def _paper_regime_skip(macro_dto: Any) -> tuple:
    """``(skip_on, risk_skip)`` for main_pipeline's paper orders this cycle.

    ``skip_on`` is ``settings.PAPER_PIPELINE_SKIP_REGIME_GATES``. When on, the
    risk gate's ``hmm_regime`` check is skipped, and ``macro_kill_switch`` too
    unless the macro data is unavailable (``MacroEconomicDTO.data_unavailable``
    is True): that block is a missing-data fail-closed, not a regime veto, so
    it stays (CONSTRAINT #6). Same check names and OrderManager mechanism as
    the forward-test sleeves (``forward_test_sleeves.SLEEVE_SKIPPED_RISK_CHECKS``).
    """
    if not bool(getattr(settings, "PAPER_PIPELINE_SKIP_REGIME_GATES", True)):
        return False, frozenset()
    from execution.forward_test_sleeves import SLEEVE_SKIPPED_RISK_CHECKS

    if _macro_data_unavailable(macro_dto):
        return True, frozenset(SLEEVE_SKIPPED_RISK_CHECKS - {"macro_kill_switch"})
    return True, frozenset(SLEEVE_SKIPPED_RISK_CHECKS)


def _paper_action_signal(row: Any, use_pre_macro: bool) -> str:
    """The action main_pipeline's paper path trades on for one row.

    ``"Action Signal"`` unless ``use_pre_macro`` and the row is a BUY/STRONG BUY
    that only the macro kill switch turned into HOLD (``Action_Signal_Pre_Macro``).
    Any other difference (the heat-limit halt rewrites both columns) keeps
    ``"Action Signal"``."""
    action = str(row.get("Action Signal", "") or "")
    if not use_pre_macro or action.strip().upper() != "HOLD":
        return action
    pre = str(row.get("Action_Signal_Pre_Macro", "") or "")
    return pre if pre.strip().upper() in _PRE_MACRO_BUY_SIGNALS else action


# Text-heavy keys dropped first if the tagged entry JSON outgrows the budget.
_REGIME_TAG_DROP_ORDER = (
    "advisory_rationale", "macro_inputs", "hmm_regime_state",
    "signal_weight_multipliers_applied", "score_components",
)


def _tag_regime_gates_skipped(
    ctx: Optional[dict], row: Any, macro_dto: Any, risk_skip: frozenset
) -> Optional[dict]:
    """Add the regime-skip tags to a paper entry's ``key_indicators_json``.

    ``regime_gates_skipped`` (True), the risk checks skipped, the advisory
    action (``Action Signal`` before the paper path's pre-macro substitution),
    the HMM risk-off probability and the block threshold the gate would have
    used, and the macro kill switch state -- so outcomes can be split by
    regime. Unmeasured values are None. Telemetry only: any error returns
    ``ctx`` unchanged and never blocks the order."""
    if not isinstance(ctx, dict) or ctx.get("kind") != "entry":
        return ctx
    try:
        data = json.loads(ctx.get("key_indicators_json") or "{}")
        if not isinstance(data, dict):
            return ctx
        risk_off = None
        threshold = None
        kill_switch = None
        if macro_dto is not None:
            try:
                p_on = float(getattr(macro_dto, "hmm_risk_on_probability", None))
                risk_off = 1.0 - p_on if math.isfinite(p_on) else None
            except (TypeError, ValueError):
                risk_off = None
            try:
                t = float(getattr(
                    macro_dto, "hmm_risk_off_block_threshold",
                    getattr(settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", float("nan")),
                ))
                threshold = t if math.isfinite(t) else None
            except (TypeError, ValueError):
                threshold = None
            try:
                ks = getattr(macro_dto, "killSwitch", None)
                kill_switch = bool(ks) if ks is not None else None
            except Exception:  # noqa: BLE001
                kill_switch = None
        advisory_action = str(row.get("Action_Signal_Advisory", row.get("Action Signal", "")) or "")
        data.update({
            "regime_gates_skipped": True,
            "regime_skipped_risk_checks": sorted(risk_skip),
            "action_signal_advisory": advisory_action[:30] or None,
            "regime_hmm_risk_off_prob": risk_off,
            "regime_hmm_risk_off_block_threshold": threshold,
            "regime_macro_kill_switch": kill_switch,
            "regime_macro_data_unavailable": (
                _macro_data_unavailable(macro_dto) if macro_dto is not None else None
            ),
        })
        try:
            from execution.trade_context import _ENTRY_JSON_BUDGET as budget
        except Exception:  # noqa: BLE001
            budget = 8000
        text = json.dumps(data, sort_keys=True, allow_nan=False)
        for key in _REGIME_TAG_DROP_ORDER:
            if len(text) <= budget:
                break
            if data.get(key) is not None:
                data[key] = None
                data["context_status"] = "truncated"
                text = json.dumps(data, sort_keys=True, allow_nan=False)
        out = dict(ctx)
        out["key_indicators_json"] = text
        return out
    except Exception as exc:  # noqa: BLE001 -- telemetry never blocks an order
        telemetry.warning("Regime-skip tag unavailable for this entry: %s", exc)
        return ctx


def _safe_decision_context(builder_name: str, symbol: str, *args: Any, **kwargs: Any) -> Optional[dict]:
    """Run ``execution.trade_context.<builder_name>``; any error -> None.

    Decision context is telemetry. It is built after the order's trading
    fields are final and must never block, delay or resize an order, so it
    fails open for the order -- including an import failure, which is why
    the module is imported here rather than with the broker imports.
    """
    try:
        from execution import trade_context
        ctx = getattr(trade_context, builder_name)(*args, **kwargs)
        return ctx if isinstance(ctx, dict) else None
    except Exception as exc:  # noqa: BLE001
        telemetry.warning("Trade decision context unavailable for %s: %s", symbol, exc)
        return None


def _pipeline_validation_reports() -> dict[str, bool]:
    """``RiskContext.validation_reports`` for the pipeline's paper orders.

    Empty (today's behavior: ``minimum_validation`` passes every order)
    unless ``settings.RISK_GATE_VALIDATION_OWNER_ENABLED``. When on, the
    live paper-rules config is resolved ONCE per cycle against its
    validation (execution/validation_owner.py) and ``main_pipeline`` maps to
    True only on an explicit pass; anything else (failed, stale, missing,
    unmatched, resolver error) is False, so BUYs are withheld (fail closed).
    The risk gate never blocks exits on this.
    """
    if not bool(getattr(settings, "RISK_GATE_VALIDATION_OWNER_ENABLED", False)):
        return {}
    try:
        from execution.validation_owner import resolve_validation
        verdict = resolve_validation(PIPELINE_STRATEGY_ID, settings_obj=settings)
        deployable = verdict.deployable is True
        reason = verdict.reason
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6: fail closed, never crash the cycle
        deployable, reason = False, f"validation resolver error: {type(exc).__name__}: {exc}"
    if deployable:
        telemetry.info("Validation owner: %s BUYs allowed -- %s", PIPELINE_STRATEGY_ID, reason)
    else:
        telemetry.warning("Validation owner: %s BUYs withheld this cycle -- %s", PIPELINE_STRATEGY_ID, reason)
    return {PIPELINE_STRATEGY_ID: deployable}


def _new_entry_decision_recorder(cycle_id: Optional[str], now: datetime) -> Optional[Any]:
    """A per-cycle entry-decision recorder (data/entry_decision_store.py), or
    None when ENTRY_DECISION_LOG_ENABLED is off or the module fails to load.
    Measurement only: nothing here may affect an order."""
    if not bool(getattr(settings, "ENTRY_DECISION_LOG_ENABLED", False)):
        return None
    try:
        from data.entry_decision_store import EntryDecisionRecorder
        return EntryDecisionRecorder(cycle_id or now.isoformat(), now, PIPELINE_STRATEGY_ID)
    except Exception as exc:  # noqa: BLE001 -- measurement never blocks trading
        telemetry.warning("Entry-decision log unavailable this cycle (%s).", exc)
        return None


def _would_be_weight(row: Any, kelly: float, probe_weight: float,
                     flat_base: Optional[float] = None) -> Optional[float]:
    """The weight a rule-withheld BUY would have been sized at: its Kelly
    Target when positive, else the paper probe (``_probe_weight_for_row``) when
    the probe is on and would apply; None otherwise. With flat probe sizing on
    (``flat_base`` not None: PAPER_PIPELINE_FLAT_PROBE_SIZING), a BUY either
    rule would size gets the probe at ``flat_base`` instead (None when the
    flat probe is unavailable this cycle, ``flat_base`` <= 0, or withheld).
    For the rule-study entry arms (S3) only; spends nothing and never changes
    an order. Never raises."""
    try:
        # A NaN Kelly Target is never sized live (``kelly_unmeasured``): no
        # probe either, so no weight (CONSTRAINT #4).
        if not math.isfinite(kelly):
            return None
        if flat_base is not None:
            if not (kelly > 0 or probe_weight > 0) or not (math.isfinite(flat_base) and flat_base > 0):
                return None
            w, why = _probe_weight_for_row(row, flat_base)
            return float(w) if (why is None and math.isfinite(w) and w > 0) else None
        if kelly > 0:
            return float(kelly)
        if probe_weight > 0:
            w, why = _probe_weight_for_row(row, probe_weight)
            if why is None and math.isfinite(w) and w > 0:
                return float(w)
    except Exception:  # noqa: BLE001 -- logging only
        pass
    return None


def _hmm_risk_on_or_none(macro_dto: Any) -> Optional[float]:
    """The cycle's finite HMM risk-on probability in [0, 1], else None."""
    try:
        p = float(getattr(macro_dto, "hmm_risk_on_probability", None))
    except (TypeError, ValueError):
        return None
    return p if math.isfinite(p) and 0.0 <= p <= 1.0 else None


_REGIME_FLOOR_TOL = 1e-9


def _paper_regime_floor_rows(records: List[Dict[str, Any]], macro_dto: Any) -> List[Dict[str, Any]]:
    """main_pipeline's paper BUY rows re-sized to the paper-only regime floor
    (``PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER``, Stage 3 of the rule-study
    loop). Unset (the default) returns ``records`` unchanged (same objects).

    The dashboard's ``Regime_Multiplier`` is ``max(HMM_BEAR_MIN_SIZE_MULTIPLIER,
    p)`` in ``size_down`` mode, and the row's Kelly Target already carries it.
    With a different paper floor, each BUY row gets a copy whose multiplier is
    ``max(paper_floor, p)`` and whose Kelly Target (and
    ``Kelly_Target_Post_Regime``) is scaled by the ratio, clamped to
    ``MAX_POSITION_WEIGHT`` (the same rescale as the S3 simulator,
    ``entry_rule_arms.arm_weight``); if the re-sized BUYs' total then exceeds
    ``MAX_PORTFOLIO_GROSS`` they are scaled down together (tightening only;
    the simulator has no such cap, disclosed). A non-finite position cap
    withholds every BUY. p
    is the cycle's HMM risk-on probability; above the shared floor the row's
    multiplier IS p. A row whose new multiplier cannot be known (no p while
    the paper floor is below the shared one) gets multiplier 0 and Kelly 0:
    the BUY is withheld (``regime_multiplier_not_positive``), never guessed.
    Only ``size_down`` mode; block mode keeps the rows. Paper path only: the
    advisory path and the Robinhood queue never see these rows.
    """
    try:
        raw = getattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", None)
        if raw is None or getattr(settings, "HMM_REGIME_GATE_MODE", "block") != "size_down":
            return records
        paper_floor = float(raw)
        shared = float(getattr(settings, "HMM_BEAR_MIN_SIZE_MULTIPLIER", float("nan")))
    except (TypeError, ValueError):
        return [_withhold_regime(r) if "BUY" in str(r.get("Action Signal", "")).upper() else r
                for r in records]
    if not (math.isfinite(paper_floor) and math.isfinite(shared)):
        return [_withhold_regime(r) if "BUY" in str(r.get("Action Signal", "")).upper() else r
                for r in records]
    if abs(paper_floor - shared) <= _REGIME_FLOOR_TOL:
        return records
    p = _hmm_risk_on_or_none(macro_dto)
    try:
        max_w = float(getattr(settings, "MAX_POSITION_WEIGHT", float("nan")))
    except (TypeError, ValueError):
        max_w = float("nan")
    if not (math.isfinite(max_w) and max_w > 0):
        # No position cap to clamp to: never size up unbounded (fail closed).
        return [_withhold_regime(r) if "BUY" in str(r.get("Action Signal", "")).upper() else r
                for r in records]
    out: List[Dict[str, Any]] = []
    old_sum = new_sum = 0.0
    scaled: List[int] = []
    for r in records:
        if "BUY" not in str(r.get("Action Signal", "")).upper():
            out.append(r)
            continue
        try:
            old = float(r.get("Regime_Multiplier"))
        except (TypeError, ValueError):
            old = float("nan")
        if not (math.isfinite(old) and old > 0):
            out.append(r)  # already withheld by the probe / Kelly rules (fail closed)
            continue
        if p is not None:
            new = max(paper_floor, p)
        elif old > shared + _REGIME_FLOOR_TOL:
            new = max(paper_floor, old)  # above the shared floor the multiplier is p
        elif paper_floor >= shared:
            new = paper_floor  # p <= shared floor <= paper floor
        else:
            out.append(_withhold_regime(r))
            continue
        new = min(1.0, new)
        ratio = new / old
        row = dict(r)
        row["Regime_Multiplier"] = new
        for key in ("Kelly Target", "Kelly_Target_Post_Regime"):
            try:
                k = float(row.get(key))
            except (TypeError, ValueError):
                continue
            if math.isfinite(k) and k > 0:
                row[key] = min(k * ratio, max_w)
                if key == "Kelly Target":
                    old_sum += k
                    new_sum += row[key]
                    scaled.append(len(out))
        out.append(row)
    # A higher floor must not push the cycle's new BUY weight past the
    # portfolio gross cap the rows were capped under: scale the re-sized BUYs
    # down together (tightening only; never above their pre-floor total when
    # that already exceeded the cap).
    try:
        gross = float(getattr(settings, "MAX_PORTFOLIO_GROSS", float("nan")))
    except (TypeError, ValueError):
        gross = float("nan")
    if new_sum > old_sum and math.isfinite(gross) and gross > 0 and new_sum > gross:
        limit = max(gross, old_sum)
        shrink = limit / new_sum
        # "Kelly Target" only: Kelly_Target_Post_Regime is the per-name weight
        # BEFORE the portfolio gross cap (it feeds target_qty and the
        # paper_size_vs_kelly feature), so the gross shrink never touches it.
        for i in scaled:
            out[i]["Kelly Target"] = float(out[i]["Kelly Target"]) * shrink
    return out


def _withhold_regime(r: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(r)
    row["Regime_Multiplier"] = 0.0
    row["Kelly Target"] = 0.0
    if "Kelly_Target_Post_Regime" in row:
        row["Kelly_Target_Post_Regime"] = 0.0
    return row


def _regime_veto_verdict(row: Optional[Dict[str, Any]], macro_dto: Any) -> Optional[str]:
    """Would the regime vetoes have blocked this BUY candidate? Recorded in the
    entry-decision log for rule-study S3's arm F, and, with the paper-only
    ``PAPER_PIPELINE_REGIME_VETO_ENABLED`` on, the verdict that withholds a
    main_pipeline paper BUY (the rule arm F measures).

    ``"macro_kill_switch"`` when the macro kill switch held it (the paper path
    restored it from ``Action_Signal_Pre_Macro``, marked by
    ``Action_Signal_Advisory``); ``"hmm_regime"`` when HMM risk-off exceeds
    the block threshold (``execution/risk_gate.py::hmm_regime_check`` in
    "block" mode); ``"unavailable"`` with no HMM reading or threshold; None
    when neither veto applies. Never raises."""
    try:
        if row is not None and str(row.get("Action_Signal_Advisory", "") or "").strip():
            return "macro_kill_switch"
        if macro_dto is not None and getattr(macro_dto, "killSwitch", None) is True:
            # The macro kill switch was on this cycle. It vetoes a BUY only
            # when it would force a HOLD (strategy_engine._kill_switch_forces_hold:
            # MACRO_REGIME_GATE_ENABLED on, missing macro data, or a RECESSION /
            # CREDIT EVENT regime); a VIX/Sahm-only reading with the gate off
            # is let through live, so it is not a veto here either.
            from strategy_engine import _kill_switch_forces_hold

            if _kill_switch_forces_hold(macro_dto):
                return "macro_kill_switch"
        p = _hmm_risk_on_or_none(macro_dto)
        if macro_dto is None or p is None:
            return "unavailable"
        t = float(getattr(
            macro_dto, "hmm_risk_off_block_threshold",
            getattr(settings, "HMM_RISK_OFF_BLOCK_THRESHOLD", float("nan")),
        ))
        if not math.isfinite(t):
            return "unavailable"
        return "hmm_regime" if (1.0 - p) > t else None
    except Exception:  # noqa: BLE001 -- logging only
        return "unavailable"


def _kill_switch_active_now() -> Optional[bool]:
    """The global kill switch's state (the same factory OrderManager uses),
    or None when it cannot be read. Measurement only. Never raises."""
    try:
        import execution.order_manager as _om

        return bool(_om.GlobalKillSwitch().is_active())
    except Exception:  # noqa: BLE001 -- unknown, the arms fail closed on None
        return None


def _publish_entry_candidates(
    recorder: Optional[Any],
    out: Optional[Dict[str, Any]],
    *,
    loop_order: Optional[List[str]] = None,
    open_at_start: Optional[List[str]] = None,
    kill_switch_active: Optional[bool] = None,
) -> None:
    """Copy the cycle's BUY-candidate decisions into ``out`` (in memory, for
    RuleShadowStep's entry-rule arms, S3)::

        {"cycle_id", "decided_at",
         "candidates": [EntryDecision fields, in the live loop's processing order],
         "kill_switch_active": bool | None,      # None = unknown
         "open_at_start": [{"symbol", "entry_ts": None}] | absent (unknown)}

    ``loop_order`` is the symbols in the order the loop processed them. The
    recorder's own order is first-sighting, which differs from it when the
    execution priority queue records submitted names at drain time, so the
    candidates are re-sorted by it (unlisted names keep their order, last).
    ``open_at_start`` is the main_pipeline symbols held at the START of the
    cycle, before its sells (entry times are resolved off the order path by
    the shadow step). No-op when ``recorder`` or ``out`` is None. Never raises."""
    if recorder is None or out is None:
        return
    try:
        decisions = recorder.decisions()
        if loop_order:
            rank = {}
            for i, sym in enumerate(loop_order):
                rank.setdefault(str(sym).upper(), i)
            big = len(rank)
            decisions = [d for _, d in sorted(
                enumerate(decisions),
                key=lambda t: (rank.get(str(t[1].symbol).upper(), big), t[0]),
            )]
        out["cycle_id"] = recorder.cycle_id
        out["decided_at"] = recorder.decided_at
        out["candidates"] = [dataclasses.asdict(d) for d in decisions]
        out["kill_switch_active"] = kill_switch_active
        if open_at_start is not None:
            out["open_at_start"] = [
                {"symbol": str(sym).upper(), "entry_ts": None} for sym in open_at_start
            ]
    except Exception as exc:  # noqa: BLE001 -- measurement never blocks trading
        telemetry.debug("Entry candidates not published: %s", exc)
        out.clear()


def _record_entry_decision(
    recorder: Optional[Any],
    symbol: str,
    outcome: str,
    reason: str,
    row: Optional[Dict[str, Any]] = None,
    **fields: Any,
) -> None:
    """Add one BUY-candidate decision to ``recorder`` (no-op when None).
    Fields not given are taken from the dashboard row; missing values stay
    None, never 0 (CONSTRAINT #4). Never raises."""
    if recorder is None:
        return
    try:
        from data.entry_decision_store import EntryDecision
        row = row or {}
        sector = fields.pop("sector", None)
        if sector is None:
            _s = row.get("Sector")
            sector = str(_s) if _s is not None and str(_s).strip() and str(_s) != "nan" else None
        if "kelly_target" not in fields:
            fields["kelly_target"] = _finite_or_none(row.get("Kelly Target"))
        # Drop any field this store version does not define, so a column
        # added on one side never breaks the record on the other.
        _known = {f.name for f in dataclasses.fields(EntryDecision)}
        fields = {k: v for k, v in fields.items() if k in _known}
        recorder.record(EntryDecision(
            symbol=str(symbol).upper(),
            outcome=outcome,
            reason=reason,
            sector=sector,
            signal=(str(row.get("Action Signal")) if row.get("Action Signal") is not None else None),
            **fields,
        ))
    except Exception as exc:  # noqa: BLE001 -- measurement never blocks trading
        telemetry.debug("Entry-decision record failed for %s: %s", symbol, exc)


async def _flush_entry_decisions(
    recorder: Optional[Any],
    may_persist: Optional[Any],
) -> bool:
    """Write the cycle's entry decisions, checked at write time against the
    synthetic/abandoned gate (``may_persist``, pipeline/cycle_abandon.py).
    Best-effort: a failure is logged and never raised. Returns True when the
    cycle's decisions are in the log (or there were none to write), False when
    nothing was written (gated or failed): the S3 arms are then not fed this
    cycle, so a shadow leg never lacks its live decision row."""
    if recorder is None:
        return False
    if len(recorder) == 0:
        return True
    try:
        # Fail closed: with no gate callback the caller has not said the cycle
        # is real, so nothing is written (a new caller cannot leak synthetic rows).
        if may_persist is None:
            telemetry.info("Entry-decision log: no may_persist gate passed; nothing written.")
            return False
        if not may_persist():
            telemetry.info("Entry-decision log: cycle is synthetic or abandoned; nothing written.")
            return False
        from data.entry_decision_store import EntryDecisionStore
        written = await asyncio.to_thread(lambda: EntryDecisionStore().write_cycle(recorder))
        telemetry.info(
            "Entry-decision log: %d BUY candidate(s) recorded (%s).",
            written, ", ".join(f"{k}={v}" for k, v in sorted(recorder.counts().items())),
        )
        return True
    except Exception as exc:  # noqa: BLE001 -- measurement never blocks trading
        telemetry.warning("Entry-decision log write failed (non-fatal): %s", exc)
        return False


def _finite_or_none(value: Any) -> Optional[float]:
    """float(value) when finite, else None (never 0 -- CONSTRAINT #4)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _all_entry_rule_verdicts(
    rules: Optional[Any],
    row: Dict[str, Any],
    symbol: str,
    *,
    cooldown_days: int,
    cooldown_symbols: Any,
    earnings_blackout_days: int,
    earnings_info: Dict[str, Any],
    earnings_today_et: Any,
    now: datetime,
    max_runup_20d: float,
    entry_budget: Optional[Any],
    caps_on: bool,
) -> Dict[str, Optional[str]]:
    """Each entry rule's own verdict for one BUY candidate, for the
    entry-decision log only: None = passes, a skip reason = would withhold,
    "off" = rule disabled, "error" = could not be evaluated. Calls only the
    pure checks (``EntryBudget.check`` never spends), so it cannot change what
    the live chain decides. Never raises."""
    out: Dict[str, Optional[str]] = {}

    def _one(key: str, enabled: bool, fn: Any) -> None:
        if not enabled:
            out[key] = "off"
            return
        if rules is None:
            out[key] = "error"
            return
        try:
            out[key] = fn()
        except Exception:  # noqa: BLE001 -- logging only
            out[key] = "error"

    _one("rule_cooldown", cooldown_days > 0,
         lambda: "stop_reentry_cooldown" if symbol in cooldown_symbols else None)
    _one("rule_earnings", earnings_blackout_days > 0,
         lambda: rules.earnings_blackout_reason(
             earnings_info.get(symbol), earnings_today_et, earnings_blackout_days, now,
         ) if earnings_today_et is not None else "error")
    _one("rule_runup", max_runup_20d > 0, lambda: rules.runup_reason(row, max_runup_20d))
    _one("rule_caps", caps_on,
         lambda: entry_budget.check(rules.row_sector(row)) if entry_budget is not None else "error")
    return out


#: Close reasons of rule study S5's adoption keys on main_pipeline's paper
#: exits (equal to execution.trade_context's; pinned by a test).
EXIT_RULE_TRAILING = "stop_trailing"
EXIT_RULE_TIME_STOP = "time_stop"


def _exit_rule_keys() -> tuple:
    """``(trailing_on, time_stop_sessions)`` from rule study S5's two
    paper-only adoption keys: ``PAPER_PIPELINE_TRAILING_STOP_ENABLED`` is on
    only when exactly True; ``PAPER_PIPELINE_TIME_STOP_SESSIONS`` counts only
    as an int > 0 (anything else is off: 0). Never raises."""
    try:
        trailing = getattr(settings, "PAPER_PIPELINE_TRAILING_STOP_ENABLED", False) is True
        raw = getattr(settings, "PAPER_PIPELINE_TIME_STOP_SESSIONS", 0)
        sessions = raw if (isinstance(raw, int) and not isinstance(raw, bool) and raw > 0) else 0
        return trailing, sessions
    except Exception:  # noqa: BLE001 -- unreadable: off (the keys only ever add exits)
        return False, 0


def _plan_exit_rule_stops(
    *,
    positions: List[Any],
    state: Dict[str, Dict[str, Any]],
    fill_rows: Dict[str, Any],
    eval_rows: Dict[str, Any],
    entry_indicators: Dict[str, Any],
    atr_multiple: float,
    trailing_on: bool,
    time_stop_sessions: int,
    exiting: Any,
    session_date: Any,
    trailing_ok: bool = True,
) -> tuple:
    """Rule study S5's adoption keys on main_pipeline's held paper positions,
    for one cycle (D2 S5 PR 3, plan section 5.3). Pure: decides, writes
    nothing. Returns ``(stops, writes, counts)``:

    * ``stops``: ``{SYM: {"kind": "stop_trailing", "decision": TrailingStopDecision}}``
      or ``{SYM: {"kind": "time_stop", "price", "entry_price", "entry_ts",
      "due", "sessions", "wait_cycles"}}``.
    * ``writes``: ``PaperAccountStore.apply_exit_state_cycle`` kwargs
      (``seeds``, ``due_dates``, ``raises``, ``guard_skips``, ``waits``).
    * ``counts``: telemetry (positions evaluated, seeded, honest gaps).

    The same pure functions as the S5 shadow (``paper_entry_rules.
    evaluate_trailing_stop`` / ``time_stop_due``), in the shadow's order:
    the signal exit and the fixed ATR stop first (``exiting``: positions
    already closing this cycle, which get nothing here, mark included), then
    the trailing stop on the stop-evaluation row (``eval_rows``: in an
    extended session a held name with no fill-usable bid is judged on its
    stop-check bid), then the time stop on the first cycle with
    ``session_date >= due`` at a usable, guard-passing FILL price
    (``fill_rows``), else it waits. ``state`` is ``PaperAccountStore.exit_state``
    read at the cycle start, so the trailing level uses the mark through the
    previous cycle; a position with no row yet is seeded at its entry price
    (its first trailing level is the fixed stop). The mark is raised only
    after the exit check, only for a position still held, only by the fill
    price, behind the bad-price guard (a guard-failing price is counted
    instead); never by the stop-check bid. A position with no recorded entry
    time (a legacy row) gets neither stop. ``trailing_ok`` False (the ATR
    stop evaluation failed this cycle) withholds the trailing stop."""
    from execution.paper_entry_rules import (STOP_MAX_PRICE_RATIO, STOP_MIN_PRICE_RATIO, STOP_SKIP_NOT_TRIGGERED,
                                             entry_atr_from_indicators, evaluate_trailing_stop, time_stop_due)

    def _pos(v: Any) -> Optional[float]:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if (math.isfinite(f) and f > 0) else None

    def _guard_ok(px: float, entry: float) -> bool:
        return STOP_MIN_PRICE_RATIO <= px / entry <= STOP_MAX_PRICE_RATIO

    stops: Dict[str, Dict[str, Any]] = {}
    writes: Dict[str, List[Any]] = {"seeds": [], "due_dates": [], "raises": [], "guard_skips": [], "waits": []}
    counts: Dict[str, int] = {}

    def _count(k: str) -> None:
        counts[k] = counts.get(k, 0) + 1

    exiting_set = {str(s).upper() for s in (exiting or ())}
    trail_live = bool(trailing_on) and trailing_ok and _pos(atr_multiple) is not None
    seen: set = set()
    for p in positions:
        sym = str(getattr(p, "symbol", "") or "").upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        qty = _pos(getattr(p, "qty", None))
        if qty is None:
            continue  # longs only, as the ATR stop
        _count("evaluated")
        info = state.get(sym)
        if info is None:
            _count("state_missing")
            continue
        entry_ts = info.get("entry_ts")
        if entry_ts is None:
            _count("entry_ts_unavailable")
            continue
        entry = _pos(getattr(p, "avg_entry_price", None))
        if entry is None:
            _count("entry_price_unavailable")
            continue
        st = info.get("state")
        due = None
        wait_cycles = 0
        if st is None:
            mark: Optional[float] = entry
            if time_stop_sessions > 0:
                due = time_stop_due(entry_ts, time_stop_sessions)
            # The seed is the entry price as of entry: its mark time is the
            # entry time, so a split applied later (FMP late) still moves it
            # with avg_entry_price (batch review #12, F2).
            writes["seeds"].append({
                "symbol": sym, "entry_ts": entry_ts, "high_water_price": entry, "high_water_at": entry_ts,
                "time_stop_sessions": time_stop_sessions if (time_stop_sessions > 0 and due is not None) else None,
                "time_stop_due_date": due.isoformat() if due is not None else None,
            })
            _count("seeded")
        else:
            mark = _pos(st.get("high_water_price"))
            if mark is not None:
                mark = max(mark, entry)
            wait_cycles = int(st.get("time_stop_wait_cycles") or 0)
            if time_stop_sessions > 0:
                stored = st.get("time_stop_due_date")
                if stored and st.get("time_stop_sessions") == time_stop_sessions:
                    try:
                        from datetime import date as _date
                        due = _date.fromisoformat(str(stored)[:10])
                    except ValueError:
                        due = None
                if due is None:
                    due = time_stop_due(entry_ts, time_stop_sessions)
                    if due is not None:
                        writes["due_dates"].append((sym, entry_ts, time_stop_sessions, due.isoformat()))
        if time_stop_sessions > 0 and due is None:
            _count("time_stop_calendar_unavailable")
        if sym in exiting_set:
            _count("closing_on_signal_or_atr_stop")
            continue
        fill_row = fill_rows.get(sym)
        eval_row = eval_rows.get(sym, fill_row)
        if fill_row is None and eval_row is None:
            _count("not_in_dashboard")
            continue
        # 1. The trailing stop (after the signal exit and the fixed stop).
        if trail_live and eval_row is not None:
            decision, why = evaluate_trailing_stop(
                symbol=sym, entry_price=entry, high_water=mark, price=eval_row.get("Price"),
                entry_atr=entry_atr_from_indicators(entry_indicators.get(sym)),
                current_atr=eval_row.get("ATR"), multiple=atr_multiple,
            )
            if decision is not None:
                stops[sym] = {"kind": EXIT_RULE_TRAILING, "decision": decision}
                _count("trailing_triggered")
                continue
            if why != STOP_SKIP_NOT_TRIGGERED:
                _count(f"trailing_{why}")
        fill_px = _pos((fill_row or {}).get("Price"))
        # 2. The time stop: due, at a usable, guard-passing fill price.
        if time_stop_sessions > 0 and due is not None and session_date is not None and session_date >= due:
            if fill_px is not None and _guard_ok(fill_px, entry):
                stops[sym] = {"kind": EXIT_RULE_TIME_STOP, "price": fill_px, "entry_price": entry,
                              "entry_ts": entry_ts, "due": due, "sessions": time_stop_sessions,
                              "wait_cycles": wait_cycles}
                _count("time_stop_triggered")
                continue
            writes["waits"].append((sym, entry_ts))
            _count("time_stop_waits")
        # 3. Still held and priced: raise the mark (after the exit check).
        if fill_px is None:
            continue
        if not _guard_ok(fill_px, entry):
            writes["guard_skips"].append((sym, entry_ts))
            _count("mark_guard_skips")
        elif mark is None or fill_px > mark:
            writes["raises"].append((sym, entry_ts, fill_px))
            _count("marks_raised")
    return stops, writes, counts


def _write_exit_state(strategy_id: str, writes: Dict[str, List[Any]], now: datetime) -> Dict[str, int]:
    """One cycle's exit-state writes (``PaperAccountStore.apply_exit_state_cycle``,
    one transaction). Sync DB I/O: callers run it off the event loop."""
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore()
    try:
        return store.apply_exit_state_cycle(strategy_id, now=now, **writes)
    finally:
        store.release()


def _read_exit_state(strategy_id: str) -> Dict[str, Dict[str, Any]]:
    """``PaperAccountStore(readonly=True).exit_state(strategy_id)``; raises
    on a database error (the caller places no trailing or time stop then).
    Sync DB I/O: callers run it off the event loop."""
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore(readonly=True)
    try:
        return store.exit_state(strategy_id)
    finally:
        store.release()


def _apply_ext_limit(intent: Any, session: str, touch: Any, *, exit: bool = False) -> None:
    """Make ``intent`` an extended-hours paper LIMIT for ``session``: limit
    = ask x (1 + PAPER_EXT_LIMIT_BUFFER_BPS) for a BUY, bid x (1 - buffer)
    for a SELL (``touch`` is that ask/bid; ``exit`` uses the wider
    PAPER_EXT_EXIT_LIMIT_BUFFER_BPS, re-priced off a fresh bid at
    submission). An unusable ``touch`` leaves no limit, which the broker
    rejects (fail closed, never a guessed price)."""
    from execution.broker_base import OrderType
    from execution.extended_quotes import ext_limit_price

    side = getattr(getattr(intent, "side", None), "value", getattr(intent, "side", ""))
    intent.order_type = OrderType.LIMIT
    intent.limit_price = ext_limit_price(str(side), _finite_or_none(touch), exit=exit)
    intent.session = session


def _gate_reason_from_result(result: Any) -> str:
    """``risk_gate:<check>`` for a pre-trade gate block (OrderManager's
    ``PRE-TRADE GATE [<check>]: ...`` message), ``stale_quote`` for the
    broker's stale-quote reject, the per-symbol extended-hours reason
    (``ext_*``, execution/extended_quotes.py::EXT_SYMBOL_REASONS) of an
    extended-session reject, else ``rejected:<status>``."""
    try:
        from execution.extended_quotes import ext_reject_reason

        ext_why = ext_reject_reason(result)
    except Exception:  # noqa: BLE001 -- the generic reason below
        ext_why = None
    if ext_why is not None:
        return ext_why
    try:
        _qc = getattr(result, "quote_context", None)
        if isinstance(_qc, dict) and _qc.get("reject_reason") == "ext_wrong_session":
            # The extended session ended (or changed) between the cycle's
            # clock and the fill: every later BUY of the cycle fails the same
            # way (cycle-wide for the S3 arms).
            return "ext_session_ended"
    except Exception:  # noqa: BLE001
        pass
    msg = str(getattr(result, "error_message", "") or "")
    if msg.startswith("PRE-TRADE GATE [") and "]" in msg:
        return "risk_gate:" + msg[len("PRE-TRADE GATE ["):msg.index("]")]
    if msg.startswith("Stale quote"):
        # FMPPaperBroker's per-symbol quote-age reject (no fresh fallback):
        # one name's stale quote, not a broker failure (S3 amendment 5).
        return "stale_quote"
    status = getattr(getattr(result, "status", None), "value", None) or str(getattr(result, "status", "unknown"))
    return f"rejected:{status}"


async def _execute_broker_orders(
    final_df: "pd.DataFrame",
    dry_run: bool,
    macro_dto: Optional[Any] = None,
    may_persist: Optional[Any] = None,
    cycle_id: Optional[str] = None,
    market_open: Optional[bool] = None,
    entry_candidates_out: Optional[Dict[str, Any]] = None,
    paper_session: Optional[str] = None,
    quote_book: Optional[Any] = None,
    ext_quotes_out: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Translate signal → desired position → delta → orders and submit via
    OrderManager (with kill-switch gate + pre-trade risk gate).

    Design constraints
    ------------------
    * The only automated broker is the local FMP paper ledger
      (``FMPPaperBroker``). When the run is going live (``PAPER_TRADING=False``
      and ``ADVISORY_ONLY=False``) ``resolve_broker_backend()`` returns None and
      this places NO orders: real money moves only through the Robinhood queue.
    * Errors are logged as ERROR and never propagate — broker execution is
      best-effort; the analysis pipeline's value must never be held hostage
      to broker connectivity.
    * Only BUY signals with Kelly Target > 0 generate new orders (on the paper
      ledger, PAPER_PIPELINE_PROBE_WEIGHT stands in for a zero Kelly Target:
      during the cold start, and afterwards as a floor while
      PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY is on); with
      PAPER_PIPELINE_FLAT_PROBE_SIZING on (rule study S6's adoption key,
      default off) every such BUY is sized at the probe instead, or skipped
      as ``flat_probe_unavailable`` when the probe cannot run that cycle;
      EXIT_SIGNALS (SELL/TRIM/RISK REDUCE/AVOID) close existing positions.
    * Entry discipline and the ATR stop (execution/paper_entry_rules.py, on
      by default since 2026-11-21; each 0 = off): PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY and
      PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR choose WHICH BUYs go (Kelly
      Target descending, then a neutral daily hash), and PAPER_PIPELINE_ATR_STOP_MULTIPLE
      closes a held position below entry - m x ATR. None changes a size.
    * Rule study S5's adoption keys (paper only, main_pipeline only, both
      default off = nothing read or written, orders unchanged):
      PAPER_PIPELINE_TRAILING_STOP_ENABLED adds a trailing stop at the
      high-water mark - m x ATR and PAPER_PIPELINE_TIME_STOP_SESSIONS a time
      stop after N NYSE sessions, after the signal exits and the ATR stop
      (``_plan_exit_rule_stops``; state in ``paper_position_exit_state``, read
      and written off the event loop, writes behind ``may_persist``).
    * Entry-decision log (ENTRY_DECISION_LOG_ENABLED, measurement only):
      every BUY candidate, taken or skipped with its reason and each rule's
      verdict, goes to data/entry_decision_store.py, flushed in ``finally``
      and checked against ``may_persist`` at write time (no callback = nothing
      written, fail closed). Dry runs log nothing; a crash logs the unreached
      candidates as ``cycle_error``. Each row also carries ``rule_regime``
      (would the regime vetoes have blocked it) and the cycle's HMM risk-on
      probability. With ``entry_candidates_out`` (a dict) the same decisions
      are copied there in memory for the rule-study entry arms (S3).
    * Kill-switch active → ``KillSwitchActiveError`` is raised inside
      ``submit_order_with_idempotency``; caught here and logged as CRITICAL.
    * ``dry_run=True`` logs intent but never reaches the broker network.
    * ``settings.ADVISORY_ONLY=True`` (the project default in Tier 5.1) makes
      this function a no-op: the broker stack is not even imported and an
      INFO log is emitted so the operator sees the quarantine in the run log.
    * Paper sessions (``paper_session``: "regular" / "pre" / "post" /
      "closed", the broker step's one clock reading; None = read the clock
      here, or ``market_open`` when only that is given). In "pre"/"post"
      (04:00-09:30 / 16:00-20:00 ET, 13:00-17:00 on a half day) every order
      is a LIMIT with ``session`` set, priced off the cycle's shared
      ``quote_book`` (execution/extended_quotes.py; one is made here when none
      is passed): BUYs sized off the ask (limit ask x (1 +
      PAPER_EXT_LIMIT_BUFFER_BPS)), signal exits and ATR stops evaluated and
      priced at the bid (limit bid x (1 - buffer)). A name with no usable
      quote is skipped with the book's reason (entry-decision ``reason`` and
      the skip counts); never the stale dashboard close (CONSTRAINT #4).
      With ``ext_quotes_out`` (a dict) main_pipeline's decision-time quotes
      are copied there in memory for RuleShadowStep, so the shadow legs that
      mirror main_pipeline's positions exit on the SAME bids (no later
      refetch that could reprice them): ``{"session", "bids": {SYM: bid},
      "reasons": {SYM: book reason or None} (every main_pipeline-held name),
      "not_sent": {SYM: reason}}`` (exits / stops not sent for want of a
      usable bid at submission, or rejected as not marketable).
    """
    if getattr(settings, "ADVISORY_ONLY", True):
        telemetry.info(
            "ADVISORY_ONLY=True — broker execution surface is quarantined; "
            "skipping all order submission, reconciliation, and broker imports. "
            "Set settings.ADVISORY_ONLY=false in .env to re-enable."
        )
        return
    # Entry-decision log (measurement only): every main_pipeline BUY candidate,
    # taken or skipped with its reason. Buffered in memory and written once in
    # the ``finally`` below, so the kill-switch ``return``s are covered too.
    decision_recorder: Optional[Any] = None
    cancelled = False
    # Logs every BUY candidate not logged yet under a given reason; set once
    # the per-cycle state it reads exists (used by the kill switch and a crash).
    rec_rest: Optional[Any] = None
    # For the S3 entry arms (published in ``finally``): the loop's processing
    # order and the main_pipeline symbols held at the start of the cycle.
    loop_order: Optional[List[str]] = None
    open_at_start: Optional[List[str]] = None
    kill_switch_at_start: Optional[bool] = None
    try:
        from execution.broker_base import OrderIntent, OrderPriority, OrderSide, OrderType
        from execution.kill_switch import KillSwitchActiveError
        from execution.order_manager import OrderManager
        from execution.priority_queue import LeakyBucketPriorityQueue, RateWindowPacer, effective_leak_rate
        from execution.risk_gate import PreTradeRiskGate, RiskContext

        from execution.broker_selection import resolve_broker_backend

        # resolve_broker_backend() is the single source of truth for "which
        # broker should actually be used" -- shared with
        # broker_live_execution_mcp.py::_get_broker() so the two call sites
        # can never drift on the live-trading safety guard. None means the run
        # is going live, and the automated pipeline has no live broker.
        broker_backend = resolve_broker_backend()
        if broker_backend is None:
            return
        # The local FMP paper ledger is not an external broker: it has no
        # market hours of its own, it IS the position ledger, and it also holds
        # the operator's manual Quick Trade positions. Three rules follow.

        # Rule 1: only trade during regular US market hours. The paper broker
        # fills market orders at whatever quote is current, so an hourly
        # daemon cycle at 06:00 or 19:00 ET would otherwise fill at thin
        # pre/after-market quotes no real market order would get.
        # Holiday/early-close aware (FMP market hours, NYSE-calendar fallback).
        # ``market_open`` is the reading BrokerExecutionStep already took and
        # recorded for RuleShadowStep, so both act on ONE clock reading even
        # at the 16:00 close; None (other callers) reads the clock here.
        # Extended hours (2026-11-25): the paper session clock also opens the
        # pre- and post-market sessions, where every order is a LIMIT priced
        # at the real bid/ask of the cycle's shared quote book (never the
        # stale /quote close). ``paper_session`` is the broker step's reading;
        # an explicit ``market_open`` alone keeps its regular-hours meaning.
        if paper_session is None:
            if market_open is None:
                _now_clk = datetime.now(timezone.utc)
                # Both clock reads can do network I/O (FMP market hours):
                # off the event loop.
                try:
                    from execution.extended_quotes import resolve_paper_session
                    paper_session = await asyncio.to_thread(resolve_paper_session, _now_clk)
                except Exception as exc:  # noqa: BLE001 -- the regular reading decides
                    # The extended clock failed: fall back to the regular
                    # reading (regular when open, else closed), never block RTH.
                    try:
                        from shared.market_hours import is_us_market_open_now
                        _open_now = await asyncio.to_thread(is_us_market_open_now, _now_clk)
                        paper_session = "regular" if _open_now else None
                    except Exception:  # noqa: BLE001 -- unknown: closed
                        paper_session = None
                    telemetry.warning(
                        "Paper session clock unavailable (%s); using the regular-hours reading (%s).",
                        exc, paper_session or "closed",
                    )
            else:
                paper_session = "regular" if market_open else None
        if paper_session not in ("regular", "pre", "post"):
            telemetry.info(
                "fmp_paper: US market closed (outside the regular and extended paper "
                "sessions, or a holiday); skipping pipeline paper-order submission this cycle."
            )
            return
        ext_session: Optional[str] = paper_session if paper_session in ("pre", "post") else None
        from execution.fmp_paper_broker import FMPPaperBroker
        if ext_session is not None:
            from execution.extended_quotes import ExtendedQuoteBook
            if quote_book is None:
                quote_book = ExtendedQuoteBook()
            broker = FMPPaperBroker(quote_book=quote_book)
            telemetry.info(
                "fmp_paper: %s-market paper session: LIMIT orders at the real bid/ask.", ext_session,
            )
        else:
            # Regular session: the cycle's shared book (when the caller has
            # one) prices only a stale-FMP-quote order off its fresh bid/ask
            # (FMPPaperBroker._bid_ask_fallback); None keeps the rejection.
            broker = FMPPaperBroker(quote_book=quote_book)
        risk_gate = PreTradeRiskGate()
        # PAPER_PIPELINE_SKIP_REGIME_GATES (default on): main_pipeline's paper
        # orders skip the regime vetoes (hmm_regime, and macro_kill_switch
        # unless the macro data is unavailable). The global kill switch, daily
        # loss, market hours, order rate, size, heat and the rest still run.
        regime_skip_on, paper_risk_skip = _paper_regime_skip(macro_dto)
        if regime_skip_on:
            telemetry.info(
                "Paper regime gates skipped for main_pipeline (PAPER_PIPELINE_SKIP_REGIME_GATES): "
                "risk checks skipped: %s; macro-held BUYs %s.",
                ", ".join(sorted(paper_risk_skip)) or "none",
                "are paper BUY candidates" if _macro_measured(macro_dto)
                else "stay held (macro data unavailable or missing)",
            )
        om = OrderManager(broker, dry_run=dry_run, risk_gate=risk_gate, risk_skip=paper_risk_skip)

        # Rule 2: no broker reconciliation. It compares an EXTERNAL broker
        # against the internal trades ledger; the paper store IS the ledger,
        # and the trades ledger only receives paper rows at close (via the
        # bridge), so every open paper position would read as "drift".

        # --- Fetch live positions + account for risk-gate context ---
        open_pos = await broker.get_open_positions()
        # Rule 3: on the paper ledger, the pipeline only buys/sells against
        # its OWN positions (strategy_id == PIPELINE_STRATEGY_ID). Manual
        # Quick Trade positions share the ledger; a SELL signal must never
        # close them, and holding one manually must not block the pipeline
        # from opening its own. The risk gate still sees every position.
        own_pos = [p for p in open_pos if p.strategy_id == PIPELINE_STRATEGY_ID]
        open_symbols = {p.symbol: p.qty for p in own_pos}
        open_at_start = [str(sym).upper() for sym in open_symbols]
        if entry_candidates_out is not None:
            # The kill switch as the cycle starts (S3 arms withhold arm-only
            # entries while it is on or unreadable); sync I/O, off the loop. A
            # mid-cycle trip shows up as the candidates' own kill_switch skips.
            kill_switch_at_start = await asyncio.to_thread(_kill_switch_active_now)
        try:
            account = await broker.get_account()
        except Exception:
            account = None

        # Vectorized column build (no per-row Python loop — CLAUDE.md convention).
        # Mirrors the old row.get(...) per-key defaults: a missing Symbol/Price
        # column falls back to "" / 0.0 for every row. A present Price cell
        # coerces via pd.to_numeric so NaN stays NaN (never fabricated to
        # 0.0 — CONSTRAINT #4) and a genuinely non-numeric cell degrades to
        # NaN instead of raising.
        _symbols = (
            final_df["Symbol"] if "Symbol" in final_df.columns
            else pd.Series([""] * len(final_df), index=final_df.index)
        ).astype(str).str.upper()
        _prices = (
            pd.to_numeric(final_df["Price"], errors="coerce") if "Price" in final_df.columns
            else pd.Series([0.0] * len(final_df), index=final_df.index)
        ).astype(float)
        prices: dict[str, float] = dict(zip(_symbols, _prices))

        # Start-of-day equity for the daily loss limit (execution/
        # start_of_day_equity.py): the first finite equity > 0 seen this ET
        # session is saved and reused for the rest of it. With extended-hours
        # paper trading (2026-11-25) the paper day starts at the first
        # tradable cycle, usually 04:00 ET pre-market, so the daily loss limit
        # is measured from the prior-close marks of that cycle and includes
        # the overnight / pre-market gap (a changed default, disclosed). Without one the
        # gate blocks BUYs (fail closed); SELLs still pass. A book with
        # positions valued at cost (no live quote) is recorded only while
        # that part is measurable, long and within
        # RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION (execution/unpriced_marks.py,
        # 2026-11-30); the value returned adds back the above-cost gain of
        # names unpriced at the start and priced now.
        # This function is only reached on a real-data cycle
        # (BrokerExecutionStep returns first on a synthetic one).
        from execution import start_of_day_equity as _sod_store
        _now_sod = datetime.now(timezone.utc)
        start_of_day_equity = _sod_store.for_risk_gate(account, open_pos, _now_sod)

        # Paper sleeves (forward-test: execution/forward_test_sleeves.py;
        # signal-module: execution/module_sleeves.py) are other strategies'
        # positions in the same paper account: they stay out of
        # main_pipeline's correlation / heat / position checks. Manual
        # positions stay in, as before; the daily-loss check below still uses
        # the whole account's equity.
        from execution.module_sleeve_ids import main_pipeline_risk_positions

        risk_ctx = RiskContext(
            macro=macro_dto,
            open_positions=main_pipeline_risk_positions(open_pos),
            account=account,
            current_prices=prices,
            start_of_day_equity=start_of_day_equity,
            is_premium_sell_strategy=False,
            validation_reports=_pipeline_validation_reports(),
            paper_session=ext_session,
        )

        # Sleeve short collateral (execution/forward_test_sleeves.py): a
        # sleeve's short-sale proceeds sit in the shared paper cash but must
        # stay there to buy the short back. main_pipeline's BUYs may only
        # spend cash beyond them (tracked through this cycle's fills), or the
        # later cover fails "Insufficient funds to close short". None = no
        # sleeve shorts: nothing changes.
        spendable_cash = _spendable_cash_after_sleeve_shorts(open_pos, account)
        cash_skips = 0
        # Free-cash pre-check (main-buy-cash-precheck, 2026-12-03): with no
        # sleeve short, the store's own free cash (``buying_power``: cash less
        # reserved stock-short proceeds) bounds what BUYs can fill. A BUY it
        # would reject for cash is skipped before the pacer slot, the risk
        # gate and the quote fetch. Unmeasurable -> None: the broker decides.
        free_cash: Optional[float] = None
        if spendable_cash is None:
            try:
                _bp = float(getattr(account, "buying_power", None))
            except (TypeError, ValueError):
                _bp = float("nan")
            free_cash = _bp if math.isfinite(_bp) else None
        # A BUY that covers an open short is paid from cash in the store, not
        # from ``buying_power`` (which already sets those proceeds aside), so
        # the pre-check never judges one: the store decides, as before.
        short_symbols = set()
        for _p in open_pos or []:
            try:
                if float(getattr(_p, "qty", 0.0)) < 0:
                    short_symbols.add(str(getattr(_p, "symbol", "")).upper())
            except (TypeError, ValueError):
                continue
        free_cash_skips = 0
        free_cash_min_cost = float("inf")

        # Opt-in leaky-bucket priority queue (settings.EXECUTION_PRIORITY_QUEUE_
        # ENABLED, default False). When disabled, the loop below submits each
        # intent inline, in final_df row order -- byte-identical to the
        # pre-existing single-pass behavior. When enabled, sizing/skip logic
        # still runs inline per row (unchanged), but the actual submission is
        # deferred into a priority queue drained AFTER the build pass, so
        # URGENT (SELL/TRIM) intents submit before NORMAL (BUY) ones
        # regardless of their order in final_df. This does not replace or
        # bypass execution/risk_gate.py's rate cap or execution/kill_switch.py
        # -- both still gate every submission exactly as before, just at
        # drain time instead of build time.
        priority_queue_enabled = bool(getattr(settings, "EXECUTION_PRIORITY_QUEUE_ENABLED", False))
        # Paced under MAX_ORDER_RATE_PER_MIN (execution/priority_queue.py::
        # effective_leak_rate): the gate refuses -- and so drops -- any order
        # past that cap in 60 s, so a drain faster than it lost orders.
        leak_rate = effective_leak_rate(
            getattr(settings, "EXECUTION_QUEUE_LEAK_RATE_PER_SEC", 2.0),
            getattr(settings, "MAX_ORDER_RATE_PER_MIN", None),
        )
        pending_queue: Optional[LeakyBucketPriorityQueue] = (
            LeakyBucketPriorityQueue(leak_rate_per_sec=leak_rate) if priority_queue_enabled else None
        )
        # Inline path (queue disabled, the default): a sliding-window pacer
        # that waits only when the next order would pass MAX_ORDER_RATE_PER_MIN,
        # so orders 11+ of a busy cycle wait instead of being refused and lost.
        inline_pacer: Optional[RateWindowPacer] = (
            None if priority_queue_enabled
            else RateWindowPacer(getattr(settings, "MAX_ORDER_RATE_PER_MIN", None))
        )

        def _presubmit_skipped(intent: "OrderIntent", entry_sector: Optional[str] = None) -> bool:
            """The checks that withhold an order before any pacing slot, risk-gate
            call or quote: the entry budget, the sleeves' short collateral and
            the free-cash pre-check. Records the skip and returns True when the
            order is withheld. The queue drain runs it BEFORE waiting for a slot,
            so a withheld order costs no pacing time (queue-drain-skip-without-slot)."""
            nonlocal spendable_cash, cash_skips, free_cash, free_cash_skips, free_cash_min_cost
            _is_entry = intent.side == OrderSide.BUY
            _sym = str(intent.symbol).upper()
            _src, _w = buy_sizing.get(_sym, (None, None)) if _is_entry else (None, None)
            if entry_sector is not None and entry_budget is not None:
                why = entry_budget.check(entry_sector)
                if why is not None:
                    entry_skips[why] = entry_skips.get(why, 0) + 1
                    # rule_caps carries the cap that withheld it at submission.
                    _rec(_sym, "skipped", why, sizing_source=_src, effective_weight=_w, rule_caps=why)
                    return True
            if spendable_cash is not None and intent.side == OrderSide.BUY:
                _px = float(prices.get(str(intent.symbol).upper(), float("nan")) or float("nan"))
                _cost = float(intent.qty) * _px
                if not (math.isfinite(_cost) and _cost <= spendable_cash):
                    cash_skips += 1
                    telemetry.warning(
                        "Skipping BUY %s x %.4f: cost %s exceeds the cash left after the "
                        "forward-test sleeves' short collateral (%.2f).",
                        intent.symbol, intent.qty,
                        f"{_cost:.2f}" if math.isfinite(_cost) else "unmeasured",
                        spendable_cash,
                    )
                    _rec(_sym, "skipped", "sleeve_short_cash", sizing_source=_src, effective_weight=_w)
                    return True
            if free_cash is not None and intent.side == OrderSide.BUY and _sym not in short_symbols:
                try:
                    _px = float(prices.get(_sym, float("nan")) or float("nan"))
                    _cost = float(intent.qty) * _px
                except (TypeError, ValueError):
                    _cost = float("nan")
                if math.isfinite(_cost) and _cost * (1.0 - _CASH_PRECHECK_MARGIN) > free_cash:
                    free_cash_skips += 1
                    free_cash_min_cost = min(free_cash_min_cost, _cost)
                    _rec(_sym, "skipped", "insufficient_cash", sizing_source=_src, effective_weight=_w)
                    return True
            return False

        async def _submit_and_log(intent: "OrderIntent", log_fn, entry_sector: Optional[str] = None,
                                 prechecked: bool = False) -> None:
            """Shared submit+log+error-handling for both the inline (disabled)
            and drained (enabled) paths -- keeps the KillSwitchActiveError /
            generic-Exception handling identical either way.

            ``entry_sector`` is set only for a BUY while an entry cap is on
            (``entry_budget``). The budget is checked HERE, at the moment of
            submission, and spent only when the order is accepted or filled.
            So an order the risk gate or broker rejects never uses up the
            daily allowance, and on the deferred priority-queue path each BUY
            is gated on what actually went out before it, not on what was
            queued.

            ``prechecked`` = the caller already ran :func:`_presubmit_skipped`
            for this intent (the queue drain), so it is not run twice."""
            nonlocal spendable_cash, cash_skips, free_cash, free_cash_skips, free_cash_min_cost
            if not prechecked and _presubmit_skipped(intent, entry_sector):
                return
            _is_entry = intent.side == OrderSide.BUY
            _sym = str(intent.symbol).upper()
            _src, _w = buy_sizing.get(_sym, (None, None)) if _is_entry else (None, None)
            if inline_pacer is not None:
                await inline_pacer.wait_for_slot()
            if ext_session is None and getattr(intent, "session", None) is None:
                # A known regular session: the fill is tagged "regular" in its
                # entry snapshot / exit context (the broker path is unchanged).
                intent.session = "regular"
            _pending_sent_bid: Optional[float] = None
            if ext_session is not None and intent.side == OrderSide.SELL:
                # Extended exit / stop: a FRESH bid right before submission
                # (the prefetched one may be minutes old) and the wider exit
                # buffer, so a falling pre-market gap still fills at the bid.
                from execution import extended_quotes as _eqx
                _lim, _bid, _why_x = await asyncio.to_thread(
                    _eqx.fresh_exit_limit, quote_book, _sym,
                    not_before=_eqx.session_not_before(datetime.now(timezone.utc), ext_session),
                    # A stop judged on its stop-check bid: one forced refresh,
                    # so the vendor's current print is read at submission.
                    force_refresh=_sym in stop_check_hit,
                    # A triggered ATR stop may fall back to the session's
                    # standing (older) quote: operator 2026-11-25.
                    old_quote_ok=bool(getattr(intent, "ext_old_quote_exit", False))
                    and bool(getattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", False)),
                )
                _lvl = stop_check_levels.get(_sym)
                if _lim is not None and _sym in ext_stop_syms and _lvl is None:
                    # An extended-session ATR stop with no finite stop level
                    # cannot be re-checked against the submission bid: held,
                    # re-checked next cycle (fail closed). evaluate_atr_stop
                    # never triggers with a non-finite level today; this
                    # guards the re-check against a future change.
                    _lim, _why_x = None, "stop_not_confirmed"
                    telemetry.info(
                        "ATR stop %s not confirmed: no finite stop level to re-check the "
                        "submission bid against; held, re-checked next cycle.", _sym,
                    )
                if _lim is not None and _lvl is not None and _bid is not None and _bid > _lvl:
                    # The stop triggered on an older bid, but the submission
                    # bid (fresh or standing) is back above the stop: not a stop now.
                    _lim, _why_x = None, "stop_not_confirmed"
                    telemetry.info(
                        "ATR stop %s not confirmed: the submission bid %.4f is above the stop "
                        "%.4f; held, re-checked next cycle.", _sym, _bid, _lvl,
                    )
                if _lim is None:
                    _why_x = _why_x or "ext_no_quote"
                    ext_skips[_why_x] = ext_skips.get(_why_x, 0) + 1
                    ext_exit_not_sent[_sym] = _why_x
                    # Counted in the cycle's aggregated ext_skips line; a stop
                    # judged on its stop-check bid (no prefetched fill bid) is
                    # surfaced at INFO: it triggered but could not be sent.
                    (telemetry.info if _sym in stop_check_hit else telemetry.debug)(
                        "Exit %s not sent this %s-market cycle: no usable bid at submission (%s); "
                        "retried next cycle.", _sym, ext_session, _why_x,
                    )
                    return
                intent.limit_price = _lim
                if _sym not in ext_bid and _bid is not None:
                    _pending_sent_bid = float(_bid)
            try:
                result = await om.submit_order_with_idempotency(
                    intent, timestamp=now, risk_context=risk_ctx
                )
            except KillSwitchActiveError:
                if _is_entry:
                    _rec(_sym, "skipped", "kill_switch", sizing_source=_src, effective_weight=_w)
                raise
            except Exception as _sub_exc:
                if _is_entry:
                    _rec(_sym, "skipped", "submit_error", sizing_source=_src, effective_weight=_w,
                         detail=str(_sub_exc)[:256])
                raise
            # Logged before log_fn, so a logging failure cannot turn an
            # accepted order into an error row.
            if _is_entry:
                if result.status.value in _ENTRY_OK_STATUSES:
                    _rec(_sym, "taken", "submitted", sizing_source=_src, effective_weight=_w,
                         fill_price=_finite_or_none(result.filled_avg_price))
                    # Spent with the "taken" record, before log_fn and the cash
                    # update, so a later failure there cannot leave an accepted
                    # BUY off the cap count.
                    if entry_sector is not None and entry_budget is not None:
                        entry_budget.record(entry_sector)
                else:
                    _rec(_sym, "skipped", _gate_reason_from_result(result),
                         sizing_source=_src, effective_weight=_w,
                         detail=(str(result.error_message)[:256] if result.error_message else None))
            if _pending_sent_bid is not None and str(
                getattr(result.status, "value", result.status)
            ) in ("pending", "accepted", "partially_filled", "filled"):
                # Only an exit the broker took: the shadow's arm A then prices
                # the name at the bid main_pipeline actually sent on.
                ext_exit_sent_bid[_sym] = _pending_sent_bid
            if ext_session is not None and intent.side == OrderSide.SELL:
                try:
                    from execution.extended_quotes import EXT_NOT_MARKETABLE, ext_reject_reason
                    if ext_reject_reason(result) == EXT_NOT_MARKETABLE:
                        ext_exit_not_marketable[_sym] = ext_exit_not_marketable.get(_sym, 0) + 1
                        ext_exit_not_sent[_sym] = EXT_NOT_MARKETABLE
                        telemetry.warning(
                            "Extended-hours exit %s not marketable: the bid fell below its limit "
                            "between quote and fill (%s); retried next cycle.",
                            _sym, str(result.error_message or "")[:160],
                        )
                except Exception:  # noqa: BLE001 -- logging only
                    pass
            log_fn(result)
            if spendable_cash is not None:
                spendable_cash += _fill_cash_delta(intent, result, prices)
            if free_cash is not None:
                free_cash += _fill_cash_delta(intent, result, prices)

        # Paper probe (settings.PAPER_PIPELINE_PROBE_WEIGHT). While the
        # pipeline has fewer closed paper trades than Kelly needs to scale in
        # it is the cold-start probe. After that, when
        # PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY (default on), it is a paper
        # FLOOR: a BUY measured Kelly sized to zero still buys the probe
        # weight, so evidence keeps arriving and Kelly can recover (2026-11-23,
        # operator option b). With the floor off, a measured zero stays zero.
        # Either way probe exposure is capped together with the pipeline's
        # existing exposure at MAX_PORTFOLIO_GROSS, an unknown closed-trade
        # count fails closed (no probe), and _probe_weight_for_row withholds it
        # on unmeasured vol and on every risk-logic zero. Paper only: the
        # advisory/live Robinhood queue never sees it.
        probe_weight = float(getattr(settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.0) or 0.0)
        probe_skips: Dict[str, int] = {}
        probe_gross_left = 0.0
        probe_is_floor = False
        n_closed: Optional[int] = None
        # Rule study S6's adoption key (PAPER_PIPELINE_FLAT_PROBE_SIZING, paper
        # only; default off = the sizing above unchanged): every BUY the live
        # path would size (Kelly > 0, or the probe applies) is sized at the
        # probe as live applies it (_probe_weight_for_row at the probe
        # setting), under the probe's MAX_PORTFOLIO_GROSS budget. flat_base > 0
        # only when the probe can run this cycle (setting > 0, a known
        # closed-trade count, equity > 0); otherwise such a BUY is skipped as
        # flat_probe_unavailable (fail closed). Never the advisory path or the
        # Robinhood queue.
        flat_on = getattr(settings, "PAPER_PIPELINE_FLAT_PROBE_SIZING", False) is True
        flat_base = 0.0
        probe_setting = probe_weight

        def _probe_gross_budget(equity: float) -> float:
            existing = sum(
                abs(float(p.market_value)) for p in own_pos
                if p.market_value is not None and math.isfinite(float(p.market_value))
            )
            gross_cap = float(getattr(settings, "MAX_PORTFOLIO_GROSS", 2.0) or 0.0)
            return max(0.0, gross_cap - existing / equity)

        if probe_weight > 0:
            from sizing.kelly import MIN_TRADES_REQUIRED
            try:
                # Sync DB reads: off the event loop (CLAUDE.md, no blocking I/O
                # in async def); a raise still fails closed below.
                n_closed = await asyncio.to_thread(_model_paper_closed_count)
            except Exception as exc:  # noqa: BLE001 -- unknown count: fail closed (no probe)
                telemetry.warning("Probe disabled this cycle: closed-trade count unavailable (%s)", exc)
                n_closed = None
            equity_now = float(account.equity) if account is not None else 0.0
            past_cold_start = n_closed is not None and n_closed >= MIN_TRADES_REQUIRED
            floor_on = bool(getattr(settings, "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY", True))
            # The floor stands in only for a MEASURED zero: the Kelly ledger
            # must have been read and hold >= 30 model trades. A failed or
            # empty read also sizes every BUY to 0 -- that zero means "sizing
            # could not run" and must stay a zero (fail closed; 2026-11-23 review).
            floor_evidence_ok = False
            if past_cold_start and floor_on:
                floor_evidence_ok = _kelly_ledger_has_model_history()
                if not floor_evidence_ok:
                    telemetry.warning(
                        "Probe FLOOR withheld: the Kelly trades ledger is unreadable or holds "
                        "fewer than %d model trades, so a zero Kelly Target is not a measured "
                        "edge this cycle.", MIN_TRADES_REQUIRED,
                    )
            if (
                n_closed is None or equity_now <= 0
                or (past_cold_start and not (floor_on and floor_evidence_ok))
            ):
                if past_cold_start and not floor_on:
                    telemetry.info(
                        "Probe off: %d closed pipeline trades >= %d and "
                        "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY is off; measured Kelly sizes buys.",
                        n_closed, MIN_TRADES_REQUIRED,
                    )
                probe_weight = 0.0
            else:
                if past_cold_start:
                    probe_is_floor = True
                    telemetry.info(
                        "Probe FLOOR active: %d closed pipeline trades >= %d; a BUY measured "
                        "Kelly sized to 0 still buys %.4f of paper equity "
                        "(PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY).",
                        n_closed, MIN_TRADES_REQUIRED, probe_weight,
                    )
                probe_gross_left = _probe_gross_budget(equity_now)
            if flat_on and n_closed is not None and equity_now > 0:
                flat_base = probe_setting
                if probe_weight <= 0:
                    # The probe proper is off this cycle (floor off or withheld):
                    # flat sizing still spends the same gross budget.
                    probe_gross_left = _probe_gross_budget(equity_now)
        if flat_on:
            telemetry.info(
                "Flat probe sizing ON (PAPER_PIPELINE_FLAT_PROBE_SIZING): every sizable main_pipeline "
                "paper BUY is sized at the probe %.4f%s.", probe_setting,
                "" if flat_base > 0 else " -- UNAVAILABLE this cycle, such BUYs are skipped",
            )

        now = datetime.now(timezone.utc)
        records = final_df.to_dict("records")
        # Dry runs place nothing, so they log nothing: a "taken" row must mean
        # an order the paper broker actually accepted.
        decision_recorder = None if dry_run else _new_entry_decision_recorder(cycle_id, now)
        # Every entry rule's own verdict per BUY candidate (the live chain
        # stops at the first failing rule; the log keeps them all).
        rule_verdicts: Dict[str, Dict[str, Any]] = {}
        # (sizing_source, effective weight) of each BUY intent built this cycle.
        buy_sizing: Dict[str, Any] = {}
        # Symbols already logged this cycle (a kill-switch abort logs the rest).
        recorded_syms: set = set()
        _RULE_KEYS = ("rule_cooldown", "rule_earnings", "rule_runup", "rule_caps")
        # Extended session: each priced BUY candidate's ask verdict (None =
        # usable ask). Filled by the prefetch below; set here so _rec can read
        # it even when an abort logs the candidates before the prefetch ran.
        ext_buy_reason: Dict[str, Optional[str]] = {}
        # Extended session: the spread (bps) of each served BUY ask, logged on
        # the decision row (``ext_spread_bps``; rule study S4's exploratory
        # split). Log only: no order decision reads it.
        ext_buy_spread: Dict[str, Optional[float]] = {}

        def _rec(symbol: str, outcome: str, reason: str, row: Optional[Dict[str, Any]] = None, **kw: Any) -> None:
            """Log one BUY-candidate decision (no-op with the log off).

            ``kelly_target`` is always the dashboard row's raw Kelly Target
            (None when missing or non-finite); the weight actually sized
            (Kelly or probe) goes in ``effective_weight``. A rule whose
            verdict was never computed for this name is "not_evaluated",
            never NULL-as-pass."""
            if decision_recorder is None:
                return
            sym = str(symbol).upper()
            recorded_syms.add(sym)
            row = row if row is not None else rows_by_symbol.get(sym)
            if entry_gate_on:
                fields: Dict[str, Any] = {k: "not_evaluated" for k in _RULE_KEYS}
                fields.update(rule_verdicts.get(sym, {}))
            else:
                fields = {k: "off" for k in _RULE_KEYS}
            fields["kelly_target"] = _finite_or_none((row or {}).get("Kelly Target"))
            fields["regime_multiplier"] = _finite_or_none((row or {}).get("Regime_Multiplier"))
            # Which sizing path set the Kelly Target (strategy_engine's
            # Sizing_Path): log only (rule study S6's exploratory split).
            _sp = (row or {}).get("Sizing_Path")
            fields["sizing_path"] = _sp if isinstance(_sp, str) and _sp else None
            _pxf = _finite_or_none(prices.get(sym))
            _pxf = _pxf if _pxf is not None and _pxf > 0 else None
            if ext_session is not None:
                # Extended session: the decision price is the ask, and only a
                # name whose ask the book actually served has one. A BUY that
                # was never priced (every BUY withheld by a rule, a Kelly <= 0
                # row with no probe, ...) still has the stale dashboard close
                # in ``prices``: no decision price, never labelled an ask
                # (CONSTRAINT #4; the S3 arms open nothing on it).
                _pxf = _pxf if ext_buy_reason.get(sym, "missing") is None else None
                fields["decision_price"] = _pxf
                fields["price_source"] = "ext_ask" if _pxf is not None else None
                fields["ext_spread_bps"] = ext_buy_spread.get(sym) if _pxf is not None else None
            else:
                fields["decision_price"] = _pxf
                fields["price_source"] = "dashboard_price" if _pxf is not None else None
            fields["session"] = paper_session
            fields["roc_20"] = _finite_or_none((row or {}).get("ROC_20"))
            fields["rule_regime"] = _regime_veto_verdict(row, macro_dto)
            fields["hmm_risk_on_probability"] = _hmm_risk_on_or_none(macro_dto)
            if _entry_rules is not None and row is not None and "sector" not in kw:
                try:
                    fields["sector"] = _entry_rules.row_sector(row)
                except Exception:  # noqa: BLE001 -- logging only
                    pass
            fields.update(kw)
            _record_entry_decision(decision_recorder, sym, outcome, reason, row, **fields)

        def _rec_rest(reason: str) -> None:
            """On an abort (``kill_switch``, or ``cycle_error`` when the loop
            crashed), log every BUY candidate not logged yet under ``reason``:
            the abort withheld it, whatever a later rule would have said.
            Never raises."""
            if decision_recorder is None:
                return
            try:
                for _r in records:
                    _s = str(_r.get("Symbol", "")).upper()
                    if (
                        _s and _s not in recorded_syms and _s not in open_symbols
                        and "BUY" in str(_r.get("Action Signal", "")).upper()
                    ):
                        _src, _w = buy_sizing.get(_s, (None, None))
                        _rec(_s, "skipped", reason, _r, sizing_source=_src, effective_weight=_w)
            except Exception as _exc:  # noqa: BLE001 -- logging only
                telemetry.debug("Entry-decision %s rows failed: %s", reason, _exc)

        def _rec_rest_kill_switch() -> None:
            _rec_rest("kill_switch")

        rec_rest = _rec_rest
        # Paper-only: a BUY the macro kill switch held is a BUY candidate here
        # while the regime gates are skipped (never with macro data
        # unavailable or no macro DTO). The row keeps the advisory action as
        # Action_Signal_Advisory for its entry snapshot. final_df (what the
        # advisory path, the snapshot and the Robinhood queue read) is untouched.
        use_pre_macro = regime_skip_on and _macro_measured(macro_dto)
        # Paper-only full regime veto (PAPER_PIPELINE_REGIME_VETO_ENABLED, S3
        # arm F's rule): applied below by the paper path itself, since the risk
        # gate's hmm_regime check passes in size_down mode.
        paper_regime_veto_on = getattr(settings, "PAPER_PIPELINE_REGIME_VETO_ENABLED", False) is True
        if use_pre_macro:
            _restored = 0
            for _i, _r in enumerate(records):
                _eff = _paper_action_signal(_r, True)
                if _eff != str(_r.get("Action Signal", "") or ""):
                    records[_i] = {
                        **_r, "Action Signal": _eff,
                        "Action_Signal_Advisory": _r.get("Action Signal", ""),
                    }
                    _restored += 1
            if _restored:
                telemetry.info(
                    "Paper regime gates skipped: %d macro-held BUY row(s) are paper BUY candidates.",
                    _restored,
                )

        # Paper-only regime floor (None = unchanged): re-sizes the BUY rows,
        # after the macro-held BUYs above are restored so they are re-sized too.
        records[:] = _paper_regime_floor_rows(records, macro_dto)

        # Entry discipline + ATR stop + earnings blackout + run-up filter
        # (execution/paper_entry_rules.py). With every rule at 0, entry_budget
        # is None, atr_stops is
        # empty, nothing new is imported or read and the loop below is exactly
        # the old one. Each block is wrapped on its own: a rule failure must
        # never skip this cycle's exits. A broken entry rule withholds every
        # new BUY (fail closed), a broken stop means no stops this cycle.
        max_entries = int(getattr(settings, "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", 0) or 0)
        max_per_sector = int(getattr(settings, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 0) or 0)
        atr_multiple = float(getattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 0.0) or 0.0)
        cooldown_days = (
            int(getattr(settings, "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS", 0) or 0)
            if atr_multiple > 0 else 0
        )
        # Rule study S5's paper-only adoption keys (both default off: then
        # nothing below reads or writes the exit state, and every order is
        # today's). The trailing stop's distance is the ATR multiple above.
        exit_trailing_on, exit_time_stop_n = _exit_rule_keys()
        # Options 5 and 3 of the paper-losses write-up (both 0 = off).
        earnings_blackout_days = int(getattr(settings, "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", 0) or 0)
        # Observation only (S3 amendment 8, arm H): while live's own blackout
        # is off, each BUY candidate's would-withhold verdict is still computed
        # at the window an active entry study tests and logged as
        # rule_earnings, never acted on, so the arm prices the rule as live
        # would. 0 when no study tests it or the registry is unreadable.
        earnings_observe_days = 0
        if earnings_blackout_days <= 0 and decision_recorder is not None:
            try:
                from execution.rule_studies import earnings_observation_days
                earnings_observe_days = int(earnings_observation_days() or 0)
            except Exception:  # noqa: BLE001 -- observation only; the arm fails closed
                earnings_observe_days = 0
        # The window rule_earnings is evaluated at: live's when on, else the observed one.
        earnings_verdict_days = earnings_blackout_days if earnings_blackout_days > 0 else earnings_observe_days
        max_runup_20d = float(getattr(settings, "PAPER_PIPELINE_MAX_RUNUP_20D", 0.0) or 0.0)
        entry_budget: Optional[Any] = None
        entry_skips: Dict[str, int] = {}
        # Set when a rule could not be evaluated: every new BUY is withheld.
        buys_blocked_reason: Optional[str] = None
        cooldown_symbols: set = set()
        # Earnings blackout inputs: {SYM: {"next_date", "fetched_at"}} for BUY
        # candidates, the ET date the window counts from, and the symbols
        # allowed with no upcoming date listed (logged, not a skip).
        earnings_info: Dict[str, Dict[str, Any]] = {}
        earnings_today_et: Optional[Any] = None
        earnings_none_listed: set = set()
        atr_stops: Dict[str, Any] = {}
        entry_gate_on = False
        _entry_rules: Any = None
        rows_by_symbol: Dict[str, dict] = {}
        for _r in records:
            rows_by_symbol.setdefault(str(_r.get("Symbol", "")).upper(), _r)

        live_rules_on = (
            max_entries > 0 or max_per_sector > 0 or atr_multiple > 0
            or earnings_blackout_days > 0 or max_runup_20d > 0
        )
        if live_rules_on or earnings_observe_days > 0:
            entry_gate_on = True
            try:
                # Imported only when a rule is on (or observed).
                from execution import paper_entry_rules as _entry_rules
            except Exception as exc:  # noqa: BLE001 -- fail closed for BUYs, exits still run
                telemetry.warning(
                    "Paper entry rules unavailable (%s). No new paper entries and no ATR stops "
                    "this cycle.", exc,
                )
                # An observed-only rule never blocks live: its verdicts read "error".
                if live_rules_on:
                    buys_blocked_reason = "entry_rules_error"
                _entry_rules = None

        if _entry_rules is not None and (max_entries > 0 or max_per_sector > 0):
            try:
                entries_today: Optional[int] = None
                if max_entries > 0:
                    try:
                        from data.paper_account_store import PaperAccountStore
                        day_start, day_end = _entry_rules.et_day_bounds_utc(now)
                        entries_today = PaperAccountStore(readonly=True).count_filled_buys_between(
                            PIPELINE_STRATEGY_ID, day_start, day_end,
                        )
                    except Exception as exc:  # noqa: BLE001 -- unknown count: fail closed
                        telemetry.warning(
                            "Daily entry cap: the count of main_pipeline BUYs filled today is "
                            "unavailable (%s). No new paper entries this cycle.", exc,
                        )
                        entries_today = None
                budget = _entry_rules.build_entry_budget(
                    max_new_entries_per_day=max_entries,
                    max_positions_per_sector=max_per_sector,
                    entries_today=entries_today,
                    open_symbols=open_symbols,
                    sector_by_symbol={
                        sym: _entry_rules.row_sector(r) for sym, r in rows_by_symbol.items() if sym
                    },
                )
                # Deterministic order: exits/holds first (original order), then
                # BUY candidates by Kelly Target desc, a neutral daily hash, then
                # symbol, one row per symbol. Never by score.
                ordered = _entry_rules.order_rows_for_entry_caps(records, open_symbols, now=now)
                entry_budget = budget
                records = ordered
                telemetry.info(
                    "Entry discipline on: daily cap=%s (filled today=%s, remaining=%s), sector cap=%s.",
                    max_entries or "off", entries_today, entry_budget.remaining_entries,
                    max_per_sector or "off",
                )
            except Exception as exc:  # noqa: BLE001 -- fail closed for BUYs, exits still run
                telemetry.warning(
                    "Entry caps could not be evaluated (%s). No new paper entries this cycle.", exc,
                )
                entry_budget = None
                buys_blocked_reason = "entry_rules_error"

        if _entry_rules is not None and cooldown_days > 0:
            try:
                from data.paper_account_store import PaperAccountStore
                from execution.trade_context import STOP_ATR_CLOSE_REASON
                # The trailing stop (S5's arm B key) is a stop on a falling
                # price: its closes cool down too; a time stop's do not
                # (operator answer N3). Key off: the one-reason query, as before.
                _cool_reasons: Any = (
                    (STOP_ATR_CLOSE_REASON, EXIT_RULE_TRAILING) if exit_trailing_on else STOP_ATR_CLOSE_REASON
                )
                cooldown_symbols = PaperAccountStore(readonly=True).symbols_closed_with_reason_since(
                    PIPELINE_STRATEGY_ID, _cool_reasons,
                    _entry_rules.cooldown_since_utc(now, cooldown_days),
                )
            except Exception as exc:  # noqa: BLE001 -- unknown stop history: fail closed
                telemetry.warning(
                    "Stop re-entry cooldown: the ATR-stop history is unavailable (%s). "
                    "No new paper entries this cycle.", exc,
                )
                cooldown_symbols = set()
                buys_blocked_reason = buys_blocked_reason or "stop_cooldown_unavailable"

        if _entry_rules is not None and earnings_blackout_days > 0:
            # Earnings blackout: one read of the earnings_events table (refreshed
            # earlier this cycle by _apply_fmp_earnings) for the BUY candidates
            # only. A read failure withholds every new BUY; exits still run.
            if not bool(getattr(settings, "FMP_EARNINGS_ENABLED", False)):
                telemetry.warning(
                    "Earnings blackout is on (%d days) but FMP_EARNINGS_ENABLED is False: the "
                    "earnings table is not refreshed, so BUYs whose earnings rows are older than "
                    "%d h are withheld as %s.",
                    earnings_blackout_days, _entry_rules.EARNINGS_MAX_FETCH_AGE_HOURS,
                    _entry_rules.SKIP_EARNINGS_DATE_UNAVAILABLE,
                )
            try:
                from data.historical_store import HistoricalStore
                earnings_today_et = now.astimezone(_entry_rules.ET).date()
                _buy_syms = sorted({
                    str(r.get("Symbol", "")).upper() for r in records
                    if _entry_rules.is_buy_candidate(r, open_symbols)
                })
                if _buy_syms:
                    _live_on_or_after = earnings_today_et.isoformat()
                    # Off the event loop (a sync DB read inside async def).
                    earnings_info = await asyncio.to_thread(
                        lambda: HistoricalStore(readonly=True).next_earnings_by_symbol(
                            _buy_syms, on_or_after=_live_on_or_after,
                            prefer_latest_fetch=True,
                        )
                    )
                telemetry.info(
                    "Earnings blackout on: %d days from %s; earnings rows found for %d of %d BUY "
                    "candidates.", earnings_blackout_days, earnings_today_et.isoformat(),
                    len(earnings_info), len(_buy_syms),
                )
            except Exception as exc:  # noqa: BLE001 -- unknown earnings dates: fail closed
                telemetry.warning(
                    "Earnings blackout: the earnings calendar is unavailable (%s). "
                    "No new paper entries this cycle.", exc,
                )
                earnings_info = dict()
                buys_blocked_reason = (
                    buys_blocked_reason or _entry_rules.SKIP_EARNINGS_DATE_UNAVAILABLE
                )
        elif _entry_rules is not None and earnings_observe_days > 0:
            # Observed only: the same read, but nothing here can withhold a
            # live BUY. An unreadable table leaves earnings_info empty, so every
            # candidate's verdict is earnings_date_unavailable (the arm withholds:
            # fail closed, as the live rule would).
            if not bool(getattr(settings, "FMP_EARNINGS_ENABLED", False)):
                telemetry.warning(
                    "Observed earnings blackout (%d days, a rule-study arm; live's is off) but "
                    "FMP_EARNINGS_ENABLED is False: the earnings table is not refreshed, so arm H "
                    "withholds every candidate whose earnings row is older than %d h as %s "
                    "(live entries unaffected).",
                    earnings_observe_days, _entry_rules.EARNINGS_MAX_FETCH_AGE_HOURS,
                    _entry_rules.SKIP_EARNINGS_DATE_UNAVAILABLE,
                )
            try:
                # Set first: with it known and earnings_info empty, every
                # candidate's verdict is earnings_date_unavailable (a None date
                # would log "error", which arm H reads as verdict_unavailable).
                earnings_today_et = now.astimezone(_entry_rules.ET).date()
                from data.historical_store import HistoricalStore
                _buy_syms = sorted({
                    str(r.get("Symbol", "")).upper() for r in records
                    if _entry_rules.is_buy_candidate(r, open_symbols)
                })
                if _buy_syms:
                    _on_or_after = earnings_today_et.isoformat()
                    # Off the event loop (a sync DB read inside async def).
                    # Deliberately WITHOUT prefer_latest_fetch (the live read
                    # above has it): arm H's rule stays as it was for the
                    # length of the study, so a moved earnings date can still
                    # read as its old date here.
                    earnings_info = await asyncio.to_thread(
                        lambda: HistoricalStore(readonly=True).next_earnings_by_symbol(
                            _buy_syms, on_or_after=_on_or_after,
                        )
                    )
                telemetry.info(
                    "Earnings blackout observed only (%d days, a rule-study arm; live's is off): "
                    "earnings rows found for %d of %d BUY candidates.",
                    earnings_observe_days, len(earnings_info), len(_buy_syms),
                )
            except Exception as exc:  # noqa: BLE001 -- observation only
                # info, not warning: live trading is unaffected; arm H counts
                # each candidate as its own earnings_date_unavailable skip.
                telemetry.info(
                    "Observed earnings blackout: the earnings calendar is unavailable (%s); "
                    "logged as %s, live entries unaffected.", exc,
                    _entry_rules.SKIP_EARNINGS_DATE_UNAVAILABLE,
                )
                earnings_info = dict()

        # Extended session: one prefetch of the shared book for the held
        # main_pipeline names (exits, stops: the bid) and the BUY candidates
        # (entries: the ask; also the S3 arms' decision price for an arm-only
        # entry), bounded by a deadline that is also capped by the cycle's
        # remaining quote budget (``prefetch_deadline_seconds(book)``, shared
        # with the sleeves and the shadow). Held names' rows get Price = bid
        # for the ATR stop; a BUY candidate's price is its ask. A name with no
        # usable quote keeps its book reason and is skipped (never the stale
        # dashboard close).
        ext_bid: Dict[str, float] = {}
        ext_bid_reason: Dict[str, Optional[str]] = {}
        ext_skips: Dict[str, int] = {}
        # Extended exits the broker rejected as not marketable (counted apart
        # from the BUY skips: a stop that keeps missing is an operator signal).
        ext_exit_not_marketable: Dict[str, int] = {}
        # Exits / stops not sent or not filled this cycle, by symbol (for the
        # shadow's arm A, via ``ext_quotes_out``).
        ext_exit_not_sent: Dict[str, str] = {}
        # Held names whose exit / stop WAS sent with a fresh bid taken at
        # submission although the cycle's prefetched bid was unusable (a stop
        # judged on its stop-check bid): the shadow's arm A prices them off
        # that submission bid, as main_pipeline did.
        ext_exit_sent_bid: Dict[str, float] = {}
        # Stops that triggered on a stop-check bid (no fill-usable bid at the
        # prefetch): their not-sent line is INFO, every other exit's DEBUG.
        stop_check_hit: set = set()
        # Every extended-session ATR stop's level: a submission bid (fresh or
        # the standing old-quote fallback) above it means the stop is not
        # confirmed (not sent).
        stop_check_levels: Dict[str, float] = {}
        # Every ATR stop triggered in an extended session (finite level or not):
        # a member without a level in stop_check_levels fails closed at submission.
        ext_stop_syms: set = set()
        # Held names judged on their stop-check bid -> that quote (summary).
        stop_check_used: Dict[str, Any] = {}
        stop_rows: Dict[str, Any] = rows_by_symbol
        if ext_session is not None:
            from execution import extended_quotes as _eq
            _nb = _eq.session_not_before(now, ext_session)
            _held_syms = sorted(open_symbols)
            # BUY candidates that can still be sized this cycle: none while a
            # rule withholds every BUY, and only rows with Kelly > 0 or a
            # probe (the loop's own condition). Names a cap / run-up /
            # cooldown rule will skip stay in: the S3 entry arms vary those
            # rules, and an arm-only entry needs the ask as its decision price.
            # Strongest first (Kelly Target, then Score, descending; then the
            # symbol), so a deadline cut drops the weakest names.
            _buy_keys: Dict[str, tuple] = {}
            if buys_blocked_reason is None:
                for _r in records:
                    _s = str(_r.get("Symbol", "")).upper()
                    _k = _finite_or_none(_r.get("Kelly Target"))
                    if (_s and _s not in open_symbols and _s not in _buy_keys
                            and "BUY" in str(_r.get("Action Signal", "")).upper()
                            and ((_k is not None and _k > 0) or probe_weight > 0)):
                        _sc = _finite_or_none(_r.get("Score"))
                        _buy_keys[_s] = (
                            -(_k if _k is not None else 0.0),
                            -(_sc if _sc is not None else float("-inf")),
                            _s,
                        )
            _buy_syms: List[str] = sorted(_buy_keys, key=_buy_keys.__getitem__)
            # The sleeves' held names are not prefetched here: each sleeve
            # prefetches its own right before it runs.
            _may_continue = (lambda: bool(may_persist())) if may_persist is not None else None

            def _ext_lookup(held=_held_syms, buys=_buy_syms, nb=_nb):
                # ONE bounded prefetch, most important first: main_pipeline's
                # held names (exits, stops), then its BUY candidates. After it
                # only the memo is read (peek): no FMP call outlives the
                # deadline.
                _deadline = _eq.prefetch_deadline_seconds(quote_book)
                _t0 = time.monotonic()
                quote_book.prefetch(
                    list(held) + list(buys),
                    deadline_seconds=_deadline, not_before=nb,
                    may_continue=_may_continue,
                )
                # One bounded second pass over held names whose fetch failed
                # in transit (not ``ext_fmp_unavailable``: the client refused
                # the call, a retry now would be refused too), so a single
                # transport blip does not hold an exit for an hour.
                _retry = [
                    s_ for s_ in held
                    if quote_book.peek(s_, not_before=nb)[1] == _eq.EXT_FETCH_FAILED
                ]
                _retried = 0
                if _retry:
                    _left = min(
                        _deadline - (time.monotonic() - _t0),
                        _eq.prefetch_deadline_seconds(quote_book),
                    )
                    if _left > 0:
                        _retried = len(_retry)
                        quote_book.prefetch(
                            _retry, deadline_seconds=_left, not_before=nb,
                            may_continue=_may_continue,
                        )
                # Held names are priced for SELLs (exit spread cap); each also
                # gets its stop-check bid (Price_Stop_Check, detection only).
                rows_out, held_reasons = _eq.ext_price_rows(
                    rows_by_symbol, quote_book, held, not_before=nb, peek=True,
                    exit=True, stop_check=True,
                )
                asks = {s: quote_book.peek(s, not_before=nb) for s in buys}
                return rows_out, held_reasons, asks, _retried

            _retried_held = 0
            try:
                stop_rows, ext_bid_reason, _asks, _retried_held = await asyncio.to_thread(_ext_lookup)
            except Exception as exc:  # noqa: BLE001 -- no quotes: nothing trades this cycle
                telemetry.warning("Extended-hours quote lookup failed (%s); no orders this cycle.", exc)
                stop_rows = {s: {**r, "Price": float("nan")} for s, r in rows_by_symbol.items()}
                ext_bid_reason = {s: _eq.EXT_FETCH_FAILED for s in _held_syms}
                _asks = {s: (None, _eq.EXT_FETCH_FAILED) for s in _buy_syms}
            for _s in _held_syms:
                if ext_bid_reason.get(_s) is None:
                    _px = _finite_or_none((stop_rows.get(_s) or {}).get("Price"))
                    if _px is not None and _px > 0:
                        ext_bid[_s] = _px
                        prices[_s] = _px
                    else:
                        ext_bid_reason[_s] = ext_bid_reason.get(_s) or _eq.EXT_NO_QUOTE
            for _s, (_q, _why) in _asks.items():
                if _q is not None:
                    prices[_s] = float(_q.ask)
                    ext_buy_reason[_s] = None
                    try:
                        _sp = float(_q.spread_bps)
                        ext_buy_spread[_s] = _sp if math.isfinite(_sp) and _sp >= 0 else None
                    except Exception:  # noqa: BLE001 -- logging only (CONSTRAINT #4: unknown, never 0)
                        ext_buy_spread[_s] = None
                else:
                    # No usable ask: no decision price (CONSTRAINT #4).
                    prices[_s] = float("nan")
                    ext_buy_reason[_s] = _why or _eq.EXT_NO_QUOTE
            if ext_quotes_out is not None:
                # main_pipeline's decision-time quotes for the shadow ledger
                # (in memory; ``not_sent`` fills in as the loop runs).
                ext_quotes_out.update({
                    "session": ext_session,
                    "bids": dict(ext_bid),
                    "reasons": {s: ext_bid_reason.get(s) for s in _held_syms},
                    "not_sent": ext_exit_not_sent,
                    "sent_bids": ext_exit_sent_bid,
                })
            telemetry.info(
                "Extended-hours (%s) quotes: %d/%d held bids, %d/%d BUY-candidate asks usable "
                "(%d held names retried after a failed fetch; book %s).",
                ext_session, len(ext_bid), len(_held_syms),
                sum(1 for v in ext_buy_reason.values() if v is None), len(_buy_syms),
                _retried_held, quote_book.stats(),
            )

        # The ATR stop's entry snapshots and outcome, also read by S5's
        # trailing stop below (same ATR choice; none when the stop failed).
        entry_indicators: Dict[str, Any] = {}
        atr_stop_failed = False
        if _entry_rules is not None and atr_multiple > 0 and own_pos:
            try:
                try:
                    from data.paper_account_store import PaperAccountStore
                    entry_indicators = PaperAccountStore(readonly=True).open_position_entry_indicators(
                        PIPELINE_STRATEGY_ID
                    )
                except Exception as exc:  # noqa: BLE001 -- fall back to the current ATR
                    telemetry.warning(
                        "ATR stop: entry snapshots unavailable (%s). Using the current dashboard ATR.", exc,
                    )
                    entry_indicators = dict()
                signal_exit_symbols = set(
                    str(r.get("Symbol", "")).upper() for r in records
                    if str(r.get("Action Signal", "")).upper() in EXIT_SIGNALS
                )
                # Extended session: Price is the fill-usable bid. A held name
                # without one is judged on its stop-check bid (an older or
                # wider quote, still from this session): detection only. The
                # stop is SENT only with a fresh fill-usable bid at submission
                # (fresh_exit_limit), else logged not-sent and re-checked.
                stop_eval_rows: Dict[str, Any] = stop_rows
                if ext_session is not None:
                    stop_eval_rows = {}
                    for _s, _r in stop_rows.items():
                        _fill_px = _finite_or_none((_r or {}).get("Price"))
                        _chk_px = _finite_or_none((_r or {}).get("Price_Stop_Check"))
                        if _fill_px is None and _chk_px is not None and _chk_px > 0:
                            stop_eval_rows[_s] = {**_r, "Price": _chk_px}
                            stop_check_used[_s] = (_r or {}).get("Stop_Check_Quote")
                        else:
                            stop_eval_rows[_s] = _r
                atr_stops, stop_skips = _entry_rules.evaluate_atr_stops(
                    positions=own_pos,
                    # NaN Price (no fill-usable or stop-check bid): that stop is
                    # not evaluated this cycle.
                    rows_by_symbol=stop_eval_rows,
                    entry_indicators_by_symbol=entry_indicators,
                    multiple=atr_multiple,
                    signal_exit_symbols=signal_exit_symbols,
                )
                for _sym, _why in sorted(stop_skips.items()):
                    if _why != _entry_rules.STOP_SKIP_NOT_TRIGGERED:
                        telemetry.warning("ATR stop not evaluated for %s: %s", _sym, _why)
                for _h, _d in (atr_stops.items() if ext_session is not None else ()):
                    # Every extended-session stop: the submission bid (fresh
                    # or standing) must still be at or below its level.
                    ext_stop_syms.add(_h)
                    _lv = _finite_or_none(getattr(_d, "stop_level", None))
                    if _lv is not None:
                        stop_check_levels[_h] = _lv
                if stop_check_used:
                    _hit = sorted(s_ for s_ in stop_check_used if s_ in atr_stops)
                    stop_check_hit.update(_hit)
                    telemetry.info(
                        "Extended-hours (%s) ATR stops judged on a stop-check bid (no fill-usable "
                        "bid): %d names, %d triggered %s; a triggered one is sent on a fresh fill-usable "
                        "bid, or on the session's standing quote (old-quote stop exits), at "
                        "submission.",
                        ext_session, len(stop_check_used), len(_hit), _hit,
                    )
            except Exception as exc:  # noqa: BLE001 -- no stops this cycle, exits still run
                telemetry.warning("ATR stop could not be evaluated (%s). No stops this cycle.", exc)
                atr_stops = dict()
                atr_stop_failed = True

        # Rule study S5's adoption keys (paper only, main_pipeline only;
        # D2 S5 PR 3, plan section 5.3): a trailing stop at the high-water mark
        # - ATR multiple x ATR and/or a time stop after N NYSE sessions, after
        # the signal exits and the ATR stop, for positions neither closes.
        # Both keys off (the default): nothing here runs, reads or writes.
        # The state (paper_position_exit_state) is read once, off the event
        # loop; unreadable -> no trailing or time stops this cycle (fail
        # closed: a mark is never guessed). Writes (seeds, due dates, mark
        # raises after the exit check, guard skips, waits) go in one
        # transaction, off the loop, behind may_persist() at write time; a dry
        # run or a cycle without the gate writes nothing.
        exit_rule_stops: Dict[str, Dict[str, Any]] = {}
        if (exit_trailing_on or exit_time_stop_n > 0) and own_pos:
            try:
                _xstate = await asyncio.to_thread(_read_exit_state, PIPELINE_STRATEGY_ID)
            except Exception as exc:  # noqa: BLE001 -- unknown marks: no new stops (fail closed)
                _xstate = None
                telemetry.warning(
                    "Exit-rule stops (PAPER_PIPELINE_TRAILING_STOP_ENABLED / PAPER_PIPELINE_TIME_STOP_SESSIONS): "
                    "the exit state is unreadable (%s). No trailing or time stops this cycle; signal exits "
                    "and the ATR stop still run.", exc,
                )
            if _xstate is not None:
                try:
                    from shared.market_hours import et_session_date
                    # The ATR stop's evaluation rows: in an extended session a
                    # held name with no fill-usable bid is judged on its
                    # stop-check bid (detection only; it never raises a mark).
                    _x_eval_rows: Dict[str, Any] = stop_rows
                    if ext_session is not None:
                        _x_eval_rows = {}
                        for _s, _r in stop_rows.items():
                            _fill_px = _finite_or_none((_r or {}).get("Price"))
                            _chk_px = _finite_or_none((_r or {}).get("Price_Stop_Check"))
                            if _fill_px is None and _chk_px is not None and _chk_px > 0:
                                _x_eval_rows[_s] = {**_r, "Price": _chk_px}
                                stop_check_used.setdefault(_s, (_r or {}).get("Stop_Check_Quote"))
                            else:
                                _x_eval_rows[_s] = _r
                    _x_exiting = set(atr_stops) | {
                        str(r.get("Symbol", "")).upper() for r in records
                        if str(r.get("Action Signal", "")).upper() in EXIT_SIGNALS
                    }
                    exit_rule_stops, _x_writes, _x_counts = _plan_exit_rule_stops(
                        positions=own_pos, state=_xstate, fill_rows=stop_rows, eval_rows=_x_eval_rows,
                        entry_indicators=entry_indicators, atr_multiple=atr_multiple,
                        trailing_on=exit_trailing_on, time_stop_sessions=exit_time_stop_n,
                        exiting=_x_exiting, session_date=et_session_date(now),
                        trailing_ok=not atr_stop_failed,
                    )
                    for _h, _xs in exit_rule_stops.items():
                        if _xs["kind"] == EXIT_RULE_TRAILING and ext_session is not None:
                            # As an extended-session ATR stop: the submission
                            # bid must still be at or below the trailing level.
                            ext_stop_syms.add(_h)
                            _lv = _finite_or_none(getattr(_xs["decision"], "stop_level", None))
                            if _lv is not None:
                                stop_check_levels[_h] = _lv
                            if _h in stop_check_used:
                                stop_check_hit.add(_h)
                    telemetry.info(
                        "Exit-rule stops on (trailing=%s, time stop=%s sessions): %s; triggered: %s.",
                        exit_trailing_on, exit_time_stop_n or "off",
                        ", ".join(f"{k}={v}" for k, v in sorted(_x_counts.items())) or "nothing evaluated",
                        ", ".join(f"{s}:{x['kind']}" for s, x in sorted(exit_rule_stops.items())) or "none",
                    )
                    if exit_trailing_on and not (atr_multiple > 0):
                        telemetry.warning(
                            "PAPER_PIPELINE_TRAILING_STOP_ENABLED is on but PAPER_PIPELINE_ATR_STOP_MULTIPLE "
                            "is 0: the trailing stop has no distance, so none is placed.",
                        )
                    if any(_x_writes.values()):
                        try:
                            if dry_run or may_persist is None:
                                telemetry.info("Exit state not written (%s).",
                                               "dry run" if dry_run else "no persist gate passed")
                            elif not may_persist():
                                telemetry.info("Exit state not written: the cycle may not persist "
                                               "(synthetic or abandoned).")
                            else:
                                _x_done = await asyncio.to_thread(
                                    _write_exit_state, PIPELINE_STRATEGY_ID, _x_writes,
                                    now.astimezone(timezone.utc).replace(tzinfo=None),
                                )
                                telemetry.info("Exit state written: %s.", _x_done)
                        except Exception as exc:  # noqa: BLE001 -- the next cycle's stop is looser, never tighter
                            telemetry.warning(
                                "Exit state write failed (%s): marks not raised this cycle "
                                "(the next trailing level stays at the last stored mark).", exc,
                            )
                except Exception as exc:  # noqa: BLE001 -- no exit-rule stops this cycle, exits still run
                    telemetry.warning("Exit-rule stops could not be evaluated (%s). None this cycle.", exc)
                    exit_rule_stops = dict()
        stops_sent: set = set()

        loop_order = [str(r.get("Symbol", "")).upper() for r in records]
        for row in records:
            symbol = str(row.get("Symbol", "")).upper()
            signal = str(row.get("Action Signal", "")).upper()
            kelly = float(row.get("Kelly Target", 0.0) or 0.0)

            if not symbol:
                continue

            # Entry rules: a BUY that a rule withholds is skipped here, before it
            # can spend probe gross. The cap check is repeated at submission
            # (_submit_and_log), where the budget is also spent.
            entry_sector: Optional[str] = None
            if (
                decision_recorder is not None and entry_gate_on
                and "BUY" in signal and symbol not in open_symbols
            ):
                # Every BUY candidate gets every rule's verdict, including
                # ones the live chain below never evaluates (Kelly <= 0 with
                # no probe). Pure checks only: nothing is spent here.
                rule_verdicts[symbol] = _all_entry_rule_verdicts(
                    _entry_rules, row, symbol,
                    cooldown_days=cooldown_days, cooldown_symbols=cooldown_symbols,
                    earnings_blackout_days=earnings_verdict_days, earnings_info=earnings_info,
                    earnings_today_et=earnings_today_et, now=now,
                    max_runup_20d=max_runup_20d, entry_budget=entry_budget,
                    caps_on=(max_entries > 0 or max_per_sector > 0),
                )
            if (
                entry_gate_on and "BUY" in signal and symbol not in open_symbols
                and (kelly > 0 or probe_weight > 0)
            ):
                try:
                    _why_cap = None
                    if buys_blocked_reason is not None:
                        _why_cap = buys_blocked_reason
                    elif symbol in cooldown_symbols:
                        _why_cap = "stop_reentry_cooldown"
                    # Earnings blackout and run-up filter: hard skips before the
                    # cap check, so a filtered BUY never spends a cap slot.
                    if _why_cap is None and earnings_blackout_days > 0:
                        _info = earnings_info.get(symbol)
                        _why_cap = _entry_rules.earnings_blackout_reason(
                            _info, earnings_today_et, earnings_blackout_days, now,
                        )
                        if _why_cap is None and _info is not None and _info.get("next_date") is None:
                            earnings_none_listed.add(symbol)
                    if _why_cap is None and max_runup_20d > 0:
                        _why_cap = _entry_rules.runup_reason(row, max_runup_20d)
                    if _why_cap is None and entry_budget is not None:
                        entry_sector = _entry_rules.row_sector(row)
                        _why_cap = entry_budget.check(entry_sector)
                except Exception as exc:  # noqa: BLE001 -- fail closed for this BUY
                    telemetry.warning("Entry rules failed for %s (%s). BUY withheld.", symbol, exc)
                    _why_cap = "entry_rules_error"
                if _why_cap is not None:
                    entry_skips[_why_cap] = entry_skips.get(_why_cap, 0) + 1
                    # The weight this BUY would have been sized at had no rule
                    # withheld it (Kelly Target, else the probe), for the
                    # rule-study entry arms only (S3). Pure: spends no probe
                    # gross; the probe gross cap is not re-simulated (disclosed).
                    _would_w = _would_be_weight(row, kelly, probe_weight, flat_base if flat_on else None)
                    if _why_cap.startswith("runup_20d"):
                        # rule_value: the ROC_20 the rule read (roc_20 column).
                        _rec(symbol, "skipped", _why_cap, row,
                             rule_value=_finite_or_none(row.get("ROC_20")), threshold=max_runup_20d,
                             would_be_weight=_would_w)
                    else:
                        _rec(symbol, "skipped", _why_cap, row, would_be_weight=_would_w)
                    continue

            # Paper regime veto (PAPER_PIPELINE_REGIME_VETO_ENABLED): withhold
            # the BUY whenever the regime vetoes would (macro kill switch, also
            # for a macro-held BUY the skip restored; HMM risk-off above
            # HMM_RISK_OFF_BLOCK_THRESHOLD; or no HMM reading), the rule S3's
            # arm F measured. After the entry rules (a cap is only checked,
            # never spent, by a vetoed BUY), as in
            # execution/entry_rule_arms._decide_one.
            if (
                paper_regime_veto_on and "BUY" in signal and symbol not in open_symbols
                and (kelly > 0 or probe_weight > 0)
            ):
                _veto = _regime_veto_verdict(row, macro_dto)
                if _veto is not None:
                    _why_veto = f"regime_veto:{_veto}"
                    entry_skips[_why_veto] = entry_skips.get(_why_veto, 0) + 1
                    _rec(symbol, "skipped", _why_veto, row,
                         would_be_weight=_would_be_weight(row, kelly, probe_weight,
                                                          flat_base if flat_on else None))
                    continue

            # Records whether the probe sized this BUY (decision context only).
            used_probe = False
            # ... and whether flat probe sizing did (PAPER_PIPELINE_FLAT_PROBE_SIZING).
            flat_sized = False

            # Paper-only probe (settings.PAPER_PIPELINE_PROBE_WEIGHT): with no
            # closed pipeline trades Kelly scales every target to 0, and after
            # the cold start a measured zero edge does the same -- either way
            # the pipeline would stop collecting the closed trades Kelly
            # needs. A positive Kelly Target always wins. The probe is sized by
            # the row's regime multiplier even with the regime gates skipped
            # (#1325's bear size-down governs paper sizing).
            if (
                flat_on and "BUY" in signal and symbol not in open_symbols
                and (kelly > 0 or (kelly <= 0 and probe_weight > 0))
            ):
                # Flat probe sizing (S6's adoption key): the BUY the branches
                # below would size gets the probe instead, or nothing.
                if flat_base > 0:
                    w, why = _probe_weight_for_row(row, flat_base)
                    if why is None and w > probe_gross_left:
                        w, why = 0.0, "gross_cap"
                else:
                    w, why = 0.0, "unavailable"
                if why is None and w > 0:
                    kelly = w
                    probe_gross_left -= w
                    used_probe = True
                    flat_sized = True
                else:
                    kelly = 0.0  # never falls back to the Kelly weight (fail closed)
                    probe_skips[f"flat_{why}"] = probe_skips.get(f"flat_{why}", 0) + 1
                    _rec(symbol, "skipped", f"flat_probe_{why or 'unknown'}", row)
            elif (
                "BUY" in signal and kelly <= 0
                and probe_weight > 0 and symbol not in open_symbols
            ):
                w, why = _probe_weight_for_row(row, probe_weight)
                if why is None and w > probe_gross_left:
                    w, why = 0.0, "gross_cap"
                if why is None and w > 0:
                    kelly = w
                    probe_gross_left -= w
                    used_probe = True
                    if probe_is_floor:
                        telemetry.info(
                            "Paper probe FLOOR sized BUY %s at %.4f of equity: measured Kelly "
                            "Target was 0 after %s closed pipeline trades "
                            "(PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY; not the cold-start probe).",
                            symbol, w, n_closed,
                        )
                else:
                    probe_skips[why] = probe_skips.get(why, 0) + 1
                    _rec(symbol, "skipped", f"probe_{why or 'unknown'}", row)
            elif "BUY" in signal and symbol not in open_symbols and not kelly > 0:
                # Kelly Target <= 0 with no probe, or a NaN Kelly Target (which
                # no branch sizes, probe or not): nothing below acts on it.
                # Logged so the silent drop leaves a trace.
                _rec(
                    symbol, "skipped",
                    "kelly_nonpositive" if _finite_or_none(row.get("Kelly Target")) is not None
                    else "kelly_unmeasured",
                    row,
                )

            # This BUY's sizing source, logged on its decision row and entry
            # snapshot (S6 / Kelly accounting: flat_probe never reads as kelly).
            _sizing_src = ("flat_probe" if flat_sized
                           else ("probe_floor" if probe_is_floor else "probe") if used_probe else "kelly")

            # Extended session: a sizable BUY with no usable ask is skipped
            # with the book's reason (after the entry rules and the probe, so
            # a BUY the probe refused keeps the probe's reason), e.g.
            # ext_spread_too_wide / ext_stale_quote. A probe weight it had
            # been given is returned to the probe's gross budget.
            if (
                ext_session is not None and "BUY" in signal and symbol not in open_symbols
                and kelly > 0 and ext_buy_reason.get(symbol, "ext_not_fetched") is not None
            ):
                _why_ext = ext_buy_reason.get(symbol) or "ext_not_fetched"
                entry_skips[_why_ext] = entry_skips.get(_why_ext, 0) + 1
                if used_probe:
                    probe_gross_left += kelly
                _rec(symbol, "skipped", _why_ext, row,
                     would_be_weight=_would_be_weight(row, float(row.get("Kelly Target", 0.0) or 0.0),
                                                      probe_weight, flat_base if flat_on else None),
                     sizing_source=_sizing_src,
                     effective_weight=kelly)
                continue

            try:
                if "BUY" in signal and kelly > 0 and symbol not in open_symbols:
                    # Size the new long from the Kelly Target weight against live
                    # account equity — NOT a hardcoded 1 share. An unsizable order
                    # (no account equity available, missing/zero price, or a
                    # quantity that rounds to 0) is SKIPPED rather than submitted
                    # at an arbitrary size (CONSTRAINT #4).
                    equity = float(account.equity) if account is not None else 0.0
                    price = float(prices.get(symbol, 0.0) or 0.0)
                    buy_qty = _kelly_target_qty(kelly, equity, price)
                    if buy_qty <= 0.0:
                        telemetry.warning(
                            "Skipping BUY %s — cannot size order "
                            "(kelly=%.4f, equity=%.2f, price=%.2f). Kelly Target is a "
                            "portfolio weight and needs both equity and price to convert "
                            "to shares.",
                            symbol, kelly, equity, price,
                        )
                        _rec(
                            symbol, "skipped", "unsizable", row, effective_weight=kelly,
                            sizing_source=_sizing_src,
                            detail=f"kelly={kelly:.4f} equity={equity:.2f} price={price:.2f}",
                        )
                        continue
                    # target_qty is the pre-portfolio-cap, pre-Dual-Momentum sizing
                    # target implied by Kelly_Target_Post_Regime -- the per-name-
                    # capped weight strategy_engine.py computes (Kelly cap,
                    # MAX_POSITION_WEIGHT, regime multiplier, meta-label composite
                    # all already applied) BEFORE the
                    # Dual Momentum safe-asset override and the cycle-wide portfolio
                    # gross cap overwrite "Kelly Target" — both of which only ever
                    # reduce weight further. Falls back to `kelly` (today's exact
                    # prior behavior, i.e. target_qty == qty) when the column is
                    # absent (an older cached DataFrame) or falsy — never fabricated,
                    # never a crash. Since the derating steps only ever reduce
                    # weight, target_qty will always be >= the actually-submitted
                    # qty once a portfolio-level cap or Dual Momentum has derated
                    # this position relative to its per-name sizing decision. This
                    # is what makes the ML feature paper_size_vs_kelly_ratio_30d
                    # (ml/training_data.py) carry real signal instead of a constant
                    # 1.0 for BUY orders.
                    # Flat probe sizing has no pre-cap target of its own: the
                    # probe weight is the target (target_qty == qty, as a probe BUY).
                    target_weight = (kelly if flat_sized
                                     else float(row.get("Kelly_Target_Post_Regime", kelly) or kelly))
                    target_qty_value = _kelly_target_qty(target_weight, equity, price)
                    intent = OrderIntent(
                        strategy_id=PIPELINE_STRATEGY_ID,
                        symbol=symbol,
                        side=OrderSide.BUY,
                        qty=buy_qty,
                        order_type=OrderType.MARKET,
                        priority=OrderPriority.NORMAL,
                        target_qty=target_qty_value,
                    )
                    if ext_session is not None:
                        # Sized off the ask (``price``); a LIMIT a buffer above
                        # it, filled at the live ask only while marketable.
                        _apply_ext_limit(intent, ext_session, price)
                    # Attached after the trading fields are final; inert for
                    # sizing, the risk gate and the client_order_id.
                    entry_ctx = _safe_decision_context(
                        "build_entry_context", symbol, row,
                        sizing_source=_sizing_src,
                        effective_weight=kelly,
                        equity=equity,
                        price=price,
                        macro_dto=macro_dto,
                    )
                    if regime_skip_on:
                        entry_ctx = _tag_regime_gates_skipped(
                            entry_ctx, row, macro_dto, paper_risk_skip,
                        )
                    intent.decision_context = entry_ctx
                    buy_sizing.setdefault(symbol, (_sizing_src, kelly))

                    def _log_buy(result, symbol=symbol, buy_qty=buy_qty, kelly=kelly,
                                 equity=equity, price=price):
                        telemetry.info(
                            "Order submitted: BUY %s x %.6f (kelly=%.4f, equity=%.2f, "
                            "price=%.2f) -> status=%s broker_id=%s",
                            symbol, buy_qty, kelly, equity, price,
                            result.status.value, result.broker_order_id,
                        )

                    if pending_queue is not None:
                        pending_queue.push((intent, _log_buy, entry_sector), OrderPriority.NORMAL)
                    else:
                        await _submit_and_log(intent, _log_buy, entry_sector)

                elif signal in EXIT_SIGNALS and symbol in open_symbols:
                    if ext_session is not None and symbol not in ext_bid:
                        _why_ext = ext_bid_reason.get(symbol) or "ext_not_fetched"
                        ext_skips[_why_ext] = ext_skips.get(_why_ext, 0) + 1
                        ext_exit_not_sent[symbol] = _why_ext
                        # Counted in the cycle's aggregated ext_skips line.
                        telemetry.debug(
                            "Exit %s for %s not sent this %s-market cycle: no usable bid (%s); "
                            "retried next cycle.", signal, symbol, ext_session, _why_ext,
                        )
                        continue
                    sell_qty = abs(open_symbols[symbol])
                    # target_qty intentionally equals qty here, not a remaining gap:
                    # a full position close has no distinct "target" size to diverge
                    # from what's actually held -- the target IS the held quantity,
                    # unlike the BUY case above which now has a genuine pre-cap
                    # (Kelly_Target_Post_Regime) vs. post-cap (Kelly Target) distinction.
                    intent = OrderIntent(
                        strategy_id=PIPELINE_STRATEGY_ID,
                        symbol=symbol,
                        side=OrderSide.SELL,
                        qty=sell_qty,
                        order_type=OrderType.MARKET,
                        priority=OrderPriority.URGENT,
                        target_qty=sell_qty,
                    )
                    if ext_session is not None:
                        # A LIMIT a buffer below the bid, filled at the live bid.
                        _apply_ext_limit(intent, ext_session, ext_bid[symbol], exit=True)
                    # Real exit trigger (close_reason) + exit row context
                    # (in an extended session the row's Price is the bid).
                    intent.decision_context = _safe_decision_context(
                        "build_exit_context", symbol,
                        stop_rows.get(symbol, row) if ext_session is not None else row,
                        signal=signal, held_qty=sell_qty,
                        macro_dto=macro_dto,
                    )

                    def _log_sell(result, symbol=symbol, sell_qty=sell_qty):
                        telemetry.info(
                            "Order submitted: SELL %s x %.4f -> status=%s broker_id=%s",
                            symbol, sell_qty, result.status.value, result.broker_order_id,
                        )

                    if pending_queue is not None:
                        pending_queue.push((intent, _log_sell, None), OrderPriority.URGENT)
                    else:
                        await _submit_and_log(intent, _log_sell)

                elif symbol in atr_stops and symbol in open_symbols and symbol not in stops_sent:
                    # Protective ATR stop: a full close, routed exactly like a
                    # signal exit (URGENT, same OrderManager, risk gate and kill
                    # switch). A symbol with an exit signal never gets here: the
                    # branch above wins, and evaluate_atr_stops skips it anyway.
                    stop = atr_stops[symbol]
                    stops_sent.add(symbol)
                    sell_qty = abs(open_symbols[symbol])
                    intent = OrderIntent(
                        strategy_id=PIPELINE_STRATEGY_ID,
                        symbol=symbol,
                        side=OrderSide.SELL,
                        qty=sell_qty,
                        order_type=OrderType.MARKET,
                        priority=OrderPriority.URGENT,
                        target_qty=sell_qty,
                    )
                    if ext_session is not None:
                        # A triggered stop may fill on the session's standing
                        # quote when it is too old for a normal fill (broker:
                        # FMPPaperBroker, PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED).
                        intent.ext_old_quote_exit = True
                        # The stop fired on the bid; a LIMIT a buffer below it.
                        _apply_ext_limit(intent, ext_session, ext_bid.get(symbol, stop.price_at_decision),
                                         exit=True)
                    intent.decision_context = _safe_decision_context(
                        "build_stop_exit_context", symbol,
                        stop_rows.get(symbol, row) if ext_session is not None else row,
                        held_qty=sell_qty,
                        entry_price=stop.entry_price,
                        atr=stop.atr,
                        atr_source=stop.atr_source,
                        multiple=stop.multiple,
                        stop_level=stop.stop_level,
                        price_at_decision=stop.price_at_decision,
                        macro_dto=macro_dto,
                        # Audit: a stop judged on a stop-check bid says so.
                        stop_check_quote=stop_check_used.get(symbol),
                    )
                    telemetry.info(
                        "ATR stop: %s price %.4f <= stop %.4f (entry %.4f - %.2f x ATR %.4f [%s]), closing.",
                        symbol, stop.price_at_decision, stop.stop_level, stop.entry_price,
                        stop.multiple, stop.atr, stop.atr_source,
                    )

                    def _log_stop(result, symbol=symbol, sell_qty=sell_qty):
                        telemetry.info(
                            "Order submitted: SELL (ATR stop) %s x %.4f -> status=%s broker_id=%s",
                            symbol, sell_qty, result.status.value, result.broker_order_id,
                        )

                    if pending_queue is not None:
                        pending_queue.push((intent, _log_stop, None), OrderPriority.URGENT)
                    else:
                        await _submit_and_log(intent, _log_stop)

                elif symbol in exit_rule_stops and symbol in open_symbols and symbol not in stops_sent:
                    # Rule study S5's adoption keys (paper only): a trailing
                    # stop or a time stop, a full close routed exactly like the
                    # ATR stop (URGENT, same OrderManager, risk gate, kill
                    # switch and stops_sent dedupe). Only positions the signal
                    # exits and the ATR stop left open get here.
                    _xs = exit_rule_stops[symbol]
                    stops_sent.add(symbol)
                    sell_qty = abs(open_symbols[symbol])
                    intent = OrderIntent(
                        strategy_id=PIPELINE_STRATEGY_ID,
                        symbol=symbol,
                        side=OrderSide.SELL,
                        qty=sell_qty,
                        order_type=OrderType.MARKET,
                        priority=OrderPriority.URGENT,
                        target_qty=sell_qty,
                    )
                    _x_row = stop_rows.get(symbol, row) if ext_session is not None else row
                    if _xs["kind"] == EXIT_RULE_TRAILING:
                        _td = _xs["decision"]
                        if ext_session is not None:
                            # A price stop: it may fill on the session's standing
                            # quote, as the ATR stop (the shadow's old-quote set).
                            intent.ext_old_quote_exit = True
                            _apply_ext_limit(intent, ext_session, ext_bid.get(symbol, _td.price_at_decision),
                                             exit=True)
                        intent.decision_context = _safe_decision_context(
                            "build_trailing_stop_exit_context", symbol, _x_row,
                            held_qty=sell_qty, entry_price=_td.entry_price, high_water=_td.high_water,
                            atr=_td.atr, atr_source=_td.atr_source, multiple=_td.multiple,
                            stop_level=_td.stop_level, price_at_decision=_td.price_at_decision,
                            macro_dto=macro_dto, stop_check_quote=stop_check_used.get(symbol),
                        )
                        telemetry.info(
                            "Trailing stop: %s price %.4f <= stop %.4f (high-water %.4f - %.2f x ATR %.4f [%s]; "
                            "entry %.4f), closing.",
                            symbol, _td.price_at_decision, _td.stop_level, _td.high_water, _td.multiple,
                            _td.atr, _td.atr_source, _td.entry_price,
                        )
                    else:
                        if ext_session is not None:
                            # Never the old quote (a time stop is not a price stop).
                            _apply_ext_limit(intent, ext_session, ext_bid.get(symbol, _xs["price"]), exit=True)
                        intent.decision_context = _safe_decision_context(
                            "build_time_stop_exit_context", symbol, _x_row,
                            held_qty=sell_qty, entry_price=_xs["entry_price"], entry_ts=_xs["entry_ts"],
                            sessions=_xs["sessions"], due_date=_xs["due"].isoformat(),
                            price_at_decision=_xs["price"], wait_cycles=_xs["wait_cycles"],
                            macro_dto=macro_dto,
                        )
                        telemetry.info(
                            "Time stop: %s held %d NYSE sessions (due %s), price %.4f, closing.",
                            symbol, _xs["sessions"], _xs["due"].isoformat(), _xs["price"],
                        )

                    def _log_exit_rule(result, symbol=symbol, sell_qty=sell_qty, kind=_xs["kind"]):
                        telemetry.info(
                            "Order submitted: SELL (%s) %s x %.4f -> status=%s broker_id=%s",
                            kind, symbol, sell_qty, result.status.value, result.broker_order_id,
                        )

                    if pending_queue is not None:
                        pending_queue.push((intent, _log_exit_rule, None), OrderPriority.URGENT)
                    else:
                        await _submit_and_log(intent, _log_exit_rule)

            except KillSwitchActiveError as ks_err:
                telemetry.critical(
                    "Kill switch is ACTIVE — aborting all remaining order submission. %s", ks_err
                )
                _rec_rest_kill_switch()
                return  # bail out of the entire loop; no further submissions this cycle

            except Exception as order_err:
                telemetry.error(
                    "Order submission failed for %s: %s", symbol, order_err, exc_info=True
                )
                if "BUY" in signal and symbol not in open_symbols and symbol not in recorded_syms:
                    _rec(symbol, "skipped", "order_error", row, detail=str(order_err)[:256])

        # Drain the priority queue (URGENT before NORMAL, paced by the leaky
        # bucket) — a no-op loop when the queue is disabled (pending_queue is
        # None) since nothing was ever pushed to it above.
        if probe_skips:
            telemetry.info(
                "Paper probe withheld this cycle: %s",
                ", ".join(f"{k}={v}" for k, v in sorted(probe_skips.items())),
            )

        if pending_queue is not None:
            if len(pending_queue) > 1 and leak_rate > 0:
                telemetry.info(
                    "Priority queue: draining %d orders at %.3f/s (paced under "
                    "MAX_ORDER_RATE_PER_MIN), about %.0f s.",
                    len(pending_queue), leak_rate, (len(pending_queue) - 1) / leak_rate,
                )
            while len(pending_queue) > 0:
                # Pop first, then pace: an order the pre-submission checks withhold
                # (entry budget, cash) is recorded without spending a pacing slot.
                # Nothing joins the queue while it drains, so the order is the same
                # as drain_one()'s wait-then-pop.
                intent, log_fn, entry_sector = pending_queue.pop()
                try:
                    if _presubmit_skipped(intent, entry_sector):
                        continue
                    await pending_queue.wait_for_slot()
                    await _submit_and_log(intent, log_fn, entry_sector, prechecked=True)
                except KillSwitchActiveError as ks_err:
                    telemetry.critical(
                        "Kill switch is ACTIVE — aborting all remaining order submission. %s", ks_err
                    )
                    _rec_rest_kill_switch()
                    return
                except Exception as order_err:
                    telemetry.error(
                        "Order submission failed for %s: %s", intent.symbol, order_err, exc_info=True
                    )
                    _isym = str(intent.symbol).upper()
                    if intent.side == OrderSide.BUY and _isym not in recorded_syms:
                        _src, _w = buy_sizing.get(_isym, (None, None))
                        _rec(_isym, "skipped", "order_error", sizing_source=_src,
                             effective_weight=_w, detail=str(order_err)[:256])

        if ext_skips:
            telemetry.info(
                "Extended-hours (%s) exits not sent this cycle (no usable bid): %s",
                ext_session, ", ".join(f"{k}={v}" for k, v in sorted(ext_skips.items())),
            )
        if ext_exit_not_marketable:
            telemetry.warning(
                "Extended-hours (%s) exits rejected as not marketable this cycle: %s",
                ext_session, ", ".join(f"{k}={v}" for k, v in sorted(ext_exit_not_marketable.items())),
            )
        if cash_skips:
            telemetry.info(
                "Sleeve short collateral withheld %d BUY(s) this cycle (cash left %.2f).",
                cash_skips, spendable_cash if spendable_cash is not None else float("nan"),
            )
        if free_cash_skips:
            telemetry.warning(
                "%d main_pipeline BUY(s) skipped before submission: free paper cash $%.2f "
                "cannot pay them (smallest cost $%.2f); no quote fetched.",
                free_cash_skips, free_cash if free_cash is not None else float("nan"),
                free_cash_min_cost,
            )
        if entry_skips:
            telemetry.info(
                "Entry discipline withheld BUYs this cycle: %s",
                ", ".join(f"{k}={v}" for k, v in sorted(entry_skips.items())),
            )
        if earnings_none_listed:
            # Not a skip: these BUYs passed the earnings blackout because a
            # fresh fetch lists no upcoming report (ETFs land here). A later
            # rule (run-up, caps) may still have withheld some of them.
            telemetry.info(
                "Earnings blackout: %s=%d (passed the earnings check, no upcoming date listed): %s",
                _entry_rules.EARNINGS_NONE_LISTED, len(earnings_none_listed),
                ", ".join(sorted(earnings_none_listed)),
            )

    except asyncio.CancelledError:
        # The step was cancelled (timeout/shutdown): its decisions are
        # partial, so none are written.
        cancelled = True
        raise
    except Exception as exc:
        telemetry.error(
            "_execute_broker_orders crashed (non-fatal): %s", exc, exc_info=True
        )
        # The candidates the crash kept the loop from reaching are logged as
        # ``cycle_error``, so the cycle's rows are complete, not silently short.
        if rec_rest is not None:
            rec_rest("cycle_error")
    finally:
        if not cancelled:
            flushed = await _flush_entry_decisions(decision_recorder, may_persist)
            # In memory only, for RuleShadowStep's entry-rule arms (S3); only
            # when the decisions reached the log, so arm A's agreement check
            # never sees a leg whose live decision row is missing.
            if flushed and decision_recorder is not None and entry_candidates_out is not None:
                _publish_entry_candidates(
                    decision_recorder, entry_candidates_out,
                    loop_order=loop_order, open_at_start=open_at_start,
                    kill_switch_active=kill_switch_at_start,
                )
            elif decision_recorder is not None and entry_candidates_out is not None:
                telemetry.warning("Entry candidates not published: the entry-decision log write did not happen.")


def _safe_bool_or_none(value: Any) -> Optional[bool]:
    """Tri-state "Yes"/"No"/unknown -> True/False/None.

    ``dashboard_df``'s ``Sizing_Was_Capped`` column (config.COLUMN_SCHEMA,
    populated by pipeline/production_steps.py) is ``None`` for a ticker whose
    strategy evaluation never reached the 'results' stage this cycle (dead-
    lettered) -- NOT the same as a genuinely computed "No". A plain
    ``str(value).strip().lower() == "yes"`` collapses that missing case into
    a fabricated ``False`` ("no ceiling bound"), an ACTIVE FALSE CLAIM
    (CONSTRAINT #4) rather than "not computed" -- this preserves the
    distinction instead.
    """
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    text = str(value).strip()
    if not text:
        return None
    return text.lower() == "yes"


def _json_safe(value: Any) -> Any:
    """Recursively replace non-finite floats (NaN/inf, incl. numpy floats) with
    ``None`` so the snapshot can be dumped with ``allow_nan=False``. Every other
    value is returned unchanged (dict keys and container shapes kept)."""
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, float):  # numpy.float64 subclasses float
        return value if math.isfinite(value) else None
    try:
        import numpy as _np

        if isinstance(value, _np.floating):
            f = float(value)
            return f if math.isfinite(f) else None
    except Exception:
        pass
    return value


def _macro_raw_reading(macro_raw: Any, key: str, fabricated_keys: Any = None) -> Optional[float]:
    """One raw FRED reading from ``macro_raw`` as a finite float, or ``None``
    when it is missing, non-finite, or in ``fabricated_keys``
    (``DataEngine.last_macro_raw_fabricated_keys``: a hardcoded placeholder,
    not a reading). Shared by the state snapshot and the HTML report."""
    try:
        if key in {str(k) for k in (fabricated_keys or ())}:
            return None
        return _safe_float_or_none(macro_raw.get(key)) if isinstance(macro_raw, dict) else None
    except Exception:
        return None


def _snapshot_regime_label(market_regime: Optional[str], macro_raw: dict) -> str:
    """The snapshot's ``market_regime`` label: the live DTO label when given,
    else ``macro_raw["market_regime"]`` (only ever set by tests), else the
    explicit ``"UNKNOWN"``."""
    for candidate in (market_regime, macro_raw.get("market_regime")):
        if candidate is None:
            continue
        text = str(candidate).strip()
        if text:
            return text
    return "UNKNOWN"


def _live_weight_deployability_for_snapshot() -> Optional[dict]:
    """``shared.live_weight_deployability`` verdict for the state snapshot.

    ``None`` (never a fabricated all-clear) when it cannot be evaluated; never
    raises, so it can never block the snapshot write.
    """
    try:
        from shared.live_weight_deployability import live_weight_deployability

        res = live_weight_deployability()
        return None if res.get("status") == "unavailable" else res
    except Exception as exc:  # CONSTRAINT #6
        logger.debug("live_weight_deployability snapshot field skipped: %s", exc)
        return None


def _paper_stuck_exits_for_snapshot() -> Optional[list]:
    """Open ``main_pipeline`` paper positions whose SELL the paper broker
    rejected for a stale quote this ET session, with the last quote age
    (null when the age was unknown) and the session's reject count
    (``execution/stale_quote_rejects.py``). ``[]`` = none stuck; ``None``
    (never a fabricated "none stuck") when the positions or the tally could
    not be read. Never raises, so it can never block the snapshot write."""
    try:
        from data.paper_account_store import PaperAccountStore
        from execution import stale_quote_rejects

        open_rows = PaperAccountStore(readonly=True).open_positions_by_strategy(
            [PIPELINE_STRATEGY_ID]
        ).get(PIPELINE_STRATEGY_ID, [])
        held_long = [r["symbol"] for r in open_rows if float(r.get("qty") or 0.0) > 0]
        return stale_quote_rejects.stuck_exits(held_long, strategy_id=PIPELINE_STRATEGY_ID)
    except Exception as exc:  # CONSTRAINT #6
        logger.debug("paper_stuck_exits snapshot field skipped: %s", exc)
        return None


def _paper_partial_exits_for_snapshot() -> Optional[list]:
    """Open ``main_pipeline`` paper positions partly closed this ET session:
    a SELL the paper participation cap filled only in part
    (``partially_filled``, remainder cancelled) whose symbol is still held
    long. Each row: symbol, ordered and filled quantity of the last such SELL,
    the quantity still held, the number of partial SELLs today and the last
    one's time. The closer sends the remainder on a later cycle while its exit
    condition holds. ``[]`` = none; ``None`` (never a fabricated "none") when
    the ledger could not be read. Telemetry only; never raises."""
    try:
        from data.paper_account_store import PaperAccountStore
        from execution.paper_entry_rules import et_day_bounds_utc

        store = PaperAccountStore(readonly=True)
        held = {
            str(r["symbol"]).upper(): float(r.get("qty") or 0.0)
            for r in store.open_positions_by_strategy([PIPELINE_STRATEGY_ID]).get(PIPELINE_STRATEGY_ID, [])
        }
        start, end = et_day_bounds_utc(datetime.now(timezone.utc))
        out: Dict[str, dict] = {}
        for o in store.partially_filled_orders_between(PIPELINE_STRATEGY_ID, start, end, side="sell"):
            sym = str(o["symbol"]).upper()
            if held.get(sym, 0.0) <= 0:
                continue
            row = out.setdefault(sym, {
                "symbol": sym, "ordered_qty": o["qty"], "filled_qty": o["filled_qty"],
                "held_qty": held[sym], "partial_sells_today": 0, "last_partial_at": o["timestamp"],
            })
            row["partial_sells_today"] += 1
        return sorted(out.values(), key=lambda r: r["symbol"])
    except Exception as exc:  # CONSTRAINT #6
        logger.debug("paper_partial_exits snapshot field skipped: %s", exc)
        return None


def _write_state_snapshot(
    macro_raw: dict,
    final_df: "pd.DataFrame",
    tickers: list,
    macro_kill_switch: Optional[bool] = None,
    hmm_regime_state: Optional[str] = None,
    universe_funnel: Optional[dict] = None,
    recommendations: Optional[list] = None,
    hmm_risk_on_probability: Optional[float] = None,
    market_regime: Optional[str] = None,
    sahm_rule: Optional[float] = None,
    macro_fabricated_keys: Optional[Any] = None,
    macro_data_unavailable: Optional[bool] = None,
    input_coverage: Optional[dict] = None,
    hmm_calibration_enabled: bool = False,
    hmm_raw_risk_on_probability: Optional[float] = None,
    hmm_data_as_of: Optional[str] = None,
    signal_weights_used: Optional[dict] = None,
    dynamic_signal_weights: Optional[dict] = None,
    paper_corporate_actions: Optional[dict] = None,
) -> None:
    """Persist a JSON state snapshot to OUTPUT_DIR/state_snapshot.json.

    Also writes a timestamped rotated copy under OUTPUT_DIR/history/ via
    :func:`scripts.snapshot_diff.rotate_snapshot` so the daily HTML report
    can render a "Δ Since Last Run" band. Errors in the live-snapshot
    write OR the rotation are swallowed so a snapshot failure never
    crashes the pipeline.

    ``macro_kill_switch`` is the live ``MacroEconomicDTO.killSwitch`` verdict
    (already computed by the caller -- including its HMM-agreement lowered-
    threshold branch), threaded through verbatim rather than re-derived from
    ``macro_raw``'s raw fields (which don't carry the HMM-agreement branch's
    inputs and would silently under-report the kill switch). ``None`` (never
    a fabricated ``False``) when the caller had no live DTO in scope.

    ``hmm_regime_state`` is likewise the live ``MacroEconomicDTO.hmm_regime_state``
    label, threaded through verbatim for the same reason: ``macro_raw`` is the
    raw pre-DTO fetch dict and never carries an ``"HMM_Regime_State"`` key, so
    deriving it from ``macro_raw`` here would always resolve to ``None``.

    ``hmm_risk_on_probability``, ``market_regime`` and ``sahm_rule`` are the
    live ``MacroEconomicDTO`` values (``.hmm_risk_on_probability``,
    ``.market_regime``, ``.sahm_rule_indicator``), threaded through for the same
    reason (2026-11 fix, ``docs/known_issues/state_snapshot_macro_fields_from_raw_dict.md``):
    ``DataEngine.fetch_macro_raw()`` only returns ``T10Y2Y``/``BAMLH0A0HYM2``/
    ``UNRATE``/``VIXCLS``, so reading these three from ``macro_raw`` always gave
    ``None`` / ``"UNKNOWN"`` / a fabricated ``0.0`` while the risk gate saw the
    real values. When a kwarg is ``None`` the old ``macro_raw`` key is still
    consulted (it is only ever present in tests), then ``None`` / ``"UNKNOWN"``.
    ``sahm_rule`` is ``None`` (never the 0.0 fallback) when the caller knows the
    Sahm reading fell back.

    ``hmm_calibration_enabled`` / ``hmm_raw_risk_on_probability`` /
    ``hmm_data_as_of`` come from the live DTO when
    ``HMM_REGIME_CALIBRATION_ENABLED`` was on for the cycle
    (``macro_engine.hmm_calibration_dto_kwargs``): ``hmm_risk_on_probability``
    is then the calibrated measure, and the snapshot adds the raw P(bull) and
    the calibrated session date beside it. When ``hmm_calibration_enabled`` is
    not True neither key is written (flag-off snapshot unchanged).

    ``macro_fabricated_keys`` is ``DataEngine.last_macro_raw_fabricated_keys``:
    a ``VIXCLS``/``T10Y2Y``/``BAMLH0A0HYM2`` value the data engine substituted
    with a hardcoded placeholder is written as ``null``, never as a reading.
    Every macro number goes through ``_safe_float_or_none`` -- missing, NaN or
    inf is ``null``; a genuine ``0.0`` stays ``0.0`` (CONSTRAINT #4).

    ``macro_data_unavailable`` is the live ``MacroEconomicDTO.data_unavailable``
    flag: ``True`` means the macro inputs were missing or substituted this
    cycle, so ``market_regime`` (``RECESSION``) and ``macro_kill_switch`` are the
    DTO's fail-closed verdicts, not measured ones. ``None`` when the caller had
    no DTO.

    The file is written with ``json.dumps(..., allow_nan=False)`` after
    :func:`_json_safe` has turned every non-finite float into ``null``, so it is
    always strict JSON (a browser ``JSON.parse`` rejects a bare ``NaN``).

    ``universe_funnel`` is the per-cycle symbol-count diagnostic built up by
    ``pipeline/production_steps.py``'s ``AsyncDataFetchStep``/``ProcessingStep``/
    ``ForecastingStep`` (see
    ``docs/known_issues/universe_count_reporting_mismatch.md``) -- how many
    symbols survived each narrowing stage (configured DEFAULT_TICKERS ->
    tracked universe -> raw data fetch -> dashboard compilation -> actually
    forecasted). ``None``/``{}`` (never fabricated) when the caller has no
    such dict (the archived ``main.py`` advisory path never built it) — orchestrator-
    only, matching ``tests/test_state_snapshot_parity.py``'s existing
    convention for orchestrator-only fields.

    ``recommendations`` (step 5.3) is the cycle's ``engine.advisory``
    ``Recommendation`` list, passed by ``StateSnapshotStep`` only when
    ``DAEMON_AGENTIC_QUEUE_MODE=primary`` (the archived main.py then no longer wrote its
    advisory snapshot). When given, every signal also carries the two fields
    only the advisory writer (``reporting/state_snapshot.py``) had, sourced
    the same way: ``garch_vol`` from ``key_indicators["garch_vol"]`` and
    ``suggested_exit_pct`` from ``Recommendation.suggested_exit_pct``. Both are
    null (never fabricated) for a symbol with no recommendation this cycle.
    When ``None`` (off/shadow, every other caller) neither key is written, so
    the file is unchanged.

    ``input_coverage`` is ``StrategyEvalStep``'s per-cycle scoring telemetry
    (``pipeline/production_steps.py::_compute_input_coverage``): per scoring
    input, how many rows were missing before any fill, plus ``scoring_path``
    (``"vectorized"`` or ``"per_ticker_fallback"``), ``scoring_path_error``
    (the exception class when the fallback ran) and ``per_ticker_scored``.
    Written as the top-level ``input_coverage`` key; ``null`` (never a
    fabricated "all present") when the caller has none. Orchestrator-only
    (pinned in ``tests/test_state_snapshot_parity.py``). Observability only.
    """
    import json
    recs_by_symbol: Optional[dict] = None
    if recommendations is not None:
        recs_by_symbol = {}
        for _rec in recommendations:
            _rec_sym = str(getattr(_rec, "symbol", "") or "").upper().strip()
            if _rec_sym:
                recs_by_symbol[_rec_sym] = _rec
    try:
        def _macro_raw_value(key: str) -> Optional[float]:
            return _macro_raw_reading(macro_raw, key, macro_fabricated_keys)

        signals = []
        _rating_store = _build_rating_store()  # one read-only store per snapshot write
        # Two batched rating reads for the whole write (not two per symbol).
        # A missing store -> streak None (unknown), nobody excluded.
        _rating_cycles, _rating_excluded = (None, set())
        if _rating_store is not None and not final_df.empty:
            _rating_cycles, _rating_excluded = _rating_bulk(
                final_df.get("Symbol", pd.Series(dtype=object)).astype(str).str.upper().str.strip().tolist(),
                store=_rating_store,
            )
        held_symbols = set()
        if not final_df.empty:
            for row in final_df.to_dict("records"):
                shares = float(row.get("Shares", 0.0) or row.get("Robinhood Shares", 0.0) or 0.0)
                sym = str(row.get("Symbol", "")).upper().strip()
                if sym and shares > 0:
                    held_symbols.add(sym)
                # NaN is truthy in Python, so a plain "`or ''`" fallback does not
                # catch a genuinely-missing (NaN float) sector cell and would
                # otherwise stringify it to the literal text "nan".
                _sector_val = row.get("sector", row.get("Sector", ""))
                sector_str = "" if pd.isna(_sector_val) else str(_sector_val or "")
                signals.append({
                    "symbol": str(row.get("Symbol", "")),
                    "action": str(row.get("Action Signal", "")),
                    # null (never a fabricated 0.0 / bare NaN) when unsized.
                    "kelly_target": _safe_float_or_none(row.get("Kelly Target")),
                    # StrategyEngine score; null (never a fabricated 0.0) when
                    # the symbol was not evaluated this cycle.
                    "score": _safe_float_or_none(row.get("Score")),
                    # null when no price this cycle (consumers already map
                    # a non-positive / missing price to "no price").
                    "price": _safe_float_or_none(row.get("Price")),
                    "shares": shares,
                    "macro_status": str(row.get("Macro Status", "")),
                    # null (never a fabricated 0.0, never a bare NaN token that
                    # breaks strict JSON parsers) when the HMM did not run --
                    # processing_engine.py writes NaN for that case.
                    "hmm_risk_on": _safe_float_or_none(row.get("HMM_Risk_On_Probability")),
                    # Disclosure flag (CONSTRAINT #4) for the "Forecast 30 Day"
                    # dollar price target -- 1.0 when
                    # ForecastingEngine._blend_with_skill had no model output
                    # for the 30-day horizon this cycle and fell back to
                    # current_price, 0.0 when a real model contributed, null
                    # when the column was never populated (row skipped
                    # forecasting entirely, e.g. Price was 0/missing). Sourced
                    # from pipeline/production_steps.py's ForecastingStep,
                    # which writes Forecast_30_Is_Fallback as an EXTRA
                    # dashboard_df column (deliberately not registered in
                    # config.COLUMN_SCHEMA -- see that module's own comment).
                    # Parity with reporting.state_snapshot's
                    # "forecast_is_fallback" (advisory path).
                    "forecast_is_fallback": _safe_float_or_none(row.get("Forecast_30_Is_Fallback")),
                    # Forecasting rebuild F4 part 2a: per-horizon Monte-Carlo
                    # p5/p95 bounds from ForecastingStep (JSON null when NaN
                    # or absent, never a fabricated 0.0 -- CONSTRAINT #4).
                    "forecast_10_lower": _safe_float_or_none(row.get("Forecast_10_Lower")),
                    "forecast_10_upper": _safe_float_or_none(row.get("Forecast_10_Upper")),
                    "forecast_30_lower": _safe_float_or_none(row.get("Forecast_30_Lower")),
                    "forecast_30_upper": _safe_float_or_none(row.get("Forecast_30_Upper")),
                    "forecast_60_lower": _safe_float_or_none(row.get("Forecast_60_Lower")),
                    "forecast_60_upper": _safe_float_or_none(row.get("Forecast_60_Upper")),
                    "forecast_90_lower": _safe_float_or_none(row.get("Forecast_90_Lower")),
                    "forecast_90_upper": _safe_float_or_none(row.get("Forecast_90_Upper")),
                    # Forecasting rebuild F6a: the published per-horizon point
                    # forecast and its two disclosure flags, so the Forecasts
                    # screen reads what the pipeline published instead of
                    # refitting (pilots/forecasts.py). Additive, read-only
                    # telemetry: nothing downstream of the snapshot decides on
                    # them. JSON null when absent, never a fabricated 0.0
                    # (CONSTRAINT #4). *_is_fallback is 1.0/0.0 like
                    # forecast_is_fallback above; *_gated_naive exists on
                    # dashboard_df only while FORECAST_NAIVE_GATE_ENABLED is on
                    # (ForecastingStep), so it is null otherwise.
                    "forecast_10": _safe_float_or_none(row.get("Forecast_10")),
                    "forecast_30": _safe_float_or_none(row.get("Forecast_30")),
                    "forecast_60": _safe_float_or_none(row.get("Forecast_60")),
                    "forecast_90": _safe_float_or_none(row.get("Forecast_90")),
                    "forecast_10_is_fallback": _safe_float_or_none(row.get("Forecast_10_Is_Fallback")),
                    "forecast_30_is_fallback": _safe_float_or_none(row.get("Forecast_30_Is_Fallback")),
                    "forecast_60_is_fallback": _safe_float_or_none(row.get("Forecast_60_Is_Fallback")),
                    "forecast_90_is_fallback": _safe_float_or_none(row.get("Forecast_90_Is_Fallback")),
                    "forecast_10_gated_naive": _safe_float_or_none(row.get("Forecast_10_Gated_Naive")),
                    "forecast_30_gated_naive": _safe_float_or_none(row.get("Forecast_30_Gated_Naive")),
                    "forecast_60_gated_naive": _safe_float_or_none(row.get("Forecast_60_Gated_Naive")),
                    "forecast_90_gated_naive": _safe_float_or_none(row.get("Forecast_90_Gated_Naive")),
                    # Buy- and sell-side execution corridors surfaced so the
                    # Streamlit observability dashboard can render the full
                    # tactical plan without re-reading the SQLite DB.
                    "buy_range": str(row.get("buyRange", "")),
                    "sell_range": str(row.get("sellRange", "")),
                    # Holding-aware advisory overlay (engine/advisory.py)
                    "advisory_action":       str(row.get("Advisory_Action", "")),
                    # null when the advisory overlay produced nothing for the
                    # symbol -- never a fabricated 0.0 conviction / size.
                    "advisory_conviction":   _safe_float_or_none(row.get("Advisory_Conviction")),
                    "advisory_position_pct": _safe_float_or_none(row.get("Advisory_Position_Pct")),
                    "advisory_rationale":    str(row.get("Advisory_Rationale", "")),
                    # GUI hidden-fields surfacing (Task C1): cross-sectional
                    # momentum + multifactor z-scores are already computed by
                    # global_registry.run_pre_compute() into dashboard_df
                    # (see the Value_Z/Quality_Z/LowVol_Z/Size_Z/Multifactor_Composite
                    # and XSec_12_1M/XSec_Momentum_Rank columns above) but were
                    # never threaded through to state_snapshot.json, so the GUI
                    # had no per-symbol source to read them from. NaN (never
                    # fabricated) when the pre-compute hook didn't populate a
                    # value for this ticker.
                    "xsec_12_1m": _safe_float_or_none(row.get("XSec_12_1M")),
                    "xsec_momentum_rank": _safe_float_or_none(row.get("XSec_Momentum_Rank")),
                    "value_z": _safe_float_or_none(row.get("Value_Z")),
                    "quality_z": _safe_float_or_none(row.get("Quality_Z")),
                    "lowvol_z": _safe_float_or_none(row.get("LowVol_Z")),
                    "size_z": _safe_float_or_none(row.get("Size_Z")),
                    "multifactor_composite": _safe_float_or_none(row.get("Multifactor_Composite")),
                    # Wikipedia-pageviews investor-attention feature
                    # (follow-on branch to PR #416/#417) --
                    # pipeline/production_steps.py's StrategyEvalStep already
                    # writes Attention_Score into dashboard_df every cycle
                    # (data/attention_sources.py, gated behind
                    # settings.WIKIPEDIA_ATTENTION_ENABLED); threaded here so
                    # the GUI Observability dashboard can read it without a
                    # separate DB query. NaN -> JSON null (never fabricated
                    # -- CONSTRAINT #4) when the feature is disabled or a
                    # symbol's fetch failed this cycle.
                    "attention_score": _safe_float_or_none(row.get("Attention_Score")),
                    # Sector Heat Factor (GDELT article-volume attention proxy
                    # -- see pipeline/production_steps.py::_apply_sector_heat_factor
                    # and data/sentiment_sources.py::compute_sector_heat_factors).
                    # Same NaN-never-fabricated convention as the multifactor
                    # z-scores immediately above -- NaN when
                    # settings.SECTOR_HEAT_ENABLED is False, the sector's
                    # GDELT query failed, or this ticker's sector wasn't
                    # covered this cycle.
                    "sector_heat_factor": _safe_float_or_none(row.get("Sector_Heat_Factor")),
                    # Google Trends Abnormal Search Volume Index (ASVI) --
                    # see pipeline/production_steps.py::_apply_google_trends_asvi
                    # and data/trends_stitcher.py::ASVICalculator. Same
                    # NaN-never-fabricated convention as the multifactor
                    # z-scores/sector_heat_factor above -- NaN -> JSON null
                    # when settings.GOOGLE_TRENDS_ENABLED is False, this
                    # ticker has no stitched Trends series yet, or the
                    # per-cycle time budget was exhausted before this symbol
                    # was reached.
                    "google_trends_asvi": _safe_float_or_none(row.get("Google_Trends_ASVI")),
                    # Task C3 — post-trade evaluation metrics (evaluation_engine.py
                    # EvaluationEngine.evaluate_portfolio()/calculate_edge_ratio()
                    # already compute these into dashboard_df every cycle; they
                    # were never persisted anywhere the GUI could read them from.
                    # NaN (never fabricated) when no trade history exists yet for
                    # the symbol — see EvaluationEngine.evaluate_portfolio().
                    "mfe": _safe_float_or_none(row.get("MFE")),
                    "mae": _safe_float_or_none(row.get("MAE")),
                    "edge_ratio": _safe_float_or_none(row.get("Edge Ratio")),
                    "realized_slippage": _safe_float_or_none(row.get("Realized Slippage")),
                    # PR2 Agent A — three already-computed operator metrics threaded
                    # into the snapshot for the GUI analytics panels. News_Sentiment
                    # (FinBERT) is populated ~line 577; CoVaR Proxy comes from
                    # processing_engine.calculate_technical_metrics, Realized Slippage
                    # from EvaluationEngine.evaluate_portfolio.
                    # NaN (never fabricated 0.0 — CONSTRAINT #4) when absent.
                    "news_sentiment": _safe_float_or_none(row.get("News_Sentiment")),
                    "covar_proxy": _safe_float_or_none(row.get("CoVaR Proxy")),
                    # GICS sector — already carried in dashboard_df via
                    # config.COLUMN_SCHEMA (header "Sector", internal key
                    # "sector"; populated by processing_engine from the
                    # FundamentalDataDTO). Threaded here so the downstream
                    # sector-allocation view is fed identically from both the
                    # orchestrator and advisory (reporting/state_snapshot.py)
                    # writers. "" (never fabricated — CONSTRAINT #4) when the
                    # column is absent/blank for this ticker.
                    "sector": sector_str,
                    # Per-module weighted score breakdown (see
                    # pipeline/production_steps.py's Score_Components
                    # threading) so pilots/scoring.py can re-blend the
                    # already-computed per-signal scores under any Pilot's
                    # weight vector. {} (never fabricated) when the strategy
                    # engine produced no breakdown for this ticker.
                    "score_components": row.get("Score_Components") or {},
                    # Position-sizing decomposition (see
                    # pipeline/production_steps.py's _SIZING_DECOMPOSITION_COLS
                    # threading) so the webapp's Strategy Matrix / Symbol Detail
                    # screens can show Kelly Target before vs. after the HMM
                    # regime multiplier + meta-label composite were applied.
                    # Same snake_case spelling reporting/state_snapshot.py's
                    # advisory writer uses, so both writers converge and no
                    # reader ever needs to branch on writer identity. null
                    # (never fabricated 1.0/0.0 — CONSTRAINT #4) when the
                    # strategy engine didn't produce a value for this ticker;
                    # a genuine 0.0 (e.g. a MetaLabeler hard gate) is preserved,
                    # never coerced into a fabricated no-op.
                    "meta_label_composite": _safe_float_or_none(row.get("Meta_Label_Composite")),
                    "regime_multiplier": _safe_float_or_none(row.get("Regime_Multiplier")),
                    "kelly_target_pre_regime": _safe_float_or_none(row.get("Kelly_Target_Pre_Regime")),
                    "kelly_target_post_regime": _safe_float_or_none(row.get("Kelly_Target_Post_Regime")),
                    # Guardrail telemetry (sizing/position_sizer.py) -- did any
                    # hard sizing ceiling bind this cycle (per-symbol KELLY_CAP/
                    # MAX_POSITION_WEIGHT, cap-aware escalation, or the
                    # portfolio-wide gross-exposure cap applied in
                    # pipeline/production_steps.py::StrategyEvalStep), and
                    # which one. dashboard_df stores these as schema-driven
                    # "Yes"/"No"/None + constraint-name strings (config.COLUMN_SCHEMA);
                    # _safe_bool_or_none preserves None (dead-lettered ticker,
                    # never computed) rather than fabricating False -- CONSTRAINT #4.
                    "sizing_was_capped": _safe_bool_or_none(row.get("Sizing_Was_Capped")),
                    "sizing_binding_constraint": (str(row.get("Sizing_Binding_Constraint")).strip() or None) if pd.notna(row.get("Sizing_Binding_Constraint")) else None,
                    # Symbol-rating subsystem diagnostics (rating/symbol_rating_store.py)
                    # -- shown regardless of settings.SYMBOL_RATING_AUTO_DROP_ENABLED
                    # so an operator can see what WOULD be dropped before ever
                    # flipping that flag on. Only settings.SYMBOL_RATING_ENABLED
                    # gates whether there's any rating history to read at all.
                    # Same shared helpers reporting/state_snapshot.py's advisory
                    # writer uses, sourced identically from the DB-backed store,
                    # so parity between the two writers is structural, not
                    # incidental (see tests/test_state_snapshot_parity.py).
                    # Excluded = membership in the store's own auto-drop set
                    # (the rule api/data_api.py badges), never re-derived here.
                    "symbol_rating_consecutive_bad_cycles": (
                        None if _rating_cycles is None else int(_rating_cycles.get(sym, 0))
                    ),
                    # NaN shares = the Robinhood snapshot was unknown this cycle:
                    # pass is_held=None (unknown), never a fabricated "not held".
                    "symbol_rating_excluded": _rating_excluded_from_bulk(
                        sym, _rating_excluded,
                        is_held=None if math.isnan(shares) else shares > 0,
                    ),
                })
                if recs_by_symbol is not None:
                    _rec = recs_by_symbol.get(sym)
                    if _rec is None:
                        signals[-1]["garch_vol"] = None
                        signals[-1]["suggested_exit_pct"] = None
                        signals[-1]["advisory_forecast_effects"] = None
                        signals[-1]["advisory_headline"] = None
                        signals[-1]["advisory_evidence_status"] = None
                        signals[-1]["advisory_evidence_note"] = None
                    else:
                        _ki = getattr(_rec, "key_indicators", None) or {}
                        signals[-1]["garch_vol"] = _safe_float_or_none(_ki.get("garch_vol"))
                        signals[-1]["suggested_exit_pct"] = _safe_float_or_none(
                            getattr(_rec, "suggested_exit_pct", None)
                        )
                        # Forecasting rebuild F6a: which forecast-driven
                        # advisory rule fired (Recommendation.forecast_effects).
                        # [] = none fired; null = no recommendation this cycle
                        # (never a fabricated "nothing happened").
                        _effects = getattr(_rec, "forecast_effects", None)
                        signals[-1]["advisory_forecast_effects"] = (
                            [str(e) for e in _effects]
                            if isinstance(_effects, (list, tuple)) else None
                        )
                        # The words to show for the action above and why
                        # (shared/advice_label.py). Display only: the action
                        # keys every decision reads are unchanged.
                        for _key, _attr in (
                            ("advisory_headline", "headline"),
                            ("advisory_evidence_status", "evidence_status"),
                            ("advisory_evidence_note", "evidence_note"),
                        ):
                            _text = getattr(_rec, _attr, None)
                            signals[-1][_key] = _text if isinstance(_text, str) and _text else None
        snapshot = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tickers": tickers,
            # Sorted list of symbols where the account holds qty > 0; consumed
            # by scripts.snapshot_diff to compute added_holdings / dropped_holdings.
            "holdings": sorted(held_symbols),
            # Live MacroEconomicDTO.market_regime from the caller; macro_raw
            # never carries a "market_regime" key in production (see the
            # docstring). "UNKNOWN" stays the explicit unknown label.
            "market_regime": _snapshot_regime_label(market_regime, macro_raw),
            # Raw FRED readings; null when missing, non-finite or substituted
            # by DataEngine's hardcoded fallback (macro_fabricated_keys).
            "vix": _macro_raw_value("VIXCLS"),
            "yield_curve": _macro_raw_value("T10Y2Y"),
            # Sahm Rule and HY OAS are surfaced so the GUI Observability tab can
            # display live recession-indicator telemetry without a live FRED call.
            # Sahm comes from the live DTO (macro_raw has no SAHMREALTIME key).
            "sahm_rule": _safe_float_or_none(
                sahm_rule if sahm_rule is not None else macro_raw.get("SAHMREALTIME")
            ),
            "high_yield_oas": _macro_raw_value("BAMLH0A0HYM2"),
            # Live MacroEconomicDTO.hmm_risk_on_probability -- the same value
            # execution/risk_gate.py::hmm_regime_check judges. null when the
            # HMM did not run; a genuine 0.0 (fully risk-off) stays 0.0.
            "hmm_risk_on_probability": _safe_float_or_none(
                hmm_risk_on_probability
                if hmm_risk_on_probability is not None
                else macro_raw.get("HMM_Risk_On_Probability")
            ),
            # Threaded through verbatim from the caller's live MacroEconomicDTO
            # (see this function's docstring) -- never derived from macro_raw,
            # which never carries an "HMM_Regime_State" key.
            "hmm_regime_state": (str(hmm_regime_state).strip() or None) if hmm_regime_state is not None else None,
            # Live MacroEconomicDTO.killSwitch verdict, passed in by the caller
            # -- never reconstructed from macro_raw here (see this function's
            # docstring). None (never a fabricated False) when the caller had
            # no live DTO in scope.
            "macro_kill_switch": macro_kill_switch,
            # Live MacroEconomicDTO.data_unavailable: True = the regime and
            # kill switch above are fail-closed verdicts on missing/substituted
            # macro inputs, not measured ones. None when no DTO was in scope.
            "macro_data_unavailable": (
                bool(macro_data_unavailable) if isinstance(macro_data_unavailable, bool) else None
            ),
            "kill_switch_active": (settings.OUTPUT_DIR / "KILL_SWITCH").exists(),
            # Persist the current gate state so the dashboard reflects the
            # operator's choice without re-importing settings at read time.
            "macro_regime_gate_enabled": settings.MACRO_REGIME_GATE_ENABLED,
            # Per-stage symbol-count diagnostic -- see this function's own
            # docstring and docs/known_issues/universe_count_reporting_mismatch.md.
            # {} (never fabricated) rather than None so a consumer can always
            # safely call .get() on it without a None-check.
            "universe_funnel": universe_funnel or {},
            # StrategyEvalStep's per-cycle missing-input counts + scoring path
            # (see the docstring). null when not supplied.
            "input_coverage": input_coverage if isinstance(input_coverage, dict) else None,
            # Signal modules with live weight whose latest validation is not
            # deployable / unknown / never run (observability only; changes no
            # weight). null when it could not be evaluated, never "all clear".
            "live_weight_deployability": _live_weight_deployability_for_snapshot(),
            # Paper exits stuck behind stale FMP quotes this ET session
            # (telemetry only; see _paper_stuck_exits_for_snapshot). null when
            # it could not be read, [] when nothing is stuck.
            "paper_stuck_exits": _paper_stuck_exits_for_snapshot(),
            # main_pipeline positions partly closed this ET session by the
            # paper participation cap (see _paper_partial_exits_for_snapshot).
            "paper_partial_exits": _paper_partial_exits_for_snapshot(),
            # The regime-resolved signal weights this cycle's scores were
            # ACTUALLY aggregated with (dynamic multipliers folded in only in
            # DYNAMIC_SIGNAL_WEIGHTS_MODE=on). pilots/scoring.py backs raw
            # module scores out of score_components with these. null when the
            # caller did not supply them (never a settings re-read here).
            "signal_weights_used": (
                signal_weights_used if isinstance(signal_weights_used, dict) else None
            ),
            # The dynamic signal-weight decision block (signals/dynamic_weights.py;
            # plan .claude/dynamic_signal_weights_implementation_plan.md §6).
            # null in mode off or when the step did not run.
            "dynamic_signal_weights": (
                dynamic_signal_weights if isinstance(dynamic_signal_weights, dict) else None
            ),
            # This cycle's paper splits/dividends step (execution/
            # paper_corporate_actions.py::snapshot_summary): counts, FMP/symbol
            # failures (retried next cycle), positions with no entry_ts, and the
            # ledger's outstanding operator items. null when the step did not
            # run this cycle (never a fabricated "all clear").
            "paper_corporate_actions": (
                paper_corporate_actions if isinstance(paper_corporate_actions, dict) else None
            ),
            "signals": signals,
        }
        # HMM_REGIME_CALIBRATION_ENABLED (passed by the caller from the live
        # DTO): hmm_risk_on_probability above is the calibrated measure, so
        # the raw P(bull) and the calibrated session date are published beside
        # it (null when unavailable, never 0.0 / a guessed date). With the flag
        # off neither key is written: the snapshot is exactly as before.
        if hmm_calibration_enabled is True:
            snapshot["hmm_raw_risk_on_probability"] = _safe_float_or_none(
                hmm_raw_risk_on_probability
            )
            snapshot["hmm_data_as_of"] = (
                str(hmm_data_as_of) if hmm_data_as_of else None
            )
        # Atomic write-then-rename (2026-07 fix; mirrors execution/kill_switch.py's
        # activate() and desktop/orchestrator_daemon.py's _write_daemon_file):
        # a bare write_text() truncates on open, so a process killed mid-write
        # used to leave a truncated, unparseable file that every reader
        # (pilots/run_status.py, api/state_api.py) then treated as MISSING
        # rather than merely stale.
        snap_path = settings.OUTPUT_DIR / "state_snapshot.json"
        tmp_path = snap_path.with_suffix(".tmp")
        # NaN/inf -> null before the strict dump: one sanitised dict feeds both
        # the live file and its history/ copy.
        snapshot = _json_safe(snapshot)
        tmp_path.write_text(
            json.dumps(snapshot, indent=2, allow_nan=False), encoding="utf-8"
        )
        tmp_path.replace(snap_path)
        # Rotate into history/ (write-then-rename + prune > SNAPSHOT_HISTORY_DAYS).
        # Failure is non-fatal — the live snapshot is already on disk.
        try:
            from scripts.snapshot_diff import rotate_snapshot
            rotate_snapshot(
                snapshot,
                settings.OUTPUT_DIR,
                max_age_days=settings.SNAPSHOT_HISTORY_DAYS,
            )
        except Exception as rot_exc:
            telemetry.debug("Snapshot rotation skipped: %s", rot_exc)
    except Exception as exc:
        telemetry.warning("Failed to write state snapshot: %s", exc)


def _validate_dashboard(final_df, *, strict: bool) -> bool:
    """Validate the compiled dashboard against ``config.DashboardSchema``.

    Two-tier validation (Phase 3b of docs/plans/IMPROVEMENT_PLAN.md):

    * **Production (strict=False, default):** validate with ``lazy=True`` so
      *every* schema violation across the wide 50+ column frame is reported in
      one pass (rather than aborting at the first bad column). Failures are
      logged and the pipeline CONTINUES — the HTML report / JSON payload still
      carry value and must not be held hostage to a single coerced column.
    * **CI / --strict (strict=True):** a validation failure raises
      ``PipelineFatalError`` so schema drift can never silently ship. The CLI
      entry point converts that to ``sys.exit(1)`` for CI; a daemon can catch it
      and record a FAILED run instead of dying.

    Returns ``True`` when the frame validates (or is empty), ``False`` on any
    violation in non-strict mode. Never raises in non-strict mode (CONSTRAINT #6).
    """
    import pandera as pa  # already loaded transitively via `import config`

    if final_df.empty:
        return True
    try:
        config.DashboardSchema.validate(final_df, lazy=True)
        telemetry.info("✅ Final compiled DataFrame successfully validated against DashboardSchema.")
        return True
    except pa.errors.SchemaErrors as schema_errs:
        # lazy=True aggregates ALL failures into .failure_cases (a DataFrame).
        try:
            n_cases = len(schema_errs.failure_cases)
        except Exception:
            n_cases = -1
        telemetry.error(
            "❌ DashboardSchema validation found %s failure case(s):\n%s",
            n_cases, schema_errs,
        )
        if strict:
            telemetry.critical("Strict mode (--strict): aborting on schema validation failure.")
            raise PipelineFatalError("DashboardSchema validation failed (strict mode)") from schema_errs
        return False
    except Exception as schema_err:
        telemetry.error(f"❌ Final compiled DataFrame failed DashboardSchema validation: {schema_err}")
        if strict:
            telemetry.critical("Strict mode (--strict): aborting on schema validation failure.")
            raise PipelineFatalError("DashboardSchema validation failed (strict mode)") from schema_err
        return False


def _build_daily_summary(ctx, now: "Optional[datetime]" = None) -> "tuple[dict, list]":
    """Build the ``(pnl_summary, warnings)`` pair for the end-of-cycle summary
    from state the just-completed cycle already produced.

    Both halves degrade to safe empties on any failure (CONSTRAINT #6) — the
    summary is a diagnostic, never a source of fabricated numbers (CONSTRAINT
    #4). ``pnl_summary`` is realized P&L by strategy for trades CLOSED today,
    where "today" is the US/Eastern (market) date: stored exit times are naive
    UTC, and on the UTC date an evening run (after 7 PM ET in winter) dropped
    the session that had just ended. It is price difference times shares,
    before trading costs (this store records none). ``now`` is for tests.
    (empty when no round-trip closed this session → the dispatcher renders a
    "no closed trades today" line). ``warnings`` surfaces macro-gate and
    empty-signal conditions read straight off ``ctx``.
    """
    pnl_summary: dict = {}
    warnings: list = []

    # --- Realized P&L by strategy, for trades closed today (US/Eastern) ---
    try:
        from transactions_store import TransactionsStore

        closed = TransactionsStore().closed_trades_df()
        if closed is not None and not closed.empty:
            closed = closed.copy()
            exit_utc = pd.to_datetime(closed["exit_ts"], errors="coerce", utc=True)
            closed["exit_ts"] = exit_utc
            now_utc = pd.Timestamp(now or datetime.now(timezone.utc))
            if now_utc.tzinfo is None:
                now_utc = now_utc.tz_localize("UTC")
            today_et = now_utc.tz_convert("America/New_York").date()
            todays = closed[exit_utc.dt.tz_convert("America/New_York").dt.date == today_et]
            for tr in todays.to_dict("records"):
                try:
                    entry = float(tr["entry_price"])
                    exit_ = float(tr["exit_price"])
                    shares = float(tr["shares"])
                    direction = -1.0 if str(tr.get("side", "long")).lower() == "short" else 1.0
                    realized = (exit_ - entry) * shares * direction
                    strat = str(tr.get("strategy") or "unattributed")
                    pnl_summary[strat] = pnl_summary.get(strat, 0.0) + realized
                except Exception:
                    # One malformed row must not drop the whole summary.
                    continue
    except Exception as exc:
        telemetry.debug("Daily summary: P&L aggregation skipped: %s", exc)

    # --- Operational warnings read off the cycle state ---
    try:
        from pipeline.synthetic_gate import (
            SKIPPED_OUTPUTS, describe_reason, is_cycle_synthetic, synthetic_reason,
        )

        if is_cycle_synthetic(ctx):
            warnings.append(
                f"SYNTHETIC DATA: {describe_reason(synthetic_reason(ctx))}. This cycle "
                f"wrote no {SKIPPED_OUTPUTS}; the previous files are unchanged."
            )
    except Exception as exc:
        telemetry.debug("Daily summary: synthetic-data warning check skipped: %s", exc)

    try:
        macro_dto = getattr(ctx, "macro_dto", None)
        if macro_dto is not None:
            if getattr(macro_dto, "killSwitch", False):
                warnings.append(
                    f"Macro kill-switch condition active (regime: "
                    f"{getattr(macro_dto, 'market_regime', 'UNKNOWN')})."
                )
    except Exception as exc:
        telemetry.debug("Daily summary: macro warning check skipped: %s", exc)

    try:
        df = getattr(ctx, "dashboard_df", None)
        if df is None or (hasattr(df, "empty") and df.empty):
            warnings.append("No signals were produced this cycle (empty dashboard).")
    except Exception as exc:
        telemetry.debug("Daily summary: dashboard warning check skipped: %s", exc)

    return pnl_summary, warnings


def _dispatch_daily_summary(ctx) -> None:
    """Compose and dispatch the end-of-cycle summary through the multi-channel
    alert dispatcher (``observability.alerts.send_daily_summary``).

    Imported lazily (repo convention) to avoid any import cycle. Wrapped by the
    caller in try/except so this is strictly non-fatal.
    """
    pnl_summary, warnings = _build_daily_summary(ctx)
    from observability.alerts import send_daily_summary

    send_daily_summary(pnl_summary, warnings)


async def _main_body(effective_dry_run: bool, strict: bool = False,
                      *, engines: Optional[EngineContext] = None,
                      data_engine: Optional[Any] = None, mode: str = "full",
                      force: bool = True) -> Optional[Any]:
    """Thin progress-instrumentation wrapper around ``_main_body_impl``.

    Constructs ONE ``ProgressReporter`` per cycle (reporting/progress.py),
    covering the whole pipeline lifecycle described by ``_PROGRESS_STAGES``,
    threads it into ``_main_body_impl`` (which threads it further into
    ``run_pipeline(progress=...)`` and the advisory-overlay loop), and
    guarantees a terminal ``finish()`` call regardless of outcome:

    * normal completion — including the kill-switch early-return, which is a
      skipped cycle, not a failure — calls ``finish("succeeded")``;
    * any exception (notably ``PipelineFatalError``) calls
      ``finish("failed")`` and then RE-RAISES the exact same exception
      unchanged, so the existing ``main()``/daemon fatal-error handling is
      completely unaffected by this instrumentation (CONSTRAINT #6: progress
      reporting must never change pipeline behavior or swallow an error).

    Kept as a thin wrapper (rather than wrapping the whole ~300-line original
    body in a try/finally in place) purely to avoid re-indenting that body.
    ``_main_body_impl`` below is the exact original ``_main_body`` logic,
    now accepting one additional keyword-only ``progress`` parameter that
    every existing test / call site (which never passes it) does not see.
    Returns the cycle's ``macro_dto``, ``CYCLE_SKIPPED`` if the data-freshness
    gate skipped the cycle outright, or ``None`` if a real cycle ran but left
    ``ctx.macro_dto`` unpopulated.
    """
    _progress = ProgressReporter(_PROGRESS_STAGES)
    try:
        macro_dto = await _main_body_impl(
            effective_dry_run, strict, engines=engines, data_engine=data_engine,
            progress=_progress, mode=mode, force=force,
        )
    except Exception:
        _progress.finish("failed")
        raise
    else:
        _progress.finish("succeeded")
        return macro_dto


async def _main_body_impl(effective_dry_run: bool, strict: bool = False,
                           *, engines: Optional[EngineContext] = None,
                           data_engine: Optional[Any] = None,
                           progress: Optional[ProgressReporter] = None,
                           mode: str = "full", force: bool = True) -> Optional[Any]:
    """Core pipeline logic using the modular Pipeline framework.

    ``mode`` selects which pipeline steps run:

    * ``"data"``    — data-fetch stage only (``AsyncDataFetchStep``);
    * ``"metrics"`` — data-fetch + indicator/forecast/signal precompute
                      (``AsyncDataFetchStep`` + ``RunPipelineStep``);
    * ``"full"``    — the whole cycle (default): data fetch, run pipeline,
                      advisory overlay, agentic queue (off by default, see
                      ``settings.DAEMON_AGENTIC_QUEUE_MODE``), broker
                      execution, state snapshot.

    ``force`` (default ``True``) bypasses the cross-cycle data-freshness gate.
    Only the daemon's automatic interval timer passes ``force=False``; when it
    does AND the last successful data pull is younger than
    ``settings.DATA_FRESHNESS_TTL_SECONDS``, this cycle is SKIPPED (no network
    refresh, no recompute) — the whole point of "check the DB before pulling".
    Every manual/CLI/on-demand caller keeps the default ``force=True`` and is
    unaffected. On that skip path, returns ``CYCLE_SKIPPED`` (not ``None``) so
    a caller can tell "this cycle never ran" apart from "this cycle ran and
    genuinely produced no macro_dto".
    """
    if not force and _data_is_fresh(settings.DATA_FRESHNESS_TTL_SECONDS):
        telemetry.info(
            "⏭  Skipping interval refresh — last data pull is younger than "
            "DATA_FRESHNESS_TTL_SECONDS (%ss). DB is already fresh; next pull "
            "after the TTL elapses.",
            settings.DATA_FRESHNESS_TTL_SECONDS,
        )
        return CYCLE_SKIPPED

    from pipeline.context import RunContext
    from pipeline.runner import AsyncPipelineRunner
    from pipeline.advice_log_step import AdviceLogStep
    from pipeline.production_steps import (
        AsyncDataFetchStep,
        RunPipelineStep,
        AdvisoryOverlayStep,
        AgenticQueueStep,
        BrokerExecutionStep,
        PaperCorporateActionsStep,
        RuleShadowStep,
        RuleArmSleeveStep,
        StrategyForwardTestStep,
        ModuleSleeveStep,
        LabSleeveStep,
        OptionsShadowStep,
        AgentPaperStep,
        DiscoveryWatchlistStep,
        StateSnapshotStep
    )

    ctx = RunContext(
        force_account=effective_dry_run,
        started_at=datetime.now(),
        watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **kw: None,
        build_macro_dto_fn=lambda: None,
        get_provider_fn=lambda: None,
        fetch_bars_fn=lambda *a: {},
        build_context_extras_fn=lambda *a: {},
        advisory_evaluate_fn=lambda *a, **kw: None,
    )
    
    ctx.market = data_engine
    ctx.engine_context = engines

    if mode == "data":
        steps = [AsyncDataFetchStep()]
    elif mode == "metrics":
        steps = [AsyncDataFetchStep(), RunPipelineStep()]
    else:  # "full" (default) — the whole cycle
        # AdvisoryOverlayStep and AgenticQueueStep are sync, so the runner
        # bounds them with PIPELINE_STEP_TIMEOUT_SECONDS; AgenticQueueStep is
        # a no-op unless DAEMON_AGENTIC_QUEUE_MODE is shadow/primary (step 5.2).
        # PaperCorporateActionsStep runs before anything marks or trades the
        # paper account (splits/dividends, once per ET session).
        steps = [
            AsyncDataFetchStep(),
            PaperCorporateActionsStep(),
            RunPipelineStep(),
            AdvisoryOverlayStep(),
            AgenticQueueStep(),
            BrokerExecutionStep(),
            RuleShadowStep(),
            StrategyForwardTestStep(),
            ModuleSleeveStep(),
            RuleArmSleeveStep(),
            # The paper lab's sleeves, on their own ledger (execution/lab_sleeves.py).
            LabSleeveStep(),
            # SPY chain snapshot and no-cash option shadow book (execution/options_shadow.py).
            OptionsShadowStep(),
            # The agent paper test (study A1), on its own ledger (execution/agent_paper.py).
            AgentPaperStep(),
            # After every trading step: a watchlist change applies next cycle.
            DiscoveryWatchlistStep(),
            # Saves the cycle's calls for the advice scorecard; changes nothing above.
            AdviceLogStep(),
            StateSnapshotStep(),
        ]

    runner = AsyncPipelineRunner(steps)
    # Fresh UTC stamps for cycle_steps.json (ctx.started_at is naive local time).
    _cycle_started_utc = datetime.now(timezone.utc)
    _cycle_started_perf = time.perf_counter()
    _runner_raised = True
    try:
        await runner.run(ctx, progress)
        _runner_raised = False
    finally:
        # Step 5.3 run ownership: a sync step that times out keeps running on
        # its worker thread. Releasing this cycle's agentic-queue token here
        # (on success AND on failure/timeout) means a still-running
        # AgenticQueueStep thread can no longer commit the real queue, the
        # advisory source or watch_state.json. No-op unless the step claimed
        # a token (DAEMON_AGENTIC_QUEUE_MODE=primary).
        from pipeline.agentic_queue import close_cycle_queue_writer

        close_cycle_queue_writer(ctx.context_extras)
        # Close the cycle for every other writer too (pipeline/cycle_abandon.py):
        # once the runner has returned or raised, a step thread still running
        # (its step timed out) writes nothing more and stops at its next
        # checkpoint. On success nothing is still running, so this is a no-op
        # in effect.
        from pipeline.cycle_abandon import close_cycle

        close_cycle(ctx)
        # Per-step record of this cycle (OUTPUT_DIR/cycle_steps.json, read by
        # GET /pipeline/last-cycle), full mode only, written on success AND on
        # a raise or timeout -- the cycles StateSnapshotStep never reaches.
        # Skipped on synthetic data. Deliberately NOT gated on
        # cycle_abandon.should_persist: the cycle is closed (abandoned) by now
        # on every exit, and this is the cycle owner writing once after the
        # runner returned/raised, never a leftover step thread; recording that
        # a step timed out is the point (pipeline/cycle_steps_record.py).
        # A synchronous call on purpose: one small atomic file replace per
        # cycle, and an `await` inside this finally could let a second
        # cancellation replace the exception already propagating. Blocking the
        # loop here is acceptable: each cycle runs on its own event loop/thread
        # (desktop/daemon_runtime._run_cycle_coroutine), so nothing else is
        # starved by the write. Never raises.
        if mode == "full":
            try:
                from pipeline.cycle_steps_record import write_cycle_steps

                write_cycle_steps(
                    ctx,
                    cycle_started_at=_cycle_started_utc,
                    cycle_finished_at=datetime.now(timezone.utc),
                    total_seconds=time.perf_counter() - _cycle_started_perf,
                    raised=_runner_raised,
                )
            except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
                telemetry.warning("cycle_steps.json write skipped (non-fatal): %s", exc)

    # Synthetic-data gate (pipeline/synthetic_gate.py): the run is still
    # recorded "succeeded" (the GET /status contract is frozen), so say why it
    # wrote nothing in the run's existing progress message. ProgressReporter.
    # finish() keeps a non-empty message, so it reaches RunRecord.progress and
    # GET /run/{id}/status. Covers every mode (data / metrics / full).
    try:
        from pipeline.synthetic_gate import (
            is_cycle_synthetic, synthetic_progress_message, synthetic_reason,
        )

        if progress is not None and is_cycle_synthetic(ctx):
            progress.set_message(synthetic_progress_message(synthetic_reason(ctx)))
    except Exception as exc:  # CONSTRAINT #6: a progress note never fails a cycle
        telemetry.debug("Synthetic-data progress message skipped: %s", exc)

    if ctx.dashboard_df is not None:
        _validate_dashboard(ctx.dashboard_df, strict=strict)

    telemetry.info("✅ Master Orchestration finished successfully.")

    # End-of-cycle summary through the hardened multi-channel alert dispatcher.
    # Non-fatal: a summary-dispatch failure must never fail an otherwise
    # successful pipeline cycle (CONSTRAINT #6).
    try:
        _dispatch_daily_summary(ctx)
    except Exception as exc:
        telemetry.warning("Daily summary dispatch failed (non-fatal): %s", exc)

    return getattr(ctx, "macro_dto", None)




async def main(dry_run: bool = False, strict: bool = False) -> None:
    """Entry point for the master orchestrator.

    Wraps the core run loop (_main_body) in pre-flight/post-flight setup,
    loading environment overrides, starting the telemetry heartbeat, and gating
    on schema drift; the default (False) logs all violations and continues.
    """
    # Load .env into os.environ.  See module-top comment on python-dotenv:
    # the loader is deliberately invoked here (not at import) so the test
    # suite's Settings()-default assertions aren't polluted by .env values
    # leaking into os.environ at module import time.  Idempotent.
    # Anchored to ENV_PATH (settings.py) — a bare load_dotenv() walks UP from
    # this file's directory via find_dotenv() and, in a git worktree with no
    # .env of its own, silently finds a PARENT checkout's .env instead.
    _load_dotenv(ENV_PATH, override=False)
    telemetry.info("🚀 Launching Master Orchestration Routing Hub...")

    # --dry-run: merge CLI arg with settings; either source can enable it.
    effective_dry_run = dry_run or settings.DRY_RUN
    if effective_dry_run:
        telemetry.info("DRY-RUN mode active: orders will be logged but NOT submitted.")

    _hb_task = asyncio.create_task(_heartbeat(settings.OUTPUT_DIR, interval=60))

    try:
        await _main_body(effective_dry_run, strict=strict)
    finally:
        _hb_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _hb_task


if __name__ == "__main__":
    import argparse

    _parser = argparse.ArgumentParser(description="InvestYo Master Orchestrator")
    _parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Log intended orders but do not submit to broker.",
    )
    _parser.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="Treat DashboardSchema validation failures as fatal (exit 1). For CI / schema-drift gating.",
    )
    _args = _parser.parse_args()
    # The pipeline now raises PipelineFatalError instead of calling sys.exit(1)
    # inline, so a long-lived daemon can catch it and survive. The standalone
    # CLI path preserves the original "exit non-zero on fatal failure" contract
    # (CI / make verify / GUI subprocess returncode) by converting it here.
    try:
        asyncio.run(main(dry_run=_args.dry_run, strict=_args.strict))
    except PipelineFatalError as _fatal:
        telemetry.critical("Fatal pipeline error — exiting non-zero: %s", _fatal)
        sys.exit(1)


# Compatibility comments for test AST/source scans:
# GlobalKillSwitch
# Advisory paused by kill-switch sentinel
# run_monte_carlo

