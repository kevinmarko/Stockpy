"""
api/metrics_api.py
==================
STANDALONE FastAPI service exposing computed indicators, forecasts, options
directives, and signal breakdowns. Consumed by the React PWA.

Run standalone::

    uvicorn api.metrics_api:app --port 8604

Auth posture: a **fail-open** ``settings.STATE_API_TOKEN`` bearer (copy of
``api/state_api.py``); ``/health`` always open. GET-only CORS.

Honesty (CONSTRAINT #4): NaN/inf → ``null`` via ``_clean_nan``; a metric that
cannot be computed is ``null``, never a fabricated ``0.0``. Dead-letter safe
(CONSTRAINT #6): a per-symbol compute failure degrades to 404 / partial rather
than crashing the service.

This module MAY import the heavy calculation engines (unlike ``state_api.py`` /
``control_api.py``, which are AST-guarded against exactly that).
"""
from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime
from typing import Any, Dict, List, Optional

import pandas as pd
from fastapi import Depends, FastAPI, HTTPException, Query
from api._redact import install_redacting_exception_handler
from fastapi.middleware.cors import CORSMiddleware

from dotenv import load_dotenv as _load_dotenv

from settings import ENV_PATH, settings

# Load .env before any subsequent project import. Standalone
# `uvicorn api.metrics_api:app` has no main()-style entry point to hook this
# into the way main_orchestrator.py does, so it runs
# here, at true module top, anchored to ENV_PATH (settings.py) — a bare
# load_dotenv() walks UP from this file's directory via find_dotenv() and,
# in a git worktree with no .env of its own, silently finds a PARENT
# checkout's .env instead.
_load_dotenv(ENV_PATH, override=False)

from api.auth import require_read_token as require_token
from api.cors import LAN_TAILSCALE_ORIGIN_REGEX
from data.historical_store import HistoricalStore
from data.market_data import _usable_price, get_provider
from processing_engine import ProcessingEngine
from forecasting_engine import ForecastingEngine
from sentiment_risk_engine import SentimentRiskEngine
from signals.news_catalyst import get_symbol_news_catalyst_details
from signals.registry import global_registry
from signals.aggregator import SignalAggregator
from signals.base import SignalContext, SignalModule
from dto_models import FundamentalDataDTO, MacroEconomicDTO, MarketBarDTO
from pilots.scoring import load_snapshot, _coerce_float
from pilots.symbols import find_signal
from shared.api_bar_cache import get_bars_cached
import engine.advisory
from strategy_engine import StrategyEngine

logger = logging.getLogger(__name__)

app = FastAPI(
    title="InvestYo Metrics & Signals API",
    description="Computed indicators, forecasts, options, and signal breakdowns.",
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ALLOWED_ORIGINS,
    allow_origin_regex=LAN_TAILSCALE_ORIGIN_REGEX,
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["Authorization", "Content-Type"],
)

# Structural backstop for exception-message leakage: redacts every
# HTTPException.detail before it reaches the client, so a future endpoint
# that raises HTTPException(detail=str(exc)) directly is covered even if it
# forgets an explicit redact_line() call. See api/_redact.py. (No call site
# in this file currently interpolates str(exc) into a detail, but this
# closes the class of bug structurally rather than per-endpoint.)
install_redacting_exception_handler(app)

def _clean_nan(obj: Any) -> Any:
    """Recursively convert NaN/inf floats to ``None`` (JSON ``null``)."""
    if isinstance(obj, dict):
        return {k: _clean_nan(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clean_nan(x) for x in obj]
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    return obj


def _fetch_bars(symbol: str, lookback_days: int) -> Optional[pd.DataFrame]:
    """HistoricalStore-routed bar fetch (provider top-up). None on failure/empty."""
    try:
        # Read-only frames are cached per (symbol, lookback, ET date) for
        # settings.API_BAR_CACHE_TTL_SECONDS (shared/api_bar_cache.py); a
        # readonly store would otherwise live-top-up on every request.
        df = get_bars_cached(
            symbol,
            lookback_days,
            lambda: HistoricalStore(readonly=True).get_bars(
                symbol, lookback_days=lookback_days, provider=get_provider()
            ),
        )
        if df is None or df.empty:
            return None
        return df
    except Exception as exc:
        logger.warning("metrics_api: bars fetch failed for %s: %s", symbol, exc)
        return None


def _current_price(symbol: str, bars: pd.DataFrame) -> float:
    """Live quote price, falling back to the last bar Close; NaN when neither is
    a finite positive number (never fabricated)."""
    try:
        quote = get_provider().get_latest_quote(symbol)
        # Yahoo's previous close is no live price; the advisory uses the stored close too.
        stand_in = getattr(quote, "from_previous_close", False) is True
        price = None if stand_in else _usable_price(quote.price)
    except Exception as exc:  # noqa: BLE001 - any quote failure falls back to the bar
        logger.debug("metrics_api: quote failed for %s: %s", symbol, exc)
        price = None
    if price is None:
        price = _usable_price(bars["Close"].iloc[-1])
    return float("nan") if price is None else price


class _MacroProxy:
    """``MacroEconomicDTO``-shaped stub (``.vix``/``.market_regime`` only) so
    the VRP regime gate inside ``build_premium_directive`` fires without a
    live FRED round-trip. Mirrors ``gui/panels/options_matrix.py::_MacroProxy``
    / ``options_ondemand.py::_MacroProxy`` / ``reporting/options_snapshot.py::_MacroProxy``."""

    def __init__(self, vix: float, market_regime: str):
        self.vix = vix
        self.market_regime = market_regime


# Neutral defaults — the VRP regime gate in build_premium_directive only fires
# on POSITIVE evidence of stress (VIX >= 30 or a CREDIT EVENT regime), so a
# neutral default here reproduces "no override" rather than silently gating.
# Mirrors options_ondemand.py's MACRO_DEFAULT_VIX/MACRO_DEFAULT_REGIME.
_MACRO_DEFAULT_VIX = 15.0
_MACRO_DEFAULT_REGIME = "RISK ON"


@app.get("/health")
def health_check() -> Dict[str, str]:
    return {"status": "ok", "service": "metrics_api"}


@app.get("/metrics/technicals/{symbol}", dependencies=[Depends(require_token)])
def get_technicals(symbol: str) -> Dict[str, Any]:
    """Last-row technical indicators for ``symbol`` (NaN → null).

    ``ProcessingEngine.calculate_technicals_vectorized`` takes a ``{symbol: df}``
    dict (NOT a bare DataFrame) and returns a ``{symbol: metrics_dict}`` mapping;
    each value is already a flat dict of last-row scalar indicators.
    """
    symbol = symbol.upper()
    bars = _fetch_bars(symbol, 252)
    if bars is None:
        raise HTTPException(status_code=404, detail=f"No bar data available for {symbol}")
    try:
        res = ProcessingEngine().calculate_technicals_vectorized({symbol: bars})
    except Exception as exc:
        logger.warning("metrics_api: technicals failed for %s: %s", symbol, exc)
        raise HTTPException(status_code=404, detail="Technicals calculation failed")
    metrics = res.get(symbol)
    if not metrics:
        raise HTTPException(status_code=404, detail="Insufficient data for technicals")
    return _clean_nan(dict(metrics))


@app.get("/metrics/forecast/{symbol}", dependencies=[Depends(require_token)])
def get_forecast(symbol: str) -> Dict[str, Any]:
    """Multi-horizon forecast (Forecast_10/30/60/90, ARIMA, Monte Carlo bands).

    ``ForecastingEngine.generate_forecast`` takes a ``row: pd.Series`` (for the
    sector/symbol lookup) plus ``current_price`` and the OHLCV ``history_df``;
    it internally derives the Close series, so a minimal ``row`` suffices.

    (The former ``attention`` key -- the BERT-LLA attention-weight overlay --
    was removed with BERT-LLA in forecasting rebuild F4 part 1; it was always
    ``null`` in the live deployment.)
    """
    symbol = symbol.upper()
    bars = _fetch_bars(symbol, 504)
    if bars is None:
        raise HTTPException(status_code=404, detail=f"No bar data available for {symbol}")
    current_price = _current_price(symbol, bars)
    row = pd.Series({"sector": "Unknown", "Symbol": symbol})
    engine = ForecastingEngine()
    try:
        result = engine.generate_forecast(
            row=row,
            current_price=current_price,
            history_series=bars["Close"],
            history_df=bars,
            # A read endpoint never writes: no ledger rows and no model-cache
            # artifact fitted on this ad-hoc 504-bar window (batch review 31).
            persist=False,
        )
    except Exception as exc:
        logger.warning("metrics_api: forecast failed for %s: %s", symbol, exc)
        raise HTTPException(status_code=404, detail="Forecast calculation failed")
    return _clean_nan(dict(result))


async def _raise_async(exc: BaseException) -> Any:
    raise exc


@app.get("/metrics/sentiment/{symbol}", dependencies=[Depends(require_token)])
async def get_sentiment(symbol: str) -> Dict[str, Any]:
    """Sentiment Dynamics for ``symbol`` — Antigravity Agent news sentiment
    plus GJR-GARCH asymmetric-volatility persistence, merged with a
    ``signals.news_catalyst.get_symbol_news_catalyst_details`` news-catalyst
    detail bundle (headlines, per-headline FinBERT/lexicon scores, earnings
    proximity).

    Honesty contract (CONSTRAINT #4): an unconfigured/unavailable agent (SDK
    missing, no ``GEMINI_API_KEY``, or a failed live call) is a legitimate,
    expected state — matching the cold-start-degrades-to-honest-empty-shape
    convention used throughout ``api/pilots_api.py`` — so it degrades to a
    normal 200 response with ``sentiment_score``/``sentiment_intensity``/
    ``credibility_score`` all ``null`` and ``"source": "unavailable"``,
    NEVER an ``HTTPException``. Only genuinely missing bar data (can't compute
    returns at all) 404s.

    ``SentimentRiskEngine.get_live_sentiment`` is the single fixed engine call
    shared with the Streamlit ``gui/panels/sentiment_dynamics.py`` panel — one
    honesty contract enforced centrally, not two divergent implementations.
    This handler does NOT modify ``sentiment_risk_engine.py`` — the two
    results are combined here, at the API boundary, matching that module's
    own docstring ("never touches ``signals/`` or ``StrategyEngine``").

    The two calls run CONCURRENTLY via ``asyncio.gather`` — the news-catalyst
    helper does blocking network I/O + FinBERT inference, so it is wrapped in
    ``asyncio.to_thread`` rather than awaited inline (which would stall the
    event loop for every other concurrent request). A news-catalyst failure
    degrades that portion of the response to
    ``headlines: [], earnings_catalyst: None, provider_used: "none"``
    (logged, not propagated) — the Antigravity-agent fields above keep their
    own independent honesty contract regardless of how the news-catalyst call
    fares.
    """
    symbol = symbol.upper()
    # _fetch_bars is sync DB + provider I/O: run it off the event loop.
    bars = await asyncio.to_thread(_fetch_bars, symbol, 252)
    if bars is None:
        raise HTTPException(status_code=404, detail=f"No bar data available for {symbol}")

    # We need the close series for returns to compute the leverage effect
    returns = bars['Close'].pct_change().dropna()
    date = datetime.now()

    # Start the news-catalyst thread first so it overlaps the GARCH fit.
    catalyst_task = asyncio.ensure_future(
        asyncio.to_thread(get_symbol_news_catalyst_details, symbol)
    )

    engine = SentimentRiskEngine()
    # get_live_sentiment runs the CPU-bound GJR-GARCH fit
    # (compute_asymmetric_volatility) inline on the event loop. Fit it in a
    # worker thread here and hand the finished result to this request's own
    # engine instance, so the coroutine below only awaits the agent call. The
    # result is the same fit on the same returns; a fit failure is still the
    # engine's own honest (None, None, None).
    fit_fn = getattr(engine, "compute_asymmetric_volatility", None)
    if callable(fit_fn):
        try:
            garch_fit = await asyncio.to_thread(fit_fn, returns)
        except Exception as exc:  # noqa: BLE001 - mirror the inline path: fail the sentiment half
            garch_fit = exc
        if isinstance(garch_fit, BaseException):
            sentiment_task = _raise_async(garch_fit)
        else:
            engine.compute_asymmetric_volatility = lambda _returns, _fit=garch_fit: _fit
            sentiment_task = engine.get_live_sentiment(symbol, date, returns)
    else:
        sentiment_task = engine.get_live_sentiment(symbol, date, returns)

    sentiment_result, catalyst_result = await asyncio.gather(
        sentiment_task, catalyst_task, return_exceptions=True
    )

    if isinstance(sentiment_result, BaseException):
        logger.warning("metrics_api: sentiment dynamics failed for %s: %s", symbol, sentiment_result)
        raise HTTPException(status_code=404, detail="Sentiment calculation failed")

    if isinstance(catalyst_result, BaseException):
        logger.warning("metrics_api: news catalyst details failed for %s: %s", symbol, catalyst_result)
        catalyst_result = {"headlines": [], "earnings_catalyst": None, "provider_used": "none"}

    # load_snapshot() is synchronous file I/O + JSON parsing — this is the
    # only async def handler in this file, so it's dispatched via
    # asyncio.to_thread (matching sentiment_task/catalyst_task above) rather
    # than called inline, which would block the shared event loop for every
    # other concurrent request. find_signal() is the established, guarded
    # symbol lookup (case/whitespace-normalized, never raises on a malformed
    # snapshot) — see pilots/symbols.py — and _coerce_float() matches the
    # NaN/inf-safe coercion every other numeric snapshot field goes through.
    snapshot = await asyncio.to_thread(load_snapshot)
    sig = find_signal(snapshot, symbol)
    attention_score = _coerce_float(sig.get("attention_score")) if sig else None
    sector_heat_factor = _coerce_float(sig.get("sector_heat_factor")) if sig else None

    result = {
        "ticker": sentiment_result.ticker,
        "date": sentiment_result.date.isoformat(),
        "sentiment_score": sentiment_result.sentiment_score,
        "sentiment_intensity": sentiment_result.sentiment_intensity,
        "credibility_score": sentiment_result.credibility_score,
        "volatility_persistence": sentiment_result.volatility_persistence,
        "source": sentiment_result.source,
        "headlines": catalyst_result.get("headlines", []),
        "earnings_catalyst": catalyst_result.get("earnings_catalyst"),
        "provider_used": catalyst_result.get("provider_used", "none"),
        "source_breakdown": catalyst_result.get("source_breakdown", {}),
        "raw_sentiment_avg": catalyst_result.get("raw_sentiment_avg"),
        "dampened_sentiment_score": catalyst_result.get("dampened_sentiment_score"),
        "attention_score": attention_score,
        "sector_heat_factor": sector_heat_factor,
    }

    return _clean_nan(result)


@app.get("/metrics/signals/registry", dependencies=[Depends(require_token)])
def get_signal_registry() -> Dict[str, Any]:
    """Registered signal modules and their configured weights.

    ``SignalModule`` exposes only ``.name`` (no ``signal_type``/``description``),
    so we emit the real fields: ``id`` (== name) and its ``SIGNAL_WEIGHTS`` weight.
    """
    registry: List[Dict[str, Any]] = []
    for name, module in global_registry.get_all().items():
        registry.append(
            {
                "id": getattr(module, "name", name),
                "weight": settings.SIGNAL_WEIGHTS.get(name),
                "disabled": name in settings.DISABLED_SIGNAL_MODULES,
            }
        )
    registry.sort(key=lambda r: r["id"])
    return {"registry": registry, "count": len(registry)}


def _resolved_macro() -> MacroEconomicDTO:
    """The macro DTO the advisory layer itself uses when a caller has none:
    the real reading (``build_macro_dto(persist=False)``, briefly cached) or a
    fail-closed ``data_unavailable`` DTO -- never invented RISK-ON values
    (docs/known_issues/advisory_invented_macro_defaults_2026_11.md)."""
    return engine.advisory._resolve_missing_macro_dto()


def _bar_dto(symbol: str, bars: pd.DataFrame, price: float) -> MarketBarDTO:
    last = bars.iloc[-1]
    idx = bars.index[-1]
    from datetime import datetime

    bar_date = idx.to_pydatetime() if hasattr(idx, "to_pydatetime") else datetime.now()
    return MarketBarDTO(
        date=bar_date,
        ticker=symbol,
        open_price=float(last.get("Open", price)),
        high_price=float(last.get("High", price)),
        low_price=float(last.get("Low", price)),
        close_price=price,
        volume=int(last.get("Volume", 0)),
    )


def _needs_cycle_context(module: Any) -> bool:
    """True when ``module`` overrides ``SignalModule.pre_compute`` -- i.e. its
    per-ticker ``compute`` reads universe-wide state (cross-sectional ranks,
    multifactor z-scores, sector-quality percentiles, LGBM ranks, the cycle's
    news scores) that only the pipeline's once-per-cycle
    ``run_pre_compute(universe_df, ...)`` fills. A single-symbol view cannot
    supply it honestly (a rank needs the whole universe)."""
    pre = getattr(type(module), "pre_compute", None)
    return pre is not None and pre is not SignalModule.pre_compute


def _benchmark_close_for(
    lookback_days: int, cache: Optional[Dict[int, Any]] = None
) -> Optional[pd.Series]:
    """SPY's sorted closes over ``lookback_days`` (``None`` when unavailable:
    relative strength is then NaN, never 0.0). ``cache`` is request-scoped:
    ``_signal_importance`` passes one dict so a batch of up to
    ``_MAX_IMPORTANCE_SYMBOLS`` symbols fetches SPY once, not once each."""
    from pipeline.advisory_inputs import BENCHMARK_SYMBOL

    if cache is not None and lookback_days in cache:
        return cache[lookback_days]
    close = engine.advisory.benchmark_close_series(
        benchmark_bars=_fetch_bars(BENCHMARK_SYMBOL, lookback_days)
    )
    if cache is not None:
        cache[lookback_days] = close
    return close


def _module_breakdown(
    symbol: str, provider: Any, benchmark_cache: Optional[Dict[int, Any]] = None
) -> Dict[str, Any]:
    """Run the SignalAggregator directly to produce ``final_score`` + per-module
    ``[{name, score, weight, contribution}]``.

    ``Recommendation`` has no ``.score``/``.signals``; the real per-module
    decomposition comes from ``SignalAggregator.aggregate()`` (6-tuple), whose
    ``outputs`` dict carries each module's raw ``.score`` in ``[-1, 1]``.

    Modules that need cycle context (see ``_needs_cycle_context``:
    cross_sectional_momentum, multifactor, news_catalyst,
    sector_quality_rank, lgbm_ranker) never get their ``pre_compute`` run in
    this single-symbol view, so their ``compute`` falls back to a neutral 0.0.
    They are reported as ``score``/``contribution`` ``None`` ("unavailable:
    needs cycle context", shown as a dash in the webapp) -- never a measured
    0 (CONSTRAINT #4). ``final_score`` is the aggregator's sum, in which those
    modules add 0, so it is a partial score that omits them.
    """
    # Same bars window and benchmark as the live-queue advisory path
    # (pipeline.advisory_inputs.advisory_bars_lookback_days / SPY), so ROC_12M
    # and relative strength are measured here as they are there.
    from pipeline.advisory_inputs import BENCHMARK_SYMBOL, advisory_bars_lookback_days

    lookback_days = advisory_bars_lookback_days()
    bars = _fetch_bars(symbol, lookback_days)
    if bars is None:
        return {"final_score": None, "modules": []}
    current_price = _current_price(symbol, bars)
    if not math.isfinite(current_price):
        return {"final_score": None, "modules": []}
    try:
        bar_dto = _bar_dto(symbol, bars, current_price)
        # Checked on the raw bar: MarketBarDTO's clamp turns a blank High/Low into a NaN
        # close, and a blank Open into the High.
        newest = bars.iloc[-1]
        if any(_usable_price(newest.get(c, current_price)) is None for c in ("Open", "High", "Low")):
            raise ValueError("newest bar has a missing price")
    except (TypeError, ValueError, OverflowError) as exc:
        # A blank newest bar is kept in the store on purpose: no data, not a score.
        logger.warning("metrics_api: newest bar unusable for %s: %s", symbol, exc)
        return {"final_score": None, "modules": []}

    # None -> relative strength unmeasured (NaN), never 0.0. Measured by the
    # advisory path's own helper (same "RS vs SPY" as passing SPY's bars to
    # calculate_technical_metrics, without recomputing SPY's indicator set).
    benchmark_close = (
        _benchmark_close_for(lookback_days, benchmark_cache)
        if symbol != BENCHMARK_SYMBOL
        else None
    )
    tech: Dict[str, Any] = {}
    try:
        tech = engine.advisory.technical_metrics_vs_benchmark(
            ProcessingEngine(), symbol, bars, benchmark_close
        )
    except Exception as exc:
        logger.warning("metrics_api: technicals for signals failed for %s: %s", symbol, exc)

    fund_raw = provider.get_fundamentals(symbol) or {}
    fund_dto = FundamentalDataDTO.from_raw_dict(symbol, fund_raw)
    macro_dto = _resolved_macro()

    # The row StrategyEngine.evaluate_security scores, built by the same
    # builder (StrategyEngine.build_signal_row) from the same technical-input
    # mapping the advisory path uses (engine.advisory.security_inputs_from_technicals:
    # Symbol present, Aroon Up as trend strength / NaN without technicals,
    # Edge Ratio NaN, ROC_12M NaN under 254 bars). forecast_price/garch_vol
    # are unavailable in this lightweight view: 0.0 (the advisory path's
    # "no forecast" value) and NaN.
    row = StrategyEngine.build_signal_row(
        bar_dto,
        fund_dto,
        forecast_price=0.0,
        garch_vol=float("nan"),
        **engine.advisory.security_inputs_from_technicals(tech, n_bars=len(bars)),
    )
    context = SignalContext(bar=bar_dto, fundamentals=fund_dto, macro=macro_dto)
    try:
        final_score_raw, _, _, _, outputs, _ = SignalAggregator(global_registry).aggregate(
            row, context
        )
    except Exception as exc:
        logger.warning("metrics_api: aggregate failed for %s: %s", symbol, exc)
        return {"final_score": None, "modules": []}

    registered = global_registry.get_all()
    modules: List[Dict[str, Any]] = []
    for name, out in outputs.items():
        weight = settings.SIGNAL_WEIGHTS.get(name, 0.0)
        score = getattr(out, "score", None) if out is not None else None
        module = registered.get(name)
        if module is not None and _needs_cycle_context(module):
            # Unavailable (needs cycle context): its 0.0 here is the
            # no-precomputed-rank fallback, not a measurement.
            score = None
            contribution = None
        elif score is None or (isinstance(score, float) and math.isnan(score)):
            score = None
            contribution = None
        else:
            score = float(score)
            contribution = score * float(weight)
        modules.append(
            {"name": name, "score": score, "weight": float(weight), "contribution": contribution}
        )
    modules.sort(key=lambda m: m["name"])
    return {"final_score": round(float(final_score_raw)), "modules": modules}


# Each symbol in the request is a real per-symbol compute (a HistoricalStore
# bars read plus a live quote call via _current_price) -- this bounds one
# request's cost against an unbounded universe rather than a persisted read.
_MAX_IMPORTANCE_SYMBOLS = 25


def _signal_importance(symbols: List[str]) -> Dict[str, Any]:
    """Universe-wide signal-module driver weights.

    NOT SHAP / feature importance. This is mean(|score * weight|) across the
    requested symbols, using the same settings.SIGNAL_WEIGHTS-based
    contribution ``_module_breakdown`` already computes per-symbol -- a
    linear, configured-weight decomposition, not a Shapley value (no
    interaction effects, no marginal contribution measured). See the
    webapp's "signal driver weight" glossary entry for the reader-facing
    version of this same disclaimer.

    A module whose score is None for a given symbol (didn't run this cycle,
    or the symbol lacks the inputs it needs) is EXCLUDED from that module's
    mean entirely -- never counted as a 0 contribution. Otherwise a module
    that's simply unavailable for most of the universe would read as
    "unimportant" rather than "usually doesn't run" (CONSTRAINT #4).

    Symbols are deduplicated (case-insensitive) and capped at
    ``_MAX_IMPORTANCE_SYMBOLS``; a single symbol's compute failure is
    logged and skipped rather than aborting the whole request (CONSTRAINT
    #6, matches the per-ticker try/except convention used throughout the
    engines).

    Returns ``{"rows": [{"name", "mean_abs_contribution", "n_symbols_scored"}],
    "n_symbols_requested": int, "n_symbols_scored": int}``. Every registered
    module appears in ``rows`` even if it scored zero symbols in this batch
    (``mean_abs_contribution: None``, ``n_symbols_scored: 0``) -- an honest
    "no data" row, not a silently missing one. Rows are sorted by
    ``mean_abs_contribution`` descending (null last).
    """
    seen: List[str] = []
    for s in symbols:
        su = s.strip().upper()
        if su and su not in seen:
            seen.append(su)
    capped = seen[:_MAX_IMPORTANCE_SYMBOLS]

    provider = get_provider()
    # One SPY fetch for the whole batch (request-scoped, never module-global).
    benchmark_cache: Dict[int, Any] = {}
    sums: Dict[str, float] = {}
    counts: Dict[str, int] = {}
    n_symbols_scored = 0
    for sym in capped:
        try:
            breakdown = _module_breakdown(sym, provider, benchmark_cache)
        except Exception as exc:  # noqa: BLE001 — one bad symbol never aborts the batch
            logger.warning("metrics_api: signal importance failed for %s: %s", sym, exc)
            continue
        modules = breakdown.get("modules") or []
        if any(m.get("contribution") is not None for m in modules):
            n_symbols_scored += 1
        for m in modules:
            contrib = m.get("contribution")
            if contrib is None:
                continue
            name = m["name"]
            sums[name] = sums.get(name, 0.0) + abs(float(contrib))
            counts[name] = counts.get(name, 0) + 1

    # Union with the full registry so a module that scored zero symbols this
    # batch still appears — an honest empty row, not a missing one.
    all_names = set(sums) | {
        getattr(mod, "name", name) for name, mod in global_registry.get_all().items()
    }
    rows: List[Dict[str, Any]] = []
    for name in sorted(all_names):
        n = counts.get(name, 0)
        rows.append(
            {
                "name": name,
                "mean_abs_contribution": (sums[name] / n) if n > 0 else None,
                "n_symbols_scored": n,
            }
        )
    rows.sort(
        key=lambda r: r["mean_abs_contribution"]
        if r["mean_abs_contribution"] is not None
        else float("-inf"),
        reverse=True,
    )

    return {
        "rows": rows,
        "n_symbols_requested": len(capped),
        "n_symbols_scored": n_symbols_scored,
    }


# NOTE: this static-path route MUST be registered BEFORE the parameterized
# `/metrics/signals/{symbol}` route below it — FastAPI/Starlette matches
# routes in REGISTRATION ORDER, and a `{symbol}` path parameter greedily
# matches any single path segment, including the literal string
# "importance". Registered after `{symbol}`, a request to this exact path
# would 200 against get_symbol_signals with symbol="IMPORTANCE" instead of
# ever reaching this handler — caught by test_signal_importance_shape_and_
# sort_order actually exercising the route, not just unit-testing the
# aggregation function in isolation.
@app.get("/metrics/signals/importance", dependencies=[Depends(require_token)])
def get_signal_importance(symbols: str = Query(..., min_length=1)) -> Dict[str, Any]:
    """Universe-wide signal-module driver weights across a caller-supplied,
    comma-separated symbol list (e.g. from ``GET /universe``) -- see
    ``_signal_importance``'s docstring for the full honesty contract and why
    this is NOT SHAP / feature importance."""
    symbol_list = [s for s in symbols.split(",") if s.strip()]
    return _clean_nan(_signal_importance(symbol_list))


@app.get("/metrics/signals/{symbol}", dependencies=[Depends(require_token)])
def get_symbol_signals(symbol: str) -> Dict[str, Any]:
    """Per-symbol signal breakdown.

    ``action`` + ``conviction`` come from the authoritative, dead-letter-safe
    ``engine.advisory.evaluate`` (it never raises). ``final_score`` +
    ``modules`` come from a direct ``SignalAggregator.aggregate`` (see
    ``_module_breakdown``). No Robinhood dependency: ``position``/
    ``snapshot`` are ``None``. ``macro_dto=None`` makes ``evaluate`` build the
    real macro DTO read-only (``build_macro_dto(persist=False)``, briefly
    cached); without FRED it fails closed (RECESSION regime: the action is
    capped at HOLD, never a fresh BUY) instead of the old invented neutral
    defaults. ``final_score``/``modules`` are scored with the same DTO.
    """
    symbol = symbol.upper()
    provider = get_provider()

    action: Optional[str] = None
    conviction: Optional[float] = None
    headline: Optional[str] = None
    evidence_note: Optional[str] = None
    try:
        rec = engine.advisory.evaluate(
            symbol=symbol,
            position=None,
            market=provider,
            snapshot=None,
            macro_dto=None,
            # sw080: an ad-hoc read must not write forecast-ledger rows.
            persist_forecast=False,
        )
        action = rec.action
        conviction = rec.conviction
        # The words to show for the action (shared/advice_label.py); null for a
        # stub/older recommendation that carries none.
        headline = getattr(rec, "headline", None) or None
        evidence_note = getattr(rec, "evidence_note", None) or None
    except Exception as exc:  # advisory.evaluate contractually never raises, but be safe
        logger.warning("metrics_api: advisory evaluate failed for %s: %s", symbol, exc)

    breakdown = _module_breakdown(symbol, provider)

    return _clean_nan(
        {
            "symbol": symbol,
            "action": action,
            "headline": headline,
            "evidence_note": evidence_note,
            "conviction": conviction,
            "final_score": breakdown["final_score"],
            "modules": breakdown["modules"],
        }
    )


@app.get("/metrics/models/comparison", dependencies=[Depends(require_token)])
def get_model_comparison() -> Dict[str, Any]:
    """Comparative multi-model returns history.

    Honesty (CONSTRAINT #4): "SF-GARCH-LSTM" and "Bond-BERT" are not
    deployed, tracked models -- legacy/ml/models/sf_garch_lstm.py and
    ml/models/bond_bert.py are closed-form ridge-regression stand-ins (see
    their module docstrings) with no registry entry and no production
    caller, so there is no real backtested return history to compare them
    against a benchmark with. This previously returned a hardcoded fixed
    curve presented as genuine comparative performance; it now honestly
    reports no data rather than a plausible-looking fabrication.
    """
    return _clean_nan({"data": [], "is_synthetic": True})


