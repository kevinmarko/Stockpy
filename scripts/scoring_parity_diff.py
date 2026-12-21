"""
scripts/scoring_parity_diff.py
==============================
Read-only diff of the two scoring paths, per symbol and per signal module.

The platform scores every symbol twice per daemon cycle, through two different
input builders (``.claude/scoring_parity_and_input_defaults_implementation_plan.md``):

* **pipeline** -- ``pipeline/production_steps.py::StrategyEvalStep`` builds a
  universe frame (``vec_df``) and scores it with
  ``SignalAggregator.aggregate_vectorized``. Its Action Signal drives the
  ``main_pipeline`` paper trades.
* **live queue** -- ``engine/advisory.py::evaluate()`` calls
  ``StrategyEngine.evaluate_security`` one symbol at a time. Its
  ``Recommendation`` feeds ``execution_queue.json`` (the Robinhood queue).

This tool runs the REAL code of both paths on one set of inputs and prints,
per symbol, the score and strategy signal of each path, the live queue's
final action, and every module whose weighted contribution differs. It is
the review step for Phases 1-2 of that plan: :func:`compute_paths` takes a
``variant`` (a zero-argument callable returning a context manager that
patches the code under test), and :data:`VARIANTS` is where a proposed fix
registers itself so ``--proposed NAME`` can show current vs proposed.

Inputs
------
* ``--fixture SCENARIO`` -- offline, deterministic synthetic bars (see
  :func:`build_fixture_inputs`); used by ``tests/test_scoring_parity_diff.py``
  and ``tests/test_strategy_eval_scoring_path_parity.py``.
* default (live) -- the cycle universe from
  ``pipeline.advisory_inputs.build_universe_detailed`` (no Robinhood login:
  main-account holdings are not included, the Agentic holdings file and the
  watchlist/discovery/paper sets are; ``--symbols`` overrides), bars and
  fundamentals from ``data.market_data.get_provider()`` (one fetch per symbol,
  shared by both paths), macro from ``build_macro_dto(persist=False)``.

What is held equal on purpose, so only the scoring paths differ: the
forecast (``--forecast none`` = no forecast on either path; ``snapshot`` =
the last daemon cycle's ``forecast_30`` from ``state_snapshot.json``), the
macro DTO, and the bars/fundamentals data. GARCH follows production:
the live queue reuses the pipeline's ``GARCH_Vol`` only when
``settings.ADVISORY_REUSE_PIPELINE_COMPUTE`` is on, otherwise it fits its own.
``pipeline signal`` is evaluate_security's Action Signal before
``EvaluationEngine``'s portfolio-heat overlay (that overlay is not part of
either scoring path and is not run).

Read-only
---------
It never writes a file, DB row, queue or push. The pipeline steps run with
the synthetic-data gate set (``pipeline/synthetic_gate.py``: compute, write
nothing durable), the advisory forecast with ``persist_forecast=False``, the
trade ledger is opened ``readonly`` (an in-memory DB in fixture mode), and
for the duration of the run :func:`read_only_mode` turns off the
settings-gated writers both paths reach (HistoricalStore caching, sentiment
ingestion/audit, news-history archive, FinBERT score cache, PIT capture,
forecast model persistence, symbol ratings, the FMP diagnostic feeds), opens
every ``HistoricalStore`` read-only (the news module's credibility read
otherwise builds a write-mode store, which runs DDL), and hands
``engine.advisory._get_transactions_store()`` the run's read-only ledger.
The overrides are in-process only; nothing is written to ``.env`` or the
runtime-flags store.

Usage::

    python scripts/scoring_parity_diff.py --fixture realistic
    python scripts/scoring_parity_diff.py --fixture spy_missing_short_history --json
    python scripts/scoring_parity_diff.py --symbols JPM,DX --forecast snapshot

Exit code: 0 on success (whatever the diff), 1 when the inputs could not be
built (e.g. no macro data); the tool never fabricates a missing input.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, ContextManager, Dict, Iterator, List, Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

logger = logging.getLogger("scoring_parity_diff")

FIXTURE_SCENARIOS = ("realistic", "spy_missing_short_history")
FORECAST_MODES = ("none", "snapshot")

#: Contribution differences at or below this many score points are "equal".
DELTA_TOL = 1e-9

#: Settings turned off for the run so no settings-gated writer fires. Each is
#: a writer gate reached from StrategyEvalStep / build_context_extras /
#: advisory.evaluate; none changes a module score (the score-relevant reads
#: they guard keep reading what is already stored).
READ_ONLY_SETTING_OVERRIDES: Dict[str, Any] = {
    "HISTORICAL_STORE_ENABLED": False,
    "SENTIMENT_INGESTION_ENABLED": False,
    "SENTIMENT_AUDIT_ENABLED": False,
    "NEWS_HISTORY_CAPTURE_ENABLED": False,
    "FINBERT_SCORE_CACHE_ENABLED": False,
    "PIT_CAPTURE_ENABLED": False,
    "FORECAST_MODEL_PERSISTENCE_ENABLED": False,
    "SYMBOL_RATING_ENABLED": False,
    # StrategyEvalStep's FMP diagnostic feeds upsert into HistoricalStore
    # even on a synthetic cycle; production_steps documents that none of them
    # is read by scoring, sizing or execution.
    "FMP_ANALYST_ENABLED": False,
    "FMP_EARNINGS_ENABLED": False,
    "FMP_INSIDER_ENABLED": False,
    "FMP_SECTOR_SNAPSHOT_ENABLED": False,
    "FMP_ECON_CALENDAR_ENABLED": False,
}


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

@dataclass
class ScoringInputs:
    """One set of inputs fed to BOTH scoring paths."""

    symbols: List[str]
    #: symbol -> OHLCV bars. Includes the benchmark ``SPY`` when available
    #: (the pipeline's relative strength needs it; the advisory path does not
    #: use it today -- that is one of the divergences this tool shows).
    bars: Dict[str, Any]
    #: symbol -> raw fundamentals ``info`` dict (as the market provider returns it).
    fund_info: Dict[str, Dict[str, Any]]
    macro_dto: Any
    #: symbol -> 30-day forecast price, or None (no forecast on either path).
    forecasts: Dict[str, Optional[float]] = field(default_factory=dict)
    forecast_is_fallback: Dict[str, Optional[bool]] = field(default_factory=dict)
    #: symbol -> PortfolioPosition for the advisory path (None = not held).
    positions: Dict[str, Any] = field(default_factory=dict)
    source: str = "fixture"
    notes: List[str] = field(default_factory=list)


def _fixture_ohlcv(n: int, seed: int, drift: float):
    """Deterministic random-walk bars (same generator as
    tests/test_production_steps_edge_ratio_missing_is_nan.py::_ohlcv)."""
    import numpy as np
    import pandas as pd

    rng = np.random.RandomState(seed)
    dates = pd.date_range(end=pd.Timestamp("2026-11-13"), periods=n, freq="B")
    close = np.maximum(100.0 + np.cumsum(rng.normal(drift, 1.0, n)), 5.0)
    return pd.DataFrame({
        "Open": close + rng.normal(0, 0.3, n), "High": close + rng.uniform(0, 1.0, n),
        "Low": close - rng.uniform(0, 1.0, n), "Close": close,
        "Volume": rng.randint(100_000, 1_000_000, n).astype(float),
    }, index=dates)


_FIXTURE_INFO = {
    "shortName": "Acme Corp", "sector": "Technology", "trailingPE": 20.0,
    "priceToBook": 3.0, "bookValue": 10.0, "trailingEps": 5.0,
    "dividendYield": 0.01, "payoutRatio": 0.2, "marketCap": 1_000_000_000.0,
    "beta": 1.1,
}
FIXTURE_SYMBOLS = ("UPT", "DNT", "FLT", "MID", "UP2")
_FIXTURE_DRIFTS = (0.4, -0.4, 0.0, 0.1, 0.25)


def build_fixture_inputs(scenario: str = "realistic") -> ScoringInputs:
    """Production-shaped offline inputs (the scoring-probe fixture).

    ``realistic``: five symbols with 300 bars, SPY present, quote == last
    close, a real (non-fallback) forecast 3% above the price.
    ``spy_missing_short_history``: same, but no SPY bars and MID has only 20.
    """
    from dto_models import MacroEconomicDTO

    if scenario not in FIXTURE_SCENARIOS:
        raise ValueError(f"unknown fixture scenario {scenario!r}; one of {FIXTURE_SCENARIOS}")
    bars = {s: _fixture_ohlcv(300, i + 10, d)
            for i, (s, d) in enumerate(zip(FIXTURE_SYMBOLS, _FIXTURE_DRIFTS))}
    if scenario == "spy_missing_short_history":
        bars["MID"] = bars["MID"].iloc[-20:]
    else:
        bars["SPY"] = _fixture_ohlcv(300, 99, 0.1)
    fund_info = {}
    forecasts = {}
    for s in FIXTURE_SYMBOLS:
        last_close = float(bars[s]["Close"].iloc[-1])
        fund_info[s] = dict(_FIXTURE_INFO, currentPrice=last_close)
        forecasts[s] = last_close * 1.03
    return ScoringInputs(
        symbols=list(FIXTURE_SYMBOLS),
        bars=bars,
        fund_info=fund_info,
        macro_dto=MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0),
        forecasts=forecasts,
        forecast_is_fallback={s: False for s in FIXTURE_SYMBOLS},
        source=f"fixture:{scenario}",
    )


class FixtureMarket:
    """Offline ``MarketDataProvider`` over a :class:`ScoringInputs`: the quote
    is the last close (never stale), bars and fundamentals come from the
    inputs. Anything the inputs lack raises, like a real provider failure."""

    def __init__(self, inputs: ScoringInputs):
        self._inputs = inputs

    def get_latest_quote(self, symbol: str):
        bars = self._inputs.bars[symbol]
        return SimpleNamespace(price=float(bars["Close"].iloc[-1]), is_stale=False)

    def get_intraday_bars(self, symbol: str, lookback_days: int = 252):
        return self._inputs.bars[symbol].copy()

    def get_fundamentals(self, symbol: str):
        return dict(self._inputs.fund_info[symbol])


def _served_window_days() -> int:
    """The calendar-day bar window both live paths serve (data/bars_window.py;
    batch review 32 br016: this script kept its own copy of the 450 floor)."""
    from data.bars_window import serving_lookback_days

    return serving_lookback_days()


class _CachingLiveMarket:
    """Wraps the live provider so each symbol's bars/fundamentals/quote are
    fetched ONCE and both paths read the same data. Bars are fetched at the
    longest lookback either path asks for and trimmed to the requested
    calendar window."""

    def __init__(self, provider: Any, max_lookback_days: int):
        self._p = provider
        self._max = int(max_lookback_days)
        self._bars: Dict[str, Any] = {}
        self._fund: Dict[str, Dict[str, Any]] = {}
        self._quote: Dict[str, Any] = {}

    def get_latest_quote(self, symbol: str):
        if symbol not in self._quote:
            self._quote[symbol] = self._p.get_latest_quote(symbol)
        return self._quote[symbol]

    def get_intraday_bars(self, symbol: str, lookback_days: int = 252):
        import pandas as pd

        if symbol not in self._bars:
            self._bars[symbol] = self._p.get_intraday_bars(symbol, lookback_days=self._max)
        df = self._bars[symbol]
        if df is None or df.empty or lookback_days >= self._max:
            return None if df is None else df.copy()
        cutoff = df.index.max() - pd.Timedelta(days=int(lookback_days))
        return df[df.index >= cutoff].copy()

    def get_fundamentals(self, symbol: str):
        if symbol not in self._fund:
            self._fund[symbol] = self._p.get_fundamentals(symbol) or {}
        return dict(self._fund[symbol])

    def __getattr__(self, item):  # anything else: the real provider
        return getattr(self._p, item)


def _snapshot_forecasts(symbols: List[str]) -> Dict[str, Dict[str, Any]]:
    """symbol -> {"forecast_30", "forecast_is_fallback"} from the last daemon
    cycle's state snapshot (read-only). Missing file/keys -> {}."""
    from settings import settings

    path = Path(settings.OUTPUT_DIR) / "state_snapshot.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("state snapshot unreadable (%s): no forecasts", exc)
        return {}
    wanted = set(symbols)
    out: Dict[str, Dict[str, Any]] = {}
    for sig in payload.get("signals") or []:
        sym = str(sig.get("symbol", "")).upper()
        if sym in wanted:
            out[sym] = sig
    return out


def build_live_inputs(
    symbols: Optional[List[str]] = None,
    *,
    forecast_mode: str = "none",
    market: Any = None,
) -> ScoringInputs:
    """Inputs for the current universe from live data (network). Raises
    RuntimeError when macro data cannot be built -- never a fabricated DTO."""
    from data.market_data import get_provider
    from execution.agentic_holdings import load_agentic_positions
    from pipeline.advisory_inputs import build_macro_dto, build_universe_detailed
    from settings import settings

    notes: List[str] = []
    if symbols:
        universe = [s.strip().upper() for s in symbols if s.strip()]
        notes.append("universe: --symbols override")
    else:
        built = build_universe_detailed(None)
        universe = list(built.symbols)
        notes.append(
            "universe: build_universe_detailed(snapshot=None) -- Robinhood "
            "main-account holdings are not included (no login from a script)"
        )
    if market is None:
        market = _CachingLiveMarket(get_provider(), _served_window_days())

    bars: Dict[str, Any] = {}
    fund_info: Dict[str, Dict[str, Any]] = {}
    for sym in list(universe) + ["SPY"]:
        try:
            # The window both live paths serve (data/bars_window.py).
            from data.bars_window import serving_lookback_days

            df = market.get_intraday_bars(sym, lookback_days=serving_lookback_days())
            if df is not None and not df.empty:
                bars[sym] = df
        except Exception as exc:
            notes.append(f"{sym}: bars unavailable ({type(exc).__name__})")
        if sym == "SPY" and sym not in universe:
            continue
        try:
            fund_info[sym] = market.get_fundamentals(sym) or {}
        except Exception as exc:
            notes.append(f"{sym}: fundamentals unavailable ({type(exc).__name__})")
            fund_info[sym] = {}
    universe = [s for s in universe if s in bars]

    try:
        macro = build_macro_dto(persist=False)
    except Exception as exc:
        raise RuntimeError(f"macro DTO unavailable: {exc}") from exc

    forecasts: Dict[str, Optional[float]] = {s: None for s in universe}
    fallback: Dict[str, Optional[bool]] = {s: None for s in universe}
    if forecast_mode == "snapshot":
        snap = _snapshot_forecasts(universe)
        for s in universe:
            f30 = (snap.get(s) or {}).get("forecast_30")
            forecasts[s] = float(f30) if isinstance(f30, (int, float)) and f30 > 0 else None
            fb = (snap.get(s) or {}).get("forecast_is_fallback")
            fallback[s] = None if fb is None else bool(fb)
        notes.append(f"forecast: state snapshot ({sum(v is not None for v in forecasts.values())}/{len(universe)})")
    else:
        notes.append("forecast: none on either path")

    try:
        positions = dict(load_agentic_positions() or {})
    except Exception as exc:
        positions = {}
        notes.append(f"agentic holdings unreadable ({type(exc).__name__}); treated as not held")

    return ScoringInputs(
        symbols=universe, bars=bars, fund_info=fund_info, macro_dto=macro,
        forecasts=forecasts, forecast_is_fallback=fallback, positions=positions,
        source="live", notes=notes,
    )


# ---------------------------------------------------------------------------
# Instrumentation (records what the real code computed; changes nothing)
# ---------------------------------------------------------------------------

class _RecordingStrategyEngine:
    """Delegates to a real StrategyEngine and records each evaluate_security
    call's keyword inputs and output dict, keyed by ticker."""

    def __init__(self, engine: Any):
        self._engine = engine
        self.calls: Dict[str, Dict[str, Any]] = {}

    def evaluate_security(self, *args, **kwargs):
        out = self._engine.evaluate_security(*args, **kwargs)
        bar = kwargs.get("bar", args[0] if args else None)
        self.calls[str(getattr(bar, "ticker", ""))] = {"kwargs": kwargs, "output": out}
        return out

    def __getattr__(self, item):
        return getattr(self._engine, item)


class _PassThroughEvaluator:
    """EvaluationEngine stand-in: the heat/attribution overlay is not part of
    either scoring path, and the real one reads the trade ledger."""

    def evaluate_portfolio(self, df, benchmark_df=None, data_provider=None, **_kw):
        return df


class _NullForecaster:
    """Used by the advisory path only when the inputs carry no forecast for a
    symbol: no forecast on either path (the pipeline gets NaN)."""

    def generate_forecast(self, *args, **kwargs):
        return {}


@contextlib.contextmanager
def _record_aggregations() -> Iterator[Dict[str, Any]]:
    """Wrap SignalAggregator.aggregate / aggregate_vectorized to record each
    ticker's per-module SignalOutputs. Restored on exit."""
    from signals import SignalAggregator

    rec: Dict[str, Any] = {"row": {}, "vectorized": {}, "vectorized_ran": False}
    orig_row = SignalAggregator.aggregate
    orig_vec = SignalAggregator.aggregate_vectorized

    def _row(self, row, ctx):
        res = orig_row(self, row, ctx)
        rec["row"][str(row.get("ticker") or row.get("Symbol") or "")] = res
        return res

    def _vec(self, df, ctx):
        res = orig_vec(self, df, ctx)
        rec["vectorized_ran"] = True
        rec["vectorized"].update(res)
        return res

    SignalAggregator.aggregate = _row
    SignalAggregator.aggregate_vectorized = _vec
    try:
        yield rec
    finally:
        SignalAggregator.aggregate = orig_row
        SignalAggregator.aggregate_vectorized = orig_vec


@contextlib.contextmanager
def read_only_mode(transactions_store: Any = None) -> Iterator[None]:
    """In-process read-only guard for one run; everything is restored on exit.

    * READ_ONLY_SETTING_OVERRIDES: the settings-gated writers are off;
    * ``data.historical_store.HistoricalStore`` is always constructed
      ``readonly=True`` (a read on a missing DB degrades to empty, a stray
      write raises and is dead-lettered by its caller -- never written);
    * ``engine.advisory._get_transactions_store`` returns ``transactions_store``
      (when given) instead of building the write-mode singleton.
    """
    import data.historical_store as _hs
    import engine.advisory as _adv
    from settings import settings

    saved: Dict[str, Any] = {}
    orig_hs_init = _hs.HistoricalStore.__init__
    orig_get_store = _adv._get_transactions_store

    def _readonly_hs_init(self, db_path=None, *, readonly=False):
        orig_hs_init(self, db_path, readonly=True)

    try:
        for key, value in READ_ONLY_SETTING_OVERRIDES.items():
            if hasattr(settings, key):
                saved[key] = getattr(settings, key)
                setattr(settings, key, value)
        _hs.HistoricalStore.__init__ = _readonly_hs_init
        if transactions_store is not None:
            _adv._get_transactions_store = lambda: transactions_store
        yield
    finally:
        _hs.HistoricalStore.__init__ = orig_hs_init
        _adv._get_transactions_store = orig_get_store
        for key, value in saved.items():
            setattr(settings, key, value)


# ---------------------------------------------------------------------------
# The two paths
# ---------------------------------------------------------------------------

def _coverage_floored(tup: Any) -> bool:
    """True when the aggregator held this ticker at "HOLD (insufficient data)"
    (the core-input coverage floor): its score_log leads with that line."""
    from signals.aggregator import INSUFFICIENT_DATA_TEXT

    if tup is None:
        return False
    return any(str(line).startswith(INSUFFICIENT_DATA_TEXT) for line in (tup[1] or []))


def _module_view(outputs: Dict[str, Any], components: Dict[str, float]) -> Dict[str, Dict[str, Any]]:
    """module -> {contribution, score, explanation}. ``contribution`` is the
    Score_Components value (None when the module was gated/disabled or its
    score was unavailable)."""
    view: Dict[str, Dict[str, Any]] = {}
    for name in sorted(set(outputs) | set(components)):
        out = outputs.get(name)
        expl = (getattr(out, "explanation", "") or "").strip().split("\n")[0] if out is not None else ""
        score = getattr(out, "score", None) if out is not None else None
        view[name] = {
            "contribution": components.get(name),
            "score": None if score is None or (isinstance(score, float) and math.isnan(score)) else float(score),
            "explanation": expl[:160],
        }
    return view


def run_pipeline_path(inputs: ScoringInputs, *, transactions_store: Any) -> Dict[str, Dict[str, Any]]:
    """TrendVolatilityStep -> ProcessingStep -> StrategyEvalStep, the daemon's
    order (MacroStep is replaced by the shared macro DTO, ForecastingStep by
    the shared forecast). Returns symbol -> result dict."""
    import pipeline.production_steps as ps
    from pipeline.context import RunContext
    from strategy_engine import StrategyEngine

    ctx = RunContext(
        force_account=False, started_at=datetime.now(), watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda *a, **k: None,
        build_macro_dto_fn=lambda *a, **k: None, get_provider_fn=lambda *a, **k: None,
        fetch_bars_fn=lambda *a, **k: {}, build_context_extras_fn=lambda *a, **k: {},
        advisory_evaluate_fn=lambda *a, **k: None,
    )
    ctx.symbols = list(inputs.symbols)
    ctx.tech_raw = {s: df.copy() for s, df in inputs.bars.items()}
    ctx.fund_raw = {s: {"info": dict(info)} for s, info in inputs.fund_info.items()}
    ctx.macro_dto = inputs.macro_dto
    # Read-only: the synthetic-data gate makes every step compute as usual
    # and skip its durable writes (pipeline/synthetic_gate.py).
    ctx.context_extras["data_is_synthetic"] = True

    ps.TrendVolatilityStep().run(ctx)
    ps.ProcessingStep().run(ctx)
    df = ctx.dashboard_df
    df["Forecast_30"] = df["Symbol"].map(
        lambda s: inputs.forecasts.get(s) if inputs.forecasts.get(s) is not None else float("nan")
    )
    df["Forecast_30_Is_Fallback"] = df["Symbol"].map(
        lambda s: inputs.forecast_is_fallback.get(s)
        if isinstance(inputs.forecast_is_fallback.get(s), bool) else float("nan")
    ).astype(object)

    recorder = _RecordingStrategyEngine(StrategyEngine(transactions_store=transactions_store))
    ctx.engine_context = SimpleNamespace(strategy_engine=recorder, evaluation_engine=_PassThroughEvaluator())
    with _record_aggregations() as agg:
        ps.StrategyEvalStep().run(ctx)

    dash = ctx.dashboard_df.set_index("Symbol")
    results: Dict[str, Dict[str, Any]] = {}
    for sym in inputs.symbols:
        call = recorder.calls.get(sym)
        if call is None:
            results[sym] = {"scored": False, "reason": "not scored by StrategyEvalStep (no price / dead-lettered)"}
            continue
        kwargs, out = call["kwargs"], call["output"]
        tup = kwargs.get("precomputed_signal_tuple")
        path = "vectorized" if tup is not None else "per_ticker_fallback"
        if tup is None:
            tup = agg["row"].get(sym)
        outputs = tup[4] if tup is not None else {}
        components = dict(out.get("Score_Components") or {})
        results[sym] = {
            "scored": True,
            "score": int(out["Score"]),
            "signal": str(out["Action Signal"]),
            "dashboard_signal": str(dash.loc[sym, "Action Signal"]) if sym in dash.index else None,
            "scoring_path": path,
            "insufficient_data": _coverage_floored(tup),
            "price": float(kwargs["bar"].close),
            "modules": _module_view(outputs, components),
            "inputs": {k: v for k, v in kwargs.items()
                       if k not in ("bar", "fundamentals", "macro", "precomputed_signal_tuple",
                                    "robinhood_position", "context_extras")},
        }
    results["__frame__"] = {
        "dashboard": ctx.dashboard_df,
        # What AdvisoryOverlayStep hands build_context_extras (one source of
        # truth for the cycle's pre-computed context and SPY bars).
        "shared_context": ctx.context_extras.get("shared_context"),
        "benchmark_bars": ps._cycle_benchmark_bars(ctx),
    }
    return results


def run_advisory_path(
    inputs: ScoringInputs,
    *,
    market: Any,
    transactions_store: Any,
    dashboard_df: Any = None,
    shared_context: Any = None,
    benchmark_bars: Any = None,
) -> Dict[str, Dict[str, Any]]:
    """engine.advisory.evaluate() per symbol, the way AdvisoryOverlayStep calls
    it (same context_extras builders, same GARCH-reuse rule). ``shared_context``
    / ``benchmark_bars``: the pipeline run's pre-computed context and SPY bars,
    which AdvisoryOverlayStep passes to ``build_context_extras``; None makes
    it recompute / fetch them itself (its fallback)."""
    import pipeline.production_steps as ps
    from engine.advisory import evaluate
    from pipeline.advisory_inputs import build_context_extras, fetch_bars_for_universe
    from settings import settings
    from strategy_engine import StrategyEngine

    symbols = list(inputs.symbols)
    bars_dict = fetch_bars_for_universe(symbols, market)
    context_extras = build_context_extras(
        symbols, bars_dict, inputs.macro_dto, market,
        benchmark_bars=benchmark_bars, shared_context=shared_context,
    )
    rows_by_symbol: Dict[str, dict] = {}
    if dashboard_df is not None:
        for row in dashboard_df.to_dict("records"):
            rows_by_symbol[str(row.get("Symbol", "")).upper()] = row
    reuse = bool(settings.ADVISORY_REUSE_PIPELINE_COMPUTE)
    recorder = _RecordingStrategyEngine(StrategyEngine(transactions_store=transactions_store))
    snapshot = ps._empty_account_snapshot()

    results: Dict[str, Dict[str, Any]] = {}
    with _record_aggregations() as agg:
        for sym in symbols:
            garch, _forecast, _fb = ps._select_precomputed_for_row(rows_by_symbol.get(sym), reuse)
            rec = evaluate(
                symbol=sym,
                position=inputs.positions.get(sym),
                market=market,
                snapshot=snapshot,
                macro_dto=inputs.macro_dto,
                transactions_store=transactions_store,
                context_extras=context_extras,
                strategy_engine=recorder,
                forecasting_engine=_NullForecaster(),
                precomputed_garch=garch,
                precomputed_forecast=inputs.forecasts.get(sym),
                precomputed_forecast_is_fallback=inputs.forecast_is_fallback.get(sym),
                persist_forecast=False,
            )
            call = recorder.calls.get(sym)
            if call is None:
                results[sym] = {"scored": False, "reason": "evaluate_security not reached",
                                "action": rec.action, "data_quality": rec.data_quality}
                continue
            kwargs, out = call["kwargs"], call["output"]
            tup = agg["row"].get(sym)
            components = dict(out.get("Score_Components") or {})
            results[sym] = {
                "scored": True,
                "score": int(out["Score"]),
                "signal": str(out["Action Signal"]),
                "action": rec.action,
                "data_quality": rec.data_quality,
                "insufficient_data": _coverage_floored(tup),
                "price": float(kwargs["bar"].close),
                "modules": _module_view(tup[4] if tup is not None else {}, components),
                "inputs": {k: v for k, v in kwargs.items()
                           if k not in ("bar", "fundamentals", "macro", "context_extras",
                                        "robinhood_position")},
            }
    return results


def _null_variant() -> ContextManager:
    return contextlib.nullcontext()


#: name -> zero-argument callable returning a context manager that applies a
#: proposed code change for the duration of a run. Phases 1-2 register their
#: fix here (e.g. "phase1_symbol_and_spy") so the operator can review
#: ``--proposed NAME`` before it ships.
VARIANTS: Dict[str, Callable[[], ContextManager]] = {"current": _null_variant}


def compute_paths(
    inputs: ScoringInputs,
    *,
    variant: Optional[Callable[[], ContextManager]] = None,
    market: Any = None,
    transactions_store: Any = None,
) -> Dict[str, Any]:
    """Run both scoring paths on ``inputs`` under ``variant`` and diff them.

    Returns ``{"source", "notes", "symbols": {sym: {...}}}`` where each symbol
    carries ``pipeline``/``advisory`` results and ``module_deltas`` (advisory
    contribution minus pipeline contribution, only where they differ).
    """
    if market is None:
        market = FixtureMarket(inputs) if inputs.source.startswith("fixture") else None
        if market is None:
            raise ValueError("live inputs need the market they were built with")
    if transactions_store is None:
        from transactions_store import TransactionsStore

        transactions_store = (
            TransactionsStore(db_url="sqlite:///:memory:")
            if inputs.source.startswith("fixture") else TransactionsStore(readonly=True)
        )
    variant = variant or _null_variant
    with read_only_mode(transactions_store), variant():
        pipeline = run_pipeline_path(inputs, transactions_store=transactions_store)
        frame = pipeline.pop("__frame__")
        advisory = run_advisory_path(
            inputs, market=market, transactions_store=transactions_store,
            dashboard_df=frame["dashboard"],
            shared_context=frame["shared_context"],
            benchmark_bars=frame["benchmark_bars"],
        )

    per_symbol: Dict[str, Any] = {}
    for sym in inputs.symbols:
        p, a = pipeline.get(sym, {}), advisory.get(sym, {})
        entry: Dict[str, Any] = {"pipeline": p, "advisory": a, "module_deltas": {}}
        if p.get("scored") and a.get("scored"):
            names = sorted(set(p["modules"]) | set(a["modules"]))
            for name in names:
                pc = (p["modules"].get(name) or {}).get("contribution")
                ac = (a["modules"].get(name) or {}).get("contribution")
                pv = 0.0 if pc is None else float(pc)
                av = 0.0 if ac is None else float(ac)
                if abs(av - pv) > DELTA_TOL or (pc is None) != (ac is None):
                    entry["module_deltas"][name] = {
                        "pipeline": pc, "advisory": ac, "delta": av - pv,
                        "pipeline_explanation": (p["modules"].get(name) or {}).get("explanation", ""),
                        "advisory_explanation": (a["modules"].get(name) or {}).get("explanation", ""),
                    }
            entry["score_delta"] = a["score"] - p["score"]
            entry["signal_differs"] = a["signal"] != p["signal"]
        per_symbol[sym] = entry
    return {"source": inputs.source, "notes": list(inputs.notes), "symbols": per_symbol}


def compare(
    inputs: ScoringInputs,
    *,
    proposed: Optional[str] = None,
    market: Any = None,
    transactions_store: Any = None,
) -> Dict[str, Any]:
    """``{"current": compute_paths(...), "proposed": ... or None}``."""
    current = compute_paths(inputs, variant=VARIANTS["current"], market=market,
                            transactions_store=transactions_store)
    prop = None
    if proposed is not None:
        if proposed not in VARIANTS:
            raise KeyError(f"unknown variant {proposed!r}; registered: {sorted(VARIANTS)}")
        prop = compute_paths(inputs, variant=VARIANTS[proposed], market=market,
                             transactions_store=transactions_store)
        prop["variant"] = proposed
    return {"current": current, "proposed": prop}


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def _json_safe(obj: Any) -> Any:
    """NaN/inf -> None, numpy scalars -> Python, unknown objects -> str."""
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, bool) or obj is None or isinstance(obj, str):
        return obj
    if isinstance(obj, (int, float)):
        f = float(obj)
        if isinstance(obj, int) and not isinstance(obj, bool):
            return int(obj)
        return f if math.isfinite(f) else None
    try:
        import numpy as np

        if isinstance(obj, np.generic):
            return _json_safe(obj.item())
    except ImportError:  # pragma: no cover
        pass
    return str(obj)


def to_json(report: Dict[str, Any]) -> str:
    return json.dumps(_json_safe(report), indent=2, sort_keys=True, allow_nan=False)


def _fmt_side(r: Dict[str, Any], *, live: bool) -> str:
    if not r.get("scored"):
        return f"unscored ({r.get('reason', '')})"
    s = f"{r['score']:>3} {r['signal']}"
    if r.get("insufficient_data"):
        s += "*"
    if live:
        s += f" -> {r.get('action')}"
    return s


def format_text(report: Dict[str, Any]) -> str:
    lines: List[str] = []
    for label in ("current", "proposed"):
        res = report.get(label)
        if res is None:
            continue
        title = label if label == "current" else f"proposed ({res.get('variant')})"
        lines.append(f"== {title}: {res['source']} ==")
        for note in res.get("notes") or []:
            lines.append(f"   note: {note}")
        lines.append(f"{'symbol':<8}{'pipeline (paper)':<24}{'live queue (advisory)':<34}{'dScore':>7}  modules that differ (advisory - pipeline, points)")
        for sym, e in res["symbols"].items():
            p, a = e["pipeline"], e["advisory"]
            d = e.get("score_delta")
            deltas = ", ".join(f"{n} {v['delta']:+.1f}" for n, v in e["module_deltas"].items())
            lines.append(
                f"{sym:<8}{_fmt_side(p, live=False):<24}{_fmt_side(a, live=True):<34}"
                f"{'' if d is None else f'{d:+d}':>7}  {deltas or '-'}"
            )
        if any(e[side].get("insufficient_data") for e in res["symbols"].values()
               for side in ("pipeline", "advisory")):
            lines.append("   * held at HOLD (insufficient data): the core-input coverage floor "
                         "(signals/aggregator.py) set the score to 50")
        lines.append("")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    from scripts._bootstrap import bootstrap

    bootstrap()

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fixture", choices=FIXTURE_SCENARIOS, default=None,
                        help="offline deterministic inputs instead of the live universe")
    parser.add_argument("--symbols", default=None, help="comma-separated live universe override")
    parser.add_argument("--forecast", choices=FORECAST_MODES, default="none",
                        help="live mode: forecast held equal on both paths (default none)")
    parser.add_argument("--proposed", default=None, choices=sorted(VARIANTS),
                        help="also run a registered variant of the code (see VARIANTS)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    market = None
    try:
        if args.fixture:
            inputs = build_fixture_inputs(args.fixture)
        else:
            from data.market_data import get_provider
            from settings import settings

            # One caching market for the input build AND both paths, so every
            # path reads the same fetched data.
            market = _CachingLiveMarket(get_provider(), _served_window_days())
            with read_only_mode():
                inputs = build_live_inputs(
                    args.symbols.split(",") if args.symbols else None,
                    forecast_mode=args.forecast, market=market,
                )
    except Exception as exc:
        print(f"scoring_parity_diff: inputs unavailable: {exc}", file=sys.stderr)
        return 1

    report = compare(inputs, proposed=args.proposed, market=market)
    print(to_json(report) if args.json else format_text(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
