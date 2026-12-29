"""
engine/advisory.py — Per-Symbol Holding-Aware Advisory Engine
==============================================================
Produces a per-symbol BUY / SELL / HOLD recommendation tailored to the
holder's actual cost basis, unrealized P&L, and accumulated dividends.

Design principles
-----------------
* **Integrate, don't reinvent** (CONSTRAINT #7): calls the existing
  StrategyEngine, ForecastingEngine, ProcessingEngine,
  GarchVolatilityEstimator, and sizing.kelly's aggregate Kelly — never re-implements
  their math.
* **Resilience** (CONSTRAINT #6): every module call is wrapped in
  try/except.  Missing outputs lower conviction and/or set
  ``data_quality="PARTIAL"`` rather than crashing.
* **Source separation** (CONSTRAINT #4): ``PortfolioPosition`` /
  ``AccountSnapshot`` (from Robinhood) are the source of truth for
  account state; ``MarketDataProvider`` is the source of truth for
  prices, indicators, and fundamentals.
* **No magic numbers**: every threshold lives in ``CONFIG`` at the top
  of this file with an explanatory comment.
* **Type-annotated public API**: all public functions carry full type
  hints; the module-level logger uses ``logging.getLogger(__name__)``.
"""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Literal, Optional, Tuple

import pandas as pd

from data.market_data import MarketDataError, MarketDataProvider, _usable_price
from data.robinhood_portfolio import AccountSnapshot, PortfolioPosition
from dto_models import FundamentalDataDTO, MacroEconomicDTO, MarketBarDTO
from sizing.kelly import (
    aggregate_kelly_lower_bound,
    aggregate_kelly_memo_key,
    cached_closed_trades,
    cached_cycle_value,
    estimate_win_rate_and_payoff,
    MIN_TRADES_REQUIRED,
    post_cutover_scale_in,
)
from shared.advice_label import (
    EVIDENCE_UNMEASURED,
    HEADLINE_NO_SIZE,
    NO_SIZE_NOTE,
    advice_headline,
    classify_edge,
    evidence_note,
)
from sizing.vol_target import KELLY_CAP_TAG_SUFFIX, cold_start_vol_target_weight

# Advisory's own single-name ceiling (CONFIG["max_single_position_pct"]) is a
# distinct, deliberately-tighter constraint than settings.MAX_POSITION_WEIGHT
# (see CONFIG's "Advisory-layer position size cap" note below) -- kept as its
# own binding-constraint string so the audit trail never conflates the two.
ADVISORY_MAX_POSITION_PCT = "advisory_max_position_pct"

# Module-level imports of the heavy engines so that test monkeypatching via
# mock.patch("engine.advisory.<ClassName>") resolves correctly.  These are
# never instantiated at import time — construction happens lazily inside
# evaluate() wrapped in try/except per CONSTRAINT #6.
from processing_engine import ProcessingEngine
from forecasting_engine import ForecastingEngine
from forecasting.forecast_tracker import ForecastTracker
from volatility.garch import GarchVolatilityEstimator
from strategy_engine import StrategyEngine
from transactions_store import TransactionsStore, _OfflineTransactionsStore
from data.historical_store import HistoricalStore
from settings import settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Lazy module-level engine singletons (PR A / A2 — hot-path performance)
# ---------------------------------------------------------------------------
# evaluate() previously RECONSTRUCTED ProcessingEngine, GarchVolatilityEstimator,
# ForecastingEngine, StrategyEngine, and TransactionsStore on EVERY call — i.e.
# once (or 2-3× for the store) per symbol, per cycle.  TransactionsStore.__init__
# alone runs Base.metadata.create_all + inspect + a conditional ALTER TABLE (real
# DB round-trips), so rebuilding it per symbol was very wasteful.  These getters
# build each engine ONCE per process and reuse it.
#
# Thread-safety (the orchestrator calls evaluate() CONCURRENTLY across symbols):
#   * ProcessingEngine / GarchVolatilityEstimator / ForecastingEngine /
#     StrategyEngine store only immutable config on ``self``; their compute
#     methods (calculate_technical_metrics, estimate_gjr_garch_volatility,
#     generate_forecast, evaluate_security) never mutate instance state, so one
#     shared instance is safe for concurrent READ use.  StrategyEngine's only
#     lazy self-write (the ``transactions_store`` property at strategy_engine.py
#     ~524) is pre-empted because we always inject a store at construction, so
#     it never fires.  GarchVolatilityEstimator (volatility/garch.py) has no
#     __init__ at all — it is fully stateless.
#   * TransactionsStore shares one thread-safe SQLAlchemy engine and opens a
#     FRESH per-call session in every read method (closed_trades_df/
#     open_trades_df/…), so a shared singleton is safe for concurrent reads.
#   * ForecastingEngine's optional ForecastTracker is attached only when
#     settings.FORECAST_SKILL_WEIGHTING_ENABLED is True (default OFF → tracker
#     None → no shared mutable state); when present it too uses per-call DB
#     sessions.  The singleton is keyed on that setting read once at first build.
# Construction is guarded by a lock so concurrent first-callers can't double-build.
#
# Test compatibility: tests monkeypatch ``engine.advisory.<ClassName>`` and expect
# each evaluate() to observe their mock.  Each getter compares the (possibly
# patched) module global against the ORIGINAL class captured at import; when they
# differ the class is patched, so we build a FRESH instance from the mock and never
# cache it — byte-identical to the pre-singleton per-call construction.
_ENGINE_LOCK = threading.Lock()

_ProcessingEngine_orig = ProcessingEngine
_GarchVolatilityEstimator_orig = GarchVolatilityEstimator
_ForecastingEngine_orig = ForecastingEngine
_StrategyEngine_orig = StrategyEngine
_TransactionsStore_orig = TransactionsStore
_HistoricalStore_orig = HistoricalStore

_PROCESSING_ENGINE: Optional[Any] = None
_GARCH_ESTIMATOR: Optional[Any] = None
_FORECASTING_ENGINE: Optional[Any] = None
_STRATEGY_ENGINE: Optional[Any] = None
_TRANSACTIONS_STORE: Optional[Any] = None
_HISTORICAL_STORE: Optional[Any] = None


def _build_forecasting_engine() -> Any:
    """Construct a ForecastingEngine with a ForecastTracker always attached.

    A ForecastTracker is ALWAYS attached (2026-09 fix) so forecast-coverage
    recording (record_forecasts/update_actuals) runs every cycle regardless
    of settings.FORECAST_SKILL_WEIGHTING_ENABLED -- this is what backs
    ForecastTracker.get_covered_symbols() and therefore forecast_available
    telemetry (GET /data/sync-report / data.portfolio_sync.build_sync_report).
    The flag itself continues to gate ONLY the skill-weighted ensemble
    BLENDING read-back (ForecastingEngine.generate_forecast's own internal
    FORECAST_SKILL_WEIGHTING_ENABLED check before calling
    tracker.get_skill_weights) -- when the flag is off, blending is
    byte-identical to before this fix.
    """
    _tracker = ForecastTracker()
    return ForecastingEngine(tracker=_tracker)


def _get_processing_engine() -> Any:
    """Process-wide ProcessingEngine singleton (fresh/uncached when patched)."""
    global _PROCESSING_ENGINE
    if ProcessingEngine is not _ProcessingEngine_orig:
        return ProcessingEngine()  # patched (test) → fresh, uncached
    if _PROCESSING_ENGINE is None:
        with _ENGINE_LOCK:
            if _PROCESSING_ENGINE is None:
                _PROCESSING_ENGINE = ProcessingEngine()
    return _PROCESSING_ENGINE


def _get_garch_estimator() -> Any:
    """Process-wide GarchVolatilityEstimator singleton (fresh/uncached when patched)."""
    global _GARCH_ESTIMATOR
    if GarchVolatilityEstimator is not _GarchVolatilityEstimator_orig:
        return GarchVolatilityEstimator()
    if _GARCH_ESTIMATOR is None:
        with _ENGINE_LOCK:
            if _GARCH_ESTIMATOR is None:
                _GARCH_ESTIMATOR = GarchVolatilityEstimator()
    return _GARCH_ESTIMATOR


def _get_forecasting_engine() -> Any:
    """Process-wide ForecastingEngine singleton (fresh/uncached when patched)."""
    global _FORECASTING_ENGINE
    if ForecastingEngine is not _ForecastingEngine_orig:
        return _build_forecasting_engine()
    if _FORECASTING_ENGINE is None:
        with _ENGINE_LOCK:
            if _FORECASTING_ENGINE is None:
                _FORECASTING_ENGINE = _build_forecasting_engine()
    return _FORECASTING_ENGINE


def _get_transactions_store() -> Any:
    """Process-wide TransactionsStore singleton (fresh/uncached when patched).

    A DB connectivity failure at construction time (e.g. the configured
    Postgres ``DATABASE_URL`` host is unreachable) degrades to
    ``_OfflineTransactionsStore`` — a read-only stub reporting zero closed
    trades — rather than raising and dead-lettering every symbol's advisory
    evaluation for the cycle (CONSTRAINT #6). Logged ONCE and cached so an
    outage doesn't retry the failing host once per ticker in the universe.
    """
    global _TRANSACTIONS_STORE
    if TransactionsStore is not _TransactionsStore_orig:
        return TransactionsStore()
    if _TRANSACTIONS_STORE is None:
        with _ENGINE_LOCK:
            if _TRANSACTIONS_STORE is None:
                try:
                    _TRANSACTIONS_STORE = TransactionsStore()
                except Exception as exc:
                    logger.error(
                        "TransactionsStore unavailable (%s: %s); advisory sizing "
                        "will use the vol-target fallback for the rest of this "
                        "process.", type(exc).__name__, exc,
                    )
                    _TRANSACTIONS_STORE = _OfflineTransactionsStore()
    return _TRANSACTIONS_STORE


def _unavailable_macro_dto() -> MacroEconomicDTO:
    """A macro DTO that claims no reading at all: every value NaN and
    ``data_unavailable=True``, which ``MacroEconomicDTO`` turns into
    ``market_regime == "RECESSION"`` / ``killSwitch`` on (fail closed,
    CONSTRAINT #4/#6). Never a plausible-looking RISK-ON default."""
    nan = float("nan")
    return MacroEconomicDTO(
        yield_curve_10y_2y=nan,
        high_yield_oas=nan,
        inflation_rate=nan,
        nominal_10y=nan,
        vix_value=nan,
        sahm_rule_indicator=nan,
        data_unavailable=True,
    )


# Short-lived, process-wide reuse of the resolved macro DTO. Every read-only
# caller (MCP get_recommendation per queued symbol, the metrics API per
# request/symbol) would otherwise re-run build_macro_dto(persist=False) -- ~10
# FRED series reads plus a cold HMM fit -- for a value that is the same for
# every symbol (BUG_HUNTING_PROCESS 4.E). A measured DTO is reused for
# _MACRO_FALLBACK_TTL_S; an unavailable one only for _MACRO_FALLBACK_UNAVAILABLE_TTL_S
# so a FRED blip clears quickly. The build runs under the lock (single-flight:
# concurrent first callers wait for one build, bounded by the FRED timeouts).
# During a FRED outage that wait can be tens of seconds; for the daemon's
# overlay step (the one in-cycle caller, and only when ctx.macro_dto is unset)
# it is spent inside PIPELINE_STEP_TIMEOUT_SECONDS.
# MacroEconomicDTO is never mutated after construction, so sharing it is safe.
_MACRO_FALLBACK_TTL_S = 300.0
_MACRO_FALLBACK_UNAVAILABLE_TTL_S = 30.0
_MACRO_FALLBACK_LOCK = threading.Lock()
_MACRO_FALLBACK_CACHE: Optional[Tuple[float, MacroEconomicDTO]] = None


def _reset_macro_fallback_cache() -> None:
    """Drop the cached resolved macro DTO (tests)."""
    global _MACRO_FALLBACK_CACHE
    with _MACRO_FALLBACK_LOCK:
        _MACRO_FALLBACK_CACHE = None


def _resolve_missing_macro_dto() -> MacroEconomicDTO:
    """The macro DTO for a caller that passed ``macro_dto=None`` (cached
    briefly; see ``_MACRO_FALLBACK_TTL_S``). Never raises."""
    global _MACRO_FALLBACK_CACHE
    import time  # noqa: PLC0415

    with _MACRO_FALLBACK_LOCK:
        now = time.monotonic()
        hit = _MACRO_FALLBACK_CACHE
        if hit is not None and now < hit[0]:
            return hit[1]
        dto = _build_missing_macro_dto()
        ttl = (
            _MACRO_FALLBACK_UNAVAILABLE_TTL_S if dto.data_unavailable
            else _MACRO_FALLBACK_TTL_S
        )
        _MACRO_FALLBACK_CACHE = (time.monotonic() + ttl, dto)
        return dto


def _build_missing_macro_dto() -> MacroEconomicDTO:
    """Build the macro DTO for a caller that passed ``macro_dto=None``.

    Uses the daemon's own builder, ``pipeline.advisory_inputs.build_macro_dto``,
    read-only (``persist=False``: no ``macro_history`` upsert, no refit of the
    process-wide warm HMM). That builder already returns a ``data_unavailable``
    DTO when FRED is unconfigured or unreachable; if it raises anyway, or
    returns something that is not a DTO, this returns
    ``_unavailable_macro_dto()``. Never raises.

    Before 2026-11-23 a missing DTO was replaced with invented RISK-ON values
    (VIX 18, Sahm 0, ...) and no flag, so a read-only caller could be shown a
    BUY during a real recession with ``data_quality == "OK"``
    (docs/known_issues/advisory_invented_macro_defaults_2026_11.md).
    """
    try:
        from pipeline.advisory_inputs import build_macro_dto  # noqa: PLC0415 -- lazy: heavy

        dto = build_macro_dto(persist=False)
        if isinstance(dto, MacroEconomicDTO):
            return dto
        logger.warning(
            "advisory: build_macro_dto returned %s, not a MacroEconomicDTO; "
            "treating macro as unavailable.", type(dto).__name__,
        )
    except Exception as exc:
        logger.warning(
            "advisory: macro DTO build failed (%s: %s); treating macro as unavailable.",
            type(exc).__name__, exc,
        )
    return _unavailable_macro_dto()


def _get_historical_store() -> Any:
    """Process-wide HistoricalStore singleton (fresh/uncached when patched).

    Mirrors the other engine getters' construction/patchability pattern.
    Used by Steps 1 (bars) and 3 (fundamentals) below to route through
    ``data/historical_store.py`` when ``settings.HISTORICAL_STORE_ENABLED``,
    which already routes through its own HistoricalStore instance against
    the SAME on-disk ``quant_platform.db``.
    """
    global _HISTORICAL_STORE
    if HistoricalStore is not _HistoricalStore_orig:
        return HistoricalStore()  # patched (test) → fresh, uncached
    if _HISTORICAL_STORE is None:
        with _ENGINE_LOCK:
            if _HISTORICAL_STORE is None:
                _HISTORICAL_STORE = HistoricalStore()
    return _HISTORICAL_STORE


def _get_strategy_engine(store: Any) -> Any:
    """Return a StrategyEngine bound to ``store``.

    The process-wide singleton is reused ONLY when ``store`` is the module-level
    TransactionsStore singleton (the normal production path).  A caller-supplied
    custom store (e.g. an in-memory test store passed via ``transactions_store``)
    or a patched StrategyEngine class always yields a FRESH instance, so behavior
    is byte-identical to the pre-singleton per-call construction.
    """
    global _STRATEGY_ENGINE
    if StrategyEngine is not _StrategyEngine_orig:
        return StrategyEngine(transactions_store=store)  # patched (test) → fresh
    if store is _TRANSACTIONS_STORE and store is not None:
        if _STRATEGY_ENGINE is None:
            with _ENGINE_LOCK:
                if _STRATEGY_ENGINE is None:
                    _STRATEGY_ENGINE = StrategyEngine(transactions_store=store)
        return _STRATEGY_ENGINE
    return StrategyEngine(transactions_store=store)


# ---------------------------------------------------------------------------
# CONFIG — single source of truth for ALL advisory thresholds.
# Edit values here; never embed literals in the decision logic below.
# ---------------------------------------------------------------------------
CONFIG: Dict[str, Any] = {
    # ── Score thresholds (mirror StrategyEngine Phase-5 score scale 0-100) ──
    # score ≥ strong_buy_score_threshold → base action = BUY (high conviction)
    "strong_buy_score_threshold": 75,
    # score ∈ [buy_score_threshold, strong_buy_score_threshold) → base = BUY
    "buy_score_threshold": 55,
    # score < sell_score_threshold → base action = SELL
    "sell_score_threshold": 35,

    # ── Holding-aware P&L thresholds ─────────────────────────────────────────
    # Effective unrealized gain percentage (total-return basis, i.e. including
    # dividends already received) above which a "neutral signal + holding" pair
    # is treated as HOLD instead of BUY — don't pile into a winner already captured.
    "unrealized_gain_hold_bias_pct": 10.0,   # percent, e.g. 10.0 = up 10 %

    # Below this loss percentage AND with a bearish 30-day forecast, escalate
    # from HOLD to SELL even when the raw signal is neutral.
    "unrealized_loss_sell_threshold_pct": -10.0,  # percent, e.g. -10.0 = down 10 %

    # ── DIVIDEND HOLD BIAS RULE ────────────────────────────────────────────
    # WHY: A holder accumulating a high forward yield or meaningful cumulative
    # dividends has already reduced their effective cost basis through income.
    # Forcing a sale on a weak-but-non-bearish signal sacrifices that
    # compounding without a structural reason to exit.
    #
    # FIRES when ALL of the following are true:
    #   (a) caller is currently holding (position is not None)
    #   (b) forward dividend_yield ≥ dividend_yield_hold_bias_threshold
    #       OR cumulative dividends_received ≥ dividend_total_received_hold_bias_usd
    #   (c) the base action is BUY or HOLD (i.e. not already in bearish territory)
    #   (d) the raw StrategyEngine score is below buy_score_threshold
    #       (i.e. the signal is not genuinely strong)
    # EFFECT: overrides BUY → HOLD, adds dividend drivers to the rationale.
    "dividend_yield_hold_bias_threshold": 0.04,      # ≥ 4 % forward annual yield
    "dividend_total_received_hold_bias_usd": 50.0,   # ≥ $50 cumulative dividends

    # ── Advisory-layer position size cap ─────────────────────────────────────
    # This advisory cap is deliberately tighter than settings.MAX_POSITION_WEIGHT
    # (1.0 = 100 %) used by the live execution layer; these recommendations are
    # guidance-only and should fit within a diversified single-name ceiling.
    "max_single_position_pct": 0.05,  # 5 % of portfolio per name

    # ── Kelly parameters ─────────────────────────────────────────────────────
    # Should stay in sync with settings.KELLY_FRACTION / KELLY_CAP; duplicated
    # here so CONFIG is self-contained and the advisory layer doesn't silently
    # inherit a live-execution setting change. Drift between these literals
    # and settings.KELLY_FRACTION/KELLY_CAP is caught (not silent) by
    # tests/test_advisory.py::TestConfigCompleteness::test_kelly_config_matches_settings_defaults.
    "kelly_fraction": 0.5,   # half-Kelly
    "kelly_cap": 0.20,       # hard cap before the advisory max_single_position_pct clamp

    # ── Conviction levels ────────────────────────────────────────────────────
    "conviction_strong_buy": 0.85,
    "conviction_buy": 0.70,
    "conviction_hold": 0.55,
    "conviction_sell": 0.65,
    # Elevated conviction used when: holding below effective cost AND forecast is bearish
    "conviction_strong_sell": 0.80,

    # ── Conviction × data-quality coupling (A1) ──────────────────────────────
    # WHY: a recommendation built on degraded data must not carry the same
    # confidence as one built on clean data.  After the action/holding overlay
    # sets the base conviction, it is multiplied by the multiplier matching the
    # final ``data_quality`` label so the number the operator sees actually
    # reflects how much of the signal survived.  OK → ×1.0 (no key needed).
    "conviction_partial_multiplier": 0.6,   # one or more engine stages failed
    "conviction_stale_multiplier": 0.8,     # price quote flagged stale by provider

    # ── Suggested exit fraction (SELL sizing) ────────────────────────────────
    # WHY: a SELL/RISK REDUCE action previously carried no guidance on HOW MUCH
    # of an existing position to reduce — only that you should.  These fractions
    # (of the CURRENT held quantity) are only meaningful when the symbol is
    # actually held; a non-held SELL has nothing to exit (never fabricated).
    "exit_fraction_strong_sell": 1.0,   # Case A loss+bearish escalation -> full exit
    "exit_fraction_normal_sell": 0.5,   # base-signal SELL/RISK REDUCE -> trim half

    # ── Forecast direction thresholds ────────────────────────────────────────
    # If (forecast_30d - current_price) / current_price < bearish threshold, the
    # 30-day forecast is classified "bearish" and increases SELL pressure; above
    # the (symmetric) bullish threshold it CONFIRMS a BUY — raising conviction
    # and preventing the Case-C "already up, hold instead of buy" override from
    # silencing a signal the forecast independently agrees with.
    "bearish_forecast_pct_threshold": -0.03,   # -3 %
    "bullish_forecast_pct_threshold": 0.03,    # +3 %

    # ── Data requirements ────────────────────────────────────────────────────
    # Minimum bars required before running full technical indicators / strategy
    # engine; below this we still return a recommendation but with PARTIAL quality.
    "min_history_bars": 30,

    # ── Macro-triggered advisory gating ──────────────────────────────────────
    # WHY: Systemic macro stress is a separate risk dimension from individual
    # security signals.  When macro conditions deteriorate past these thresholds
    # the advisory layer applies conservative overrides BEFORE the holding-aware
    # overlay runs — holding overlays can still escalate to SELL, but no new BUY
    # signals are issued into a regime-flagged environment.
    #
    # Hard gate (RECESSION or CREDIT EVENT macro regime):
    #   Any raw STRONG BUY / BUY → downgraded to HOLD so the platform never
    #   recommends fresh equity allocations into a systemic crisis.
    #
    # Soft gate (VIX > macro_vix_gate_threshold OR Sahm ≥ macro_sahm_gate_threshold):
    #   Apply a -macro_score_penalty pt penalty to the composite score before
    #   mapping it to a base action.  A score that was marginally bullish may
    #   become neutral or mildly bearish under stress: a STRONG BUY / BUY whose
    #   penalised score falls below buy_score_threshold is re-mapped to HOLD,
    #   below sell_score_threshold to RISK REDUCE (audit f0684, 2026-11-30).
    #   A HOLD / RISK REDUCE is never promoted.
    #
    # Sector veto (Finance / Real Estate under inverted curve or blown spreads):
    #   These sectors face direct structural headwinds from an inverted yield
    #   curve (net-interest-margin compression) or extreme HY OAS (credit market
    #   seizure).  Any BUY signal for a vetoed sector is suppressed to HOLD.
    "macro_vix_gate_threshold": 30.0,        # VIX above this → soft gate fires
    "macro_sahm_gate_threshold": 0.5,        # Sahm Rule at/above this → soft gate fires
    # Block-mode soft-gate penalty. Since 2026-11-23 the live value is
    # _macro_score_penalty(): settings.ADVISORY_MACRO_SCORE_PENALTY (default 10)
    # in HMM_REGIME_GATE_MODE="size_down", this 25 in "block" mode.
    "macro_score_penalty": 25,               # pts subtracted under soft gate ("block" mode)
    # Sectors with structural exposure to yield-curve / credit-spread stress:
    "macro_veto_sectors": [
        "Financials", "Financial Services", "Real Estate",
    ],
    # Yield curve (10y-2y spread) below this → veto macro_veto_sectors from fresh buys.
    "macro_veto_yield_curve_threshold": 0.0,
    # HY OAS above this → veto macro_veto_sectors from fresh buys.
    "macro_veto_oas_threshold": 6.0,

    # ── Verbose-rationale invalidation levels (Task 1.5) ─────────────────────
    # RSI levels used in section [C] to name mean-reversion void conditions.
    # Kept in CONFIG so the invalidation narrative stays consistent with the
    # signal-module parameters that produced the entry signal.
    "rsi_mean_reversion_exit_level": 35,     # RSI(14) above this → oversold bounce gone
    "rsi_2_mean_reversion_exit_level": 35,   # RSI(2) above this → ultra-short bounce gone
}


# ---------------------------------------------------------------------------
# Output dataclass
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Recommendation:
    """Immutable advisory recommendation for a single symbol.

    Attributes
    ----------
    symbol : str
        Uppercase ticker.
    action : Literal["BUY", "SELL", "HOLD"]
        Recommended action.
    strategy : str
        Human-readable description of the primary driver(s).
    conviction : float
        Confidence in the recommendation, in [0.0, 1.0].
    rationale : str
        One-paragraph plain-English explanation citing the top 2-3 drivers.
    suggested_position_pct : float
        Fraction of portfolio to allocate on a BUY; 0.0 for SELL / HOLD.
        Bounded by CONFIG["max_single_position_pct"] and Kelly sizing.
    forecast : float or None
        30-day blended price forecast; None when the forecasting engine
        failed or had insufficient history.
    key_indicators : dict[str, float]
        Subset of computed metrics for display / downstream consumption.
        Uses ``float("nan")`` for unavailable values rather than omitting
        the key, so consumers can always check a fixed set of keys.
    data_quality : Literal["OK", "STALE", "PARTIAL"]
        "OK"      — all sources returned fresh, parseable data.
        "STALE"   — price quote was flagged stale by the provider (yfinance
                    always returns stale; real-time providers only when old).
        "PARTIAL" — one or more modules failed; recommendation is still
                    returned but with reduced conviction.
    synthetic_inputs : bool
        True when OHLCV bar history was unavailable and a flat synthetic bar
        (Open=High=Low=Close=price, Volume=0) was substituted.  In that case the
        technical indicators (RSI, ATR, Aroon, …) are meaningless, so they are
        omitted from ``rationale`` and reported as NaN in ``key_indicators``; the
        flag lets downstream consumers / the GUI badge the recommendation.
    buy_range : str
        Tactical buy-zone price band from ``strategy_engine.apply_tactical_ranges``
        (e.g. ``"Buy Zone: $10.00 - $10.50"``), or ``""`` when the strategy
        engine stage failed this cycle.
    sell_range : str
        Tactical sell-zone / stop price band from
        ``strategy_engine.apply_sell_side_range``, or ``""`` when the strategy
        engine stage failed this cycle.
    suggested_exit_pct : float
        Fraction (0.0-1.0) of the CURRENT HELD QUANTITY recommended for exit on
        a SELL action; 0.0 when the action isn't SELL or the symbol isn't held
        (nothing to exit — never fabricated).  ``exit_fraction_strong_sell``
        (full exit) when Case A's loss+bearish-forecast escalation fired,
        otherwise ``exit_fraction_normal_sell`` (a trim) for a base-signal SELL.
    sector : str
        GICS sector string sourced from the symbol's ``FundamentalDataDTO``;
        ``""`` when fundamentals were unavailable or the DTO carries no sector
        (never fabricated — CONSTRAINT #4).
    sizing_was_capped : bool
        True iff advisory's OWN sizing ceiling bound when computing
        ``suggested_position_pct`` above -- ``CONFIG["kelly_cap"]`` or the
        tighter ``CONFIG["max_single_position_pct"]`` single-name ceiling.
        Deliberately independent of StrategyEngine's guardrail telemetry
        (``key_indicators["kelly_raw_was_capped"]``, informational only) and
        of ``settings.MAX_POSITION_WEIGHT`` -- see CONFIG's "Advisory-layer
        position size cap" note. False when the action isn't BUY (nothing
        was sized) or the sizing call failed.
    sizing_binding_constraint : str or None
        Which constraint bound (``"kelly_cap"``, ``"vol_target_leverage"``,
        or ``"advisory_max_position_pct"``), or ``None`` when nothing bound.
    """

    symbol: str
    action: Literal["BUY", "SELL", "HOLD"]
    strategy: str
    conviction: float
    rationale: str
    suggested_position_pct: float
    forecast: Optional[float]
    key_indicators: Dict[str, float]
    data_quality: Literal["OK", "STALE", "PARTIAL"]
    # Tier 9 — Claude-generated analyst narrative (on-demand only, opt-in via
    # settings.LLM_COMMENTARY_ENABLED).  Carries an :class:`AnalystRationale`
    # ``.model_dump()`` dict on success, ``None`` on any failure — the
    # deterministic ``rationale`` field above is ALWAYS preserved regardless.
    # Typed as ``Dict[str, Any]`` (not the schema model directly) so this file
    # never needs to import ``llm.schemas`` — keeps the SDK reachability
    # surface lazy.  Default ``None`` keeps positional construction stable.
    llm_rationale: Optional[Dict[str, Any]] = None
    # Tier 9 Scope 4 — Opal (OpenAI) grounded research brief (on-demand only,
    # opt-in via settings.OPAL_RESEARCH_ENABLED, independent of
    # LLM_COMMENTARY_ENABLED).  Carries a :class:`llm.schemas.ResearchBrief`
    # ``.model_dump()`` dict on success, ``None`` on any failure or when Opal
    # is disabled.  Same lazy-typing rationale as ``llm_rationale`` above —
    # this file never imports ``llm.schemas`` at module level.  Additive:
    # existing positional ``Recommendation(...)`` constructions elsewhere in
    # the repo are unaffected by this new trailing field.
    research_brief: Optional[Dict[str, Any]] = None
    # A2 — True when technical inputs were computed on a flat synthetic bar
    # because real OHLCV history was missing.  Trailing default keeps existing
    # positional ``Recommendation(...)`` constructions unaffected.
    synthetic_inputs: bool = False
    # GUI Strategy Matrix score-component decomposition (additive, trailing
    # field — same pattern as llm_rationale/research_brief above so existing
    # positional Recommendation(...) constructions are unaffected). Carries
    # StrategyEngine.evaluate_security()'s "Score_Components" dict
    # (module_name -> weighted contribution) for the symbol this cycle, or
    # ``None`` when the strategy engine failed (never fabricated — CONSTRAINT #4).
    score_components: Optional[Dict[str, float]] = None
    # Tactical price bands, already computed by StrategyEngine.evaluate_security()
    # every cycle but previously discarded before reaching the GUI/Sheets row —
    # see CONFIG "buy/sell range wiring" note near the top of this file.
    buy_range: str = ""
    sell_range: str = ""
    # Suggested fraction of the held quantity to exit on a SELL action.
    suggested_exit_pct: float = 0.0
    # GICS sector string from the symbol's FundamentalDataDTO (source of truth
    # for fundamentals — CONSTRAINT #4). ``""`` when fundamentals were
    # unavailable this cycle or the DTO carries no sector — never fabricated.
    # Threaded through to the persisted state snapshot so a downstream
    # sector-allocation view can group holdings without a fresh fetch. Trailing
    # default keeps existing positional ``Recommendation(...)`` constructions
    # unaffected.
    sector: str = ""
    # Guardrail telemetry for THIS advisory recommendation's own sizing path
    # (_compute_kelly_sizing -> suggested_position_pct above) -- deliberately
    # separate from StrategyEngine's Kelly Target guardrail telemetry (which
    # is informational-only here, surfaced via key_indicators["kelly_raw"]
    # and not what this recommendation actually sizes on). True iff advisory's
    # OWN cap (CONFIG["kelly_cap"]=0.20 or the tighter
    # CONFIG["max_single_position_pct"]=0.05 single-name ceiling -- see the
    # "Advisory-layer position size cap" note in CONFIG above) bound. NOT
    # stored in key_indicators: that dict is float-only (every value is passed
    # through math.isnan()), so a string constraint name cannot live there.
    # Trailing default keeps existing positional ``Recommendation(...))``
    # constructions unaffected.
    sizing_was_capped: bool = False
    sizing_binding_constraint: Optional[str] = None
    # Forecasting rebuild F6a: which forecast-driven holding rules changed this
    # recommendation, as stable tags in a fixed order -- ``"case_a_exit"``
    # (loss + bearish 30-day forecast escalated to a full-exit SELL),
    # ``"case_c_hold"`` (a gain + a forecast that is neither bullish nor
    # bearish turned a BUY into a HOLD) and ``"bullish_conviction_boost"``
    # (a bullish forecast raised a surviving BUY's conviction). Until this
    # field the case lived only in the free-text rationale. Purely a record of
    # what already happened: it is set from the same flags the decision used
    # and never feeds back into the decision (tests/test_forecasting_f6a_*
    # pins every other field byte-identical). Empty when no rule fired.
    # Trailing default keeps existing positional constructions unaffected.
    forecast_effects: Tuple[str, ...] = ()
    # Where ``current_price`` came from: "live_quote" (a /quote this call),
    # "bar_close" (the newest stored bar close: the symbol was outside the
    # cycle's live-quote set, or the quote failed) or "unavailable" (no price at
    # all; a fallback HOLD). ``price_as_of`` is the bar's date for "bar_close",
    # else None. No score, conviction or data_quality reads them, but the Robinhood
    # queue places only "live_quote", so the default must not claim it.
    price_source: str = "unavailable"
    price_as_of: Optional[str] = None
    # Advice scorecard (2026-12-29): the words to SHOW for ``action``, and why
    # (shared/advice_label.py). ``action`` itself is untouched and stays the only
    # field any decision reads; these are display/record only. ``evidence_status``
    # is "proven" | "no_edge" | "unmeasured", from the same Kelly lower bound
    # Step 10 sizes with. ``evaluated_price`` is ``current_price`` as this call
    # used it, for the advice log (deliberately NOT named ``current_price``:
    # execution/queue_builder.py::_decision_price would start preferring it).
    headline: str = ""
    evidence_status: Optional[str] = None
    evidence_note: str = ""
    evaluated_price: Optional[float] = None


# Stable tags for Recommendation.forecast_effects (forecasting rebuild F6a).
FORECAST_EFFECT_CASE_A_EXIT = "case_a_exit"
FORECAST_EFFECT_CASE_C_HOLD = "case_c_hold"
FORECAST_EFFECT_BULLISH_BOOST = "bullish_conviction_boost"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

#: The benchmark relative strength is measured against (the pipeline's
#: ``processing_engine.calculate_technical_metrics`` reads ``raw["SPY"]``).
_BENCHMARK_SYMBOL = "SPY"

#: ROC_12M is Close[t-1] / Close[t-253] - 1 (processing_engine.calculate_momentum_metrics),
#: so the last row needs 254 bars. With fewer, calculate_technical_metrics
#: reports a filled 0.0 that is not a measurement.
ROC_12M_MIN_BARS = 254


def _tech_num(tech: Dict[str, Any], key: str, missing: float) -> float:
    """``float(tech[key])``; ``missing`` only when the key is absent/None or
    not numeric. NaN stays NaN, and a real 0.0 stays 0.0 (the old
    ``float(tech.get(key) or default)`` replaced a measured 0.0 too)."""
    value = tech.get(key)
    if value is None:
        return missing
    try:
        return float(value)
    except (TypeError, ValueError):
        return missing


def benchmark_close_series(
    context_extras: Optional[Dict[str, Any]] = None,
    benchmark_bars: Optional[pd.DataFrame] = None,
) -> Optional[pd.Series]:
    """The benchmark's (SPY) sorted ``Close`` series, or ``None``.

    Prefers ``context_extras["benchmark_close"]`` (built once per cycle by
    ``pipeline.advisory_inputs.build_context_extras``), else derives it from
    ``context_extras["benchmark_bars"]`` / ``benchmark_bars`` exactly as
    ``ProcessingEngine.calculate_technical_metrics`` derives ``spy_close``
    (``sort_index()["Close"]``). ``None`` when unavailable -- relative strength
    is then NaN, never 0.0. Never raises."""
    try:
        extras = context_extras or {}
        close = extras.get("benchmark_close")
        if isinstance(close, pd.Series) and not close.empty:
            return close
        bars = benchmark_bars if benchmark_bars is not None else extras.get("benchmark_bars")
        if isinstance(bars, pd.DataFrame) and not bars.empty and "Close" in bars.columns:
            return bars.sort_index()["Close"]
    except Exception as exc:  # noqa: BLE001 -- unmeasured RS, never a crash
        logger.debug("advisory: benchmark close unavailable — %s", exc)
    return None


def prepared_benchmark_for_rs(context_extras: Optional[Dict[str, Any]] = None) -> Any:
    """What ``technical_metrics_vs_benchmark`` should measure against: the
    cycle's ``context_extras["benchmark_prepared"]`` (a
    ``processing_engine.PreparedBenchmark`` built once per cycle by
    ``pipeline.advisory_inputs.build_context_extras``) when present, else the
    raw benchmark close series, else ``None``. ``benchmark_return_over_window``
    returns the same value for either form; the prepared one just skips
    re-normalizing SPY for every symbol. Never raises."""
    try:
        from processing_engine import PreparedBenchmark

        prepared = (context_extras or {}).get("benchmark_prepared")
        if isinstance(prepared, PreparedBenchmark):
            return prepared
    except Exception as exc:  # noqa: BLE001 -- fall back to the raw series
        logger.debug("advisory: prepared benchmark unavailable — %s", exc)
    return benchmark_close_series(context_extras)


def technical_metrics_vs_benchmark(
    pe: Any,
    symbol: str,
    bars_df: pd.DataFrame,
    benchmark_close: Any,
) -> Dict[str, Any]:
    """``pe.calculate_technical_metrics({symbol: bars})[symbol]`` with
    ``"RS vs SPY"`` measured against ``benchmark_close``.

    Numerically identical "RS vs SPY" to passing SPY's bars in the same call
    (the engine's formula: the stock's first-to-last return minus
    ``processing_engine.benchmark_return_over_window`` over the stock's own
    dates), without recomputing SPY's full indicator set once per evaluated
    symbol. The SPY-dependent keys this path never reads stay as the
    single-symbol call reports them: ``RS-MACD`` NaN (unmeasured; the advisory
    passes ``edge_ratio`` NaN regardless) and the per-call ``CoVaR Proxy``
    (the advisory's covar comes from ``context_extras["covar_proxy"]``).

    For the benchmark itself the engine's own self-relative value is kept
    (unchanged behaviour). ``{}`` when the engine produced nothing for the
    symbol. Raises whatever ``calculate_technical_metrics`` raises (callers
    already wrap it)."""
    tech = dict(pe.calculate_technical_metrics({symbol: bars_df.copy()}).get(symbol, {}) or {})
    if not tech or symbol == _BENCHMARK_SYMBOL:
        return tech
    rs = float("nan")
    try:
        from processing_engine import benchmark_return_over_window

        close = bars_df.sort_index()["Close"]
        if len(close) >= 2 and benchmark_close is not None:
            stock_return = (close.iloc[-1] - close.iloc[0]) / close.iloc[0]
            rs = float(stock_return - benchmark_return_over_window(close.index, benchmark_close))
    except Exception as exc:  # noqa: BLE001 -- unmeasured RS, never a crash
        logger.debug("advisory[%s]: relative strength unavailable — %s", symbol, exc)
        rs = float("nan")
    tech["RS vs SPY"] = rs
    return tech


def _scoring_edge_ratio(
    context_extras: Optional[Dict[str, Any]], symbol: str, synthetic_inputs: bool = False
) -> float:
    """The Edge Ratio this symbol scores with on the advisory/live-queue path.

    ``context_extras["edge_ratio_scoring"][symbol]``: mean MFE / mean MAE of
    the symbol's past closed trades, built per cycle by
    ``pipeline.advisory_inputs.build_context_extras`` through the same wrapper
    the paper pipeline's ``StrategyEvalStep`` uses
    (``build_scoring_edge_ratio_map``), so both paths score the same value.
    NaN (never 0.0) when unmeasured, absent, non-finite, or on a synthetic
    bar (the excursion is bar-derived)."""
    nan = float("nan")
    if synthetic_inputs or not isinstance(context_extras, dict):
        return nan
    edge_map = context_extras.get("edge_ratio_scoring")
    if not isinstance(edge_map, dict):
        return nan
    val = _safe_float(edge_map.get(symbol), nan)
    return val if math.isfinite(val) else nan


def security_inputs_from_technicals(tech: Dict[str, Any], *, n_bars: int) -> Dict[str, Any]:
    """Map one symbol's ``ProcessingEngine.calculate_technical_metrics`` dict
    to ``StrategyEngine.evaluate_security``'s technical keyword arguments.

    The single mapping for the advisory (live-queue) path and the
    ``api/metrics_api.py`` per-module breakdown, so the two build the same
    scoring row. ``tech`` is ``{}`` when the symbol had too little history
    (``CONFIG["min_history_bars"]``) or the computation failed.

    * ``trend_strength`` -- Aroon Up, the pipeline's trend-strength input
      (aroon_trend's documented fallback when the oscillator is absent). NaN
      when there are no technicals: aroon_trend then scores 0. It used to be
      ``Aroon Oscillator or 50.0``, which on short history gave a fabricated
      "+10 Bullish (Aroon >= 50)" (scoring-parity reason H).
    * ``edge_ratio`` -- NaN: technicals carry no trade history. ``evaluate()``
      replaces it with the scored past-closed-trades value
      (:func:`_scoring_edge_ratio`, the same map StrategyEvalStep scores with);
      the ``api/metrics_api.py`` breakdown keeps NaN. The RS-MACD slope used
      to be passed here as if it were an Edge Ratio (reason F).
    * ``roc_12m`` -- NaN with fewer than :data:`ROC_12M_MIN_BARS` bars (the
      engine's 0.0 there is a fill, not a measurement).
    * MACD line/signal, ATR, chandelier stops, SMA_200 and ROC_6M/5/20 --
      NaN when absent, exactly as the pipeline's ``_build_scoring_inputs``
      keeps them (``MISSING_SCORING_INPUT`` / ``MISSING_NEUTRAL_INPUT``). They
      used to default to 0.0, which on an empty ``tech`` made the core-input
      coverage floor (``signals.aggregator.core_input_coverage``) count the
      MACD group as measured on the live-queue path only: a short-history
      symbol could score BUY there while the paper pipeline held it at
      "HOLD (insufficient data)"; SMA_200 0.0 also fabricated an uptrend for
      the RSI(2) long. Every consumer already handles NaN (the engine emits
      NaN for these on short history): stops/ATR are used only when ``> 0``,
      macd_momentum and rsi2 treat NaN as "not measured", and a registered
      MetaLabeler trained on one reads NaN as unmeasured (size 0).
    * RSI_2 -- NaN when absent (the pipeline's too): rsi2 scores it 0 as it
      did 50; a measured 0.0 is never replaced by a default.
    """
    nan = float("nan")
    roc_12m = _tech_num(tech, "ROC_12M", nan) if n_bars >= ROC_12M_MIN_BARS else nan
    return {
        "trend_strength": _tech_num(tech, "Aroon Up", nan),
        "atr": _tech_num(tech, "ATR", nan),
        "macd_line": _tech_num(tech, "MACD_Line", nan),
        "macd_signal": _tech_num(tech, "MACD_Signal", nan),
        "aroon_osc": tech.get("Aroon Oscillator"),
        "rsi": tech.get("RSI"),
        "sortino_ratio": tech.get("Sortino Ratio"),
        "max_drawdown": tech.get("Max Drawdown"),
        "relative_strength": tech.get("RS vs SPY"),
        "edge_ratio": nan,
        # Chandelier Exit from processing_engine is the long (bull) exit level.
        "chandelier_long": _tech_num(tech, "Chandelier Exit", nan),
        "chandelier_short": nan,
        "roc_12m": roc_12m,
        "sma_200": _tech_num(tech, "SMA_200", nan),
        "rsi_2": _tech_num(tech, "RSI_2", nan),
        "sma_5": tech.get("SMA_5"),
        "roc_6m": _tech_num(tech, "ROC_6M", nan),
        "vol_20": tech.get("Vol_20"),
        "vol_50": tech.get("Vol_50"),
        "vol_ratio": tech.get("Vol_Ratio"),
        "roc_5": _tech_num(tech, "ROC_5", nan),
        "roc_20": _tech_num(tech, "ROC_20", nan),
    }


def _macro_score_penalty() -> int:
    """Points the macro soft gate subtracts from the score this cycle.

    ``settings.ADVISORY_MACRO_SCORE_PENALTY`` (default 10) in
    HMM_REGIME_GATE_MODE="size_down"; the original ``CONFIG["macro_score_penalty"]``
    (25) in "block" mode, so switching back to block restores the old gate
    exactly. An unreadable setting falls back to the block-mode 25 (the
    stricter value: fail closed).
    """
    block_penalty = int(CONFIG["macro_score_penalty"])
    if getattr(settings, "HMM_REGIME_GATE_MODE", "block") != "size_down":
        return block_penalty
    try:
        value = int(getattr(settings, "ADVISORY_MACRO_SCORE_PENALTY"))
    except (TypeError, ValueError, AttributeError):
        return block_penalty
    return max(0, value)


def _bear_regime_size_factor(macro_dto: Any) -> Tuple[float, Optional[str]]:
    """Size factor for a fresh advisory BUY in a bear (HMM risk-off) regime.

    Returns ``(factor, note)``. Only in HMM_REGIME_GATE_MODE="size_down" and
    only when HMM risk-off exceeds HMM_RISK_OFF_BLOCK_THRESHOLD -- the reading
    the risk gate's hmm_regime check would have blocked on -- is the factor
    below 1: the same multiplier the pipeline sizes with
    (signals/regime_multiplier.py::bear_sizing_multiplier, the one formula).
    A missing/non-finite HMM reading returns (1.0, None): sizing here is
    unchanged and the agentic preflight's REGIME_UNAVAILABLE veto, not this
    function, is what stops that order.
    """
    if getattr(settings, "HMM_REGIME_GATE_MODE", "block") != "size_down":
        return 1.0, None
    try:
        p = float(getattr(macro_dto, "hmm_risk_on_probability", None))
        threshold = float(settings.HMM_RISK_OFF_BLOCK_THRESHOLD)
    except (TypeError, ValueError):
        return 1.0, None
    if not (math.isfinite(p) and math.isfinite(threshold)):
        return 1.0, None
    risk_off = 1.0 - p
    if risk_off <= threshold:
        return 1.0, None
    from signals.regime_multiplier import bear_sizing_multiplier
    factor = bear_sizing_multiplier(p)
    if not math.isfinite(factor):
        return 1.0, None
    note = (
        f"Bear regime (HMM risk-off={risk_off:.2f} > {threshold:.2f}): position "
        f"sized down to x{factor:.2f} of normal."
    )
    return factor, note


def evaluate(
    symbol: str,
    position: Optional[PortfolioPosition],
    market: MarketDataProvider,
    snapshot: Optional[AccountSnapshot],
    macro_dto: Optional[MacroEconomicDTO] = None,
    transactions_store: Optional[Any] = None,
    context_extras: Optional[Dict[str, Any]] = None,
    *,
    processing_engine: Optional[Any] = None,
    garch_estimator: Optional[Any] = None,
    forecasting_engine: Optional[Any] = None,
    strategy_engine: Optional[Any] = None,
    precomputed_garch: Optional[float] = None,
    precomputed_forecast: Optional[float] = None,
    precomputed_forecast_is_fallback: Optional[bool] = None,
    historical_store: Optional[Any] = None,
    persist_forecast: bool = True,
    macro_dto_is_fallback: bool = False,
    live_quote: bool = True,
) -> Recommendation:
    """Produce a holding-aware advisory recommendation for ``symbol``.

    This function orchestrates the full pipeline: market data fetch → technical
    indicators → GARCH vol → forecast → strategy signal → holding-aware overlay
    → Kelly sizing → recommendation assembly.  Every stage is wrapped in
    try/except; a failing stage degrades conviction / data_quality rather than
    raising to the caller.

    Parameters
    ----------
    symbol : str
        Ticker symbol (case-insensitive; normalised to uppercase internally).
    position : PortfolioPosition or None
        Current Robinhood position from ``data.robinhood_portfolio``, or
        ``None`` when the symbol is not held.  This is the **source of truth**
        for cost basis, quantity, and cumulative dividends (never use the
        market provider for these).
    market : MarketDataProvider
        Live market-data provider (``data.market_data.get_provider()``).
        Source of truth for prices, OHLCV bars, and fundamentals.
    snapshot : AccountSnapshot or None
        Full Robinhood account snapshot.  Used for total-equity denominator
        when computing suggested position size.  ``None`` is valid when
        Robinhood credentials are not configured — Kelly sizing still runs
        because it reads ``transactions_store``, not account equity.
    macro_dto : MacroEconomicDTO or None
        Pre-computed macro regime DTO (should carry ``hmm_risk_on_probability``
        when available).  When ``None`` the real DTO is built read-only via
        ``pipeline.advisory_inputs.build_macro_dto(persist=False)``; if macro
        data cannot be measured the DTO is ``data_unavailable`` (fail closed:
        RECESSION regime, no fresh BUY) and ``"macro_unavailable"`` is added
        to the PARTIAL flags. Never invented RISK-ON values.
    transactions_store : TransactionsStore or None
        Optional injected transactions store for Kelly sizing (avoids the live
        DB in tests — pass ``TransactionsStore(db_url="sqlite:///:memory:")``).
    context_extras : dict or None
        Pre-computed universe-wide data from the orchestrator's
        ``global_registry.run_pre_compute()`` pass, keyed by:
          - ``'xsec_percentile_ranks'``: dict[str, float] — Jegadeesh-Titman
            12-1m cross-sectional rank per ticker.
          - ``'multifactor_scores'``: dict[str, dict] — Fama-French factor
            Z-scores per ticker (Value_Z, Quality_Z, LowVol_Z, Size_Z,
            Multifactor_Composite).
        When provided these are injected into the ``SignalContext`` passed to
        ``StrategyEngine.evaluate_security()`` so cross-sectional and
        multifactor signals score correctly instead of falling back to 0
        (their neutral value when the context dicts are empty).
        ``None`` (the default) reproduces pre-wiring behavior exactly.
    processing_engine, garch_estimator, forecasting_engine, strategy_engine :
        Optional pre-built engine instances (keyword-only).  When ``None`` (the
        default) a process-wide lazy singleton is used instead of reconstructing
        the engine per call — see the ``_get_*`` getters at module top.  A caller
        such as the orchestrator's ``EngineContext`` may inject its own warm
        instances here; when provided they are used verbatim.  Backward-compatible
        and byte-identical to per-call construction because every one of these
        engines is stateless-config-only for concurrent reads.
    precomputed_garch, precomputed_forecast : float or None (keyword-only)
        OUTPUT-CHANGING opt-in (see ``settings.ADVISORY_REUSE_PIPELINE_COMPUTE``).
        When a caller (``main_orchestrator.py``, after ``run_pipeline()`` has
        already GARCH-fit and forecast-fit this same ticker once this cycle)
        supplies a real positive value, Step 5 (GJR-GARCH) / Step 6 (the full
        ARIMA/Holt-Winters/Prophet forecast ensemble) is SKIPPED
        entirely and the supplied value is used verbatim instead — eliminating
        the single largest redundant per-cycle CPU cost. A missing, ``None``,
        zero, or non-positive value transparently falls through to the
        original independent fit (CONSTRAINT #6: this can only ever remove a
        redundant fit, never silently substitute a bad one). ``None`` (the
        default for every caller today) reproduces pre-dedup behavior exactly.
    precomputed_forecast_is_fallback : bool or None (keyword-only)
        Companion disclosure flag for ``precomputed_forecast`` — whether the
        orchestrator's own ``ForecastingEngine.generate_forecast()`` call this
        cycle had to fall back to ``current_price`` for every model on that
        horizon (see ``forecasting_engine.py``'s ``Forecast_30_Is_Fallback``
        and ``key_indicators["forecast_is_fallback"]`` below). ``None`` when
        the caller didn't reuse pipeline compute, or genuinely doesn't know
        (e.g. the dashboard column was NaN, not a real bool) — never inferred
        from ``precomputed_forecast``'s own value, since a real fallback price
        is numerically indistinguishable from a real forecast (that's exactly
        the ambiguity this flag exists to resolve).
    persist_forecast : bool (keyword-only)
        ``False`` on a synthetic-data cycle (``pipeline/synthetic_gate.py``;
        ``AdvisoryOverlayStep`` passes it): the fresh forecast in Step 6 is
        computed as usual but writes no forecast-ledger rows or model-cache
        artifacts (``ForecastingEngine.generate_forecast(persist=False)``).
        Default ``True`` keeps every other caller unchanged.
    macro_dto_is_fallback : bool (keyword-only)
        ``True`` when the caller passed a ``macro_dto`` it got from
        ``_resolve_missing_macro_dto()`` (``AdvisoryOverlayStep`` does, once per
        cycle, when its pipeline step left ``ctx.macro_dto`` unset), so a
        ``data_unavailable`` DTO still adds ``"macro_unavailable"``. Default
        ``False``: a caller's own pipeline DTO is not re-flagged.
    live_quote : bool (keyword-only)
        ``False`` skips the ``/quote`` call and prices the symbol from the newest stored
        bar close (``Recommendation.price_source="bar_close"``, ``price_as_of`` = the bar's
        date); with no usable bar close it falls back to the live quote. Used by
        ``AdvisoryOverlayStep`` for symbols outside the cycle's live-quote set
        (``ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY``). Only the price differs: no partial flag
        is added and ``is_stale`` stays False. Default ``True`` = the quote every call took.
    historical_store : HistoricalStore or None (keyword-only)
        Optional pre-built ``data.historical_store.HistoricalStore`` instance,
        analogous to the other engine injection params.  When ``None`` (the
        default) a process-wide lazy singleton is used instead — see
        ``_get_historical_store()`` at module top.  Steps 1 (bars) and 3
        (fundamentals) route through it when ``settings.HISTORICAL_STORE_ENABLED``,
        falling back to the direct ``MarketDataProvider`` call on any
        ``HistoricalStore`` failure (CONSTRAINT #6) or when the flag is
        disabled.  Closes the gap where this per-symbol loop — the platform's
        highest-frequency data-fetch site — bypassed the DB even though
        ``fetch_bars_for_universe``'s bars pre-compute pass had already DB-cached bars for the
        same symbols moments earlier in the same cycle.

    Returns
    -------
    Recommendation
        Frozen dataclass.  Never raises.
    """
    symbol = symbol.upper().strip()
    partial_flags: list[str] = []   # reasons why data_quality might be PARTIAL
    is_stale: bool = False

    # ──────────────────────────────────────────────────────────────────────────
    # Resolve the HistoricalStore ONCE up front (bars/fundamentals reuse).
    # Steps 1 and 3 route through it when enabled, with a per-call fallback to
    # the direct provider call on ANY failure (CONSTRAINT #6). Resolving once
    # (rather than per-step) avoids constructing two singletons/instances per
    # evaluate() call.
    # ──────────────────────────────────────────────────────────────────────────
    _hs: Optional[Any] = None
    if settings.HISTORICAL_STORE_ENABLED:
        try:
            _hs = historical_store if historical_store is not None else _get_historical_store()
        except Exception as exc:
            logger.warning(
                "advisory[%s]: HistoricalStore construction failed — %s; "
                "Steps 1/3 will call the market provider directly.", symbol, exc,
            )
            _hs = None

    # ──────────────────────────────────────────────────────────────────────────
    # Step 1 — Fetch live quote and OHLCV bars
    # ──────────────────────────────────────────────────────────────────────────
    bars_df: Optional[pd.DataFrame] = None
    current_price: float = 0.0

    # Only a price that was actually obtained sets this (or current_price).
    price_source = "unavailable"
    price_as_of: Optional[str] = None

    def _fetch_quote() -> None:
        nonlocal current_price, is_stale, price_source
        try:
            quote = market.get_latest_quote(symbol)
            price = _usable_price(quote.price)
            if price is None:
                raise MarketDataError(f"quote has no usable price ({quote.price!r})")
            # Yahoo's stand-in when it has no last price. It can be a session older than
            # the stored close, so that is used instead (labelled "bar_close").
            if getattr(quote, "from_previous_close", False) is True:
                raise MarketDataError("no live price, only the provider's previous close")
            current_price = price
            is_stale = quote.is_stale
            price_source = "live_quote"
        except Exception as exc:
            logger.warning("advisory[%s]: quote fetch failed — %s", symbol, exc)
            partial_flags.append("quote_unavailable")

    if live_quote:
        _fetch_quote()

    # The pipeline's bars window (pipeline.advisory_inputs.advisory_bars_lookback_days):
    # the same history the paper pipeline computes its technicals on.
    from pipeline.advisory_inputs import advisory_bars_lookback_days

    bars_lookback_days = advisory_bars_lookback_days()
    try:
        # Check if bars can be retrieved from context_extras first to avoid a redundant fetch!
        # Used whole: the pre-fetch already covers the pipeline's window. (It
        # was trimmed to the last 252 rows, which left ROC_12M -- 254 rows --
        # unmeasured and timeseries_momentum at 0 on every live-queue symbol,
        # and measured RS/Sortino/drawdown over a different window than the
        # pipeline: scoring-parity reason G.)
        if context_extras is not None and "bars" in context_extras and symbol in context_extras["bars"]:
            full_bars = context_extras["bars"][symbol]
            if full_bars is not None and not full_bars.empty:
                bars_df = full_bars.copy()

        if bars_df is None or bars_df.empty:
            if _hs is not None:
                try:
                    bars_df = _hs.get_bars(symbol, lookback_days=bars_lookback_days, provider=market)
                    if bars_df is None or bars_df.empty:
                        # HistoricalStore is itself dead-letter safe (CONSTRAINT #6):
                        # a provider-level fetch failure inside it degrades to an
                        # empty DataFrame rather than raising, which would
                        # otherwise be indistinguishable here from "genuinely no
                        # bars available". Re-derive directly from the provider
                        # (unguarded) so a REAL failure still raises and is
                        # correctly flagged "bars_unavailable" below — preserving
                        # the pre-HistoricalStore-wiring data_quality semantics
                        # (PARTIAL only on an actual fetch exception, never on
                        # legitimately-empty data).
                        bars_df = market.get_intraday_bars(symbol, lookback_days=bars_lookback_days)
                except Exception as exc:
                    logger.warning(
                        "advisory[%s]: HistoricalStore bars fetch failed — %s; "
                        "falling back to direct provider.", symbol, exc,
                    )
                    bars_df = market.get_intraday_bars(symbol, lookback_days=bars_lookback_days)
            else:
                bars_df = market.get_intraday_bars(symbol, lookback_days=bars_lookback_days)

        if bars_df is not None and not bars_df.empty and current_price == 0.0:
            # The last bar's close: the quote endpoint failed, or this symbol is
            # outside the cycle's live-quote set (live_quote=False). A close that
            # is not a finite positive number is not a price (never NaN, never 0).
            _close = _latest_bar_close(bars_df)
            if _close is not None:
                current_price, price_as_of = _close
                price_source = "bar_close"
    except Exception as exc:
        logger.warning("advisory[%s]: bars fetch failed — %s", symbol, exc)
        partial_flags.append("bars_unavailable")

    if not live_quote and price_source != "bar_close":
        # Outside the live-quote set but no usable stored close: take the live
        # quote after all (never a missing or fabricated price).
        _fetch_quote()

    if not (math.isfinite(current_price) and current_price > 0.0):
        # Cannot produce any meaningful recommendation without a price.
        logger.error("advisory[%s]: no usable price; returning HOLD/PARTIAL.", symbol)
        return _fallback_hold(symbol, "No usable price data — no usable quote or latest close.")

    # ──────────────────────────────────────────────────────────────────────────
    # Step 2 — Build MarketBarDTO (required by StrategyEngine)
    # ──────────────────────────────────────────────────────────────────────────
    bar_dto: MarketBarDTO
    if bars_df is not None and not bars_df.empty:
        last = bars_df.iloc[-1]
        try:
            bar_idx = bars_df.index[-1]
            bar_date = bar_idx.to_pydatetime() if hasattr(bar_idx, "to_pydatetime") else datetime.now()
            bar_dto = MarketBarDTO(
                date=bar_date,
                ticker=symbol,
                open_price=float(last.get("Open", current_price)),
                high_price=float(last.get("High", current_price)),
                low_price=float(last.get("Low", current_price)),
                close_price=current_price,
                volume=int(last.get("Volume", 0)),
            )
        except Exception as exc:
            logger.warning("advisory[%s]: MarketBarDTO construction failed — %s; using synthetic.", symbol, exc)
            bar_dto = _synthetic_bar_dto(symbol, current_price)
            partial_flags.append("bar_dto_synthetic")
    else:
        bar_dto = _synthetic_bar_dto(symbol, current_price)
        partial_flags.append("bar_dto_synthetic")

    # ──────────────────────────────────────────────────────────────────────────
    # Step 3 — Fetch fundamentals and build FundamentalDataDTO
    # ──────────────────────────────────────────────────────────────────────────
    fund_dto: FundamentalDataDTO

    try:
        if context_extras is not None and "fundamentals" in context_extras and symbol in context_extras["fundamentals"]:
            fund_dto = context_extras["fundamentals"][symbol]
        else:
            raw_fund_info: Dict[str, Any] = {}
            if _hs is not None:
                try:
                    raw_fund_info = _hs.get_fundamentals_raw(
                        symbol,
                        max_age_days=settings.FUNDAMENTALS_REFRESH_DAYS,
                        provider=market,
                    ) or {}
                    if not raw_fund_info:
                        # Same rationale as Step 1: HistoricalStore's own
                        # dead-letter handling swallows a provider-level failure
                        # into {} — indistinguishable here from "genuinely no
                        # fundamentals for this symbol". Re-derive directly
                        # (unguarded) so a REAL failure still raises and is
                        # correctly flagged "fundamentals_unavailable" below.
                        raw_fund_info = market.get_fundamentals(symbol) or {}
                except Exception as exc:
                    logger.warning(
                        "advisory[%s]: HistoricalStore fundamentals fetch failed — %s; "
                        "falling back to direct provider.", symbol, exc,
                    )
                    raw_fund_info = market.get_fundamentals(symbol) or {}
            else:
                raw_fund_info = market.get_fundamentals(symbol) or {}
            fund_dto = FundamentalDataDTO.from_raw_dict(symbol, raw_fund_info)
    except Exception as exc:
        logger.warning("advisory[%s]: fundamentals fetch failed — %s; using defaults.", symbol, exc)
        fund_dto = _default_fund_dto(symbol)
        partial_flags.append("fundamentals_unavailable")

    # ──────────────────────────────────────────────────────────────────────────
    # Step 4 — Technical indicators (ProcessingEngine)
    # ──────────────────────────────────────────────────────────────────────────
    tech: Dict[str, Any] = {}
    has_sufficient_history = (
        bars_df is not None
        and not bars_df.empty
        and len(bars_df) >= CONFIG["min_history_bars"]
    )

    if has_sufficient_history:
        try:
            pe = processing_engine if processing_engine is not None else _get_processing_engine()
            # With the cycle's SPY closes (context_extras["benchmark_close"] /
            # ["benchmark_bars"], from pipeline.advisory_inputs.build_context_extras)
            # relative strength is measured exactly as the pipeline measures it;
            # without them it is NaN (unmeasured), never 0.0 (scoring-parity
            # reason E). SPY is no longer added to this call: that recomputed
            # SPY's whole indicator set once per evaluated symbol only to read
            # its return over the symbol's window (see
            # technical_metrics_vs_benchmark).
            tech = technical_metrics_vs_benchmark(
                pe, symbol, bars_df, prepared_benchmark_for_rs(context_extras),
            )
        except Exception as exc:
            logger.warning("advisory[%s]: technical metrics failed — %s", symbol, exc)
            partial_flags.append("technical_metrics_failed")

    # ──────────────────────────────────────────────────────────────────────────
    # Step 5 — GJR-GARCH volatility (volatility.garch.GarchVolatilityEstimator)
    # OUTPUT-CHANGING opt-in: reuse the orchestrator's already-fit GARCH vol for
    # this ticker (settings.ADVISORY_REUSE_PIPELINE_COMPUTE) instead of a second
    # independent fit. Only trusted when it's a real positive number; otherwise
    # falls straight through to the original fresh-fit path (dead-letter safe).
    # ──────────────────────────────────────────────────────────────────────────
    garch_vol: Optional[float] = None
    # Only a fit against THIS call's bars_df is safe to also reuse as Step 6's
    # forecast sigma below -- a value supplied by the caller via
    # precomputed_garch may have been fit against a different bars window
    # fetched at a different point in the cycle, which is fine for sizing
    # (garch_vol's pre-existing use) but must not silently become this
    # specific bars_df/current_price forecast's confidence band too.
    # fresh_garch_vol/fresh_garch_term_structure carry that provenance
    # directly: they stay None unless set by a successful local fit just
    # below, and are passed to generate_forecast() as-is (no separate flag
    # to keep in sync with them).
    fresh_garch_vol: Optional[float] = None
    fresh_garch_term_structure: Optional[Dict[int, float]] = None
    if precomputed_garch is not None and precomputed_garch > 0:
        garch_vol = float(precomputed_garch)
    elif has_sufficient_history:
        try:
            toe = (
                garch_estimator
                if garch_estimator is not None
                else _get_garch_estimator()
            )
            # ONE fit covers both this step's horizon=1 sizing use (garch_vol,
            # unchanged) and Step 6's per-horizon (10/30/60/90) forecast sigma
            # below -- see estimate_gjr_garch_volatility_term_structure's
            # docstring for why a single horizon=1 point can't supply a
            # genuine multi-day answer on its own.
            garch_term_structure = toe.estimate_gjr_garch_volatility_term_structure(
                bars_df.copy(), horizons=(1, 10, 30, 60, 90)
            )
            garch_vol = garch_term_structure[1]
            fresh_garch_vol = garch_vol
            fresh_garch_term_structure = garch_term_structure
        except Exception as exc:
            logger.warning("advisory[%s]: GARCH vol failed — %s", symbol, exc)
            partial_flags.append("garch_vol_failed")

    # ──────────────────────────────────────────────────────────────────────────
    # Step 6 — Multi-horizon forecast (ForecastingEngine)
    # OUTPUT-CHANGING opt-in: reuse the orchestrator's already-computed 30-day
    # forecast for this ticker (settings.ADVISORY_REUSE_PIPELINE_COMPUTE)
    # instead of re-running the full ARIMA/Holt-Winters/Prophet
    # ensemble a second time this cycle — the single most expensive stage in
    # the pipeline. Only trusted when it's a real positive number; otherwise
    # falls straight through to the original fresh-fit path (dead-letter safe).
    # ──────────────────────────────────────────────────────────────────────────
    forecast_price: Optional[float] = None
    # Disclosure companion for forecast_price (CONSTRAINT #4) -- True when
    # the forecast behind forecast_price is known to be every-model-failed
    # ForecastingEngine._blend_with_skill fallback to current_price rather
    # than a genuine model-derived prediction; False when a real model
    # contributed; None when unknown (fresh fit never ran, or a reused
    # pipeline value arrived with no flag attached). See
    # forecasting_engine.py::generate_forecast's Forecast_{h}_Is_Fallback
    # for why the underlying price itself stays current_price, not NaN.
    forecast_is_fallback: Optional[bool] = None
    # Why it is a fallback, for the rationale's wording only: True when the
    # naive gate admitted no model (Forecast_30_Gated_Naive), None when not
    # known (gate off, or a reused pipeline forecast).
    forecast_gated_naive: Optional[bool] = None
    if precomputed_forecast is not None and precomputed_forecast > 0:
        forecast_price = float(precomputed_forecast)
        forecast_is_fallback = precomputed_forecast_is_fallback
    elif has_sufficient_history:
        try:
            # Opt-in inverse-RMSE skill-weighted blending (default OFF → tracker
            # None → byte-identical static blend) is handled inside the singleton
            # getter / _build_forecasting_engine(). ForecastTracker self-provisions
            # its forecast_errors table in quant_platform.db (its own default path).
            fe = forecasting_engine if forecasting_engine is not None else _get_forecasting_engine()
            # "Div Yield" (same key and units as the daemon's dashboard row)
            # lets Monte Carlo forecast the PRICE rather than the
            # dividend-adjusted total return (forecasting_engine.py,
            # MC_DIVIDEND_DRIFT_ENABLED), so both paths agree.
            fc_row = pd.Series({"sector": fund_dto.sector, "Symbol": symbol,
                                "Div Yield": fund_dto.dividend_yield})
            # A persisted forecast is anchored on the price it was computed from: the bar
            # close for a name outside the live-quote set. The live-quote re-evaluation in
            # pipeline/production_steps.py (br15-001) passes persist_forecast=False on
            # purpose and does not re-persist (operator 2026-12-02, batch review 16 br002:
            # closed by design).
            fc_results = fe.generate_forecast(
                row=fc_row,
                current_price=current_price,
                history_series=bars_df["Close"],
                history_df=bars_df,
                precomputed_garch_annual_vol=fresh_garch_vol,
                precomputed_garch_term_structure=fresh_garch_term_structure,
                persist=persist_forecast,
            )
            raw_f30 = fc_results.get("Forecast_30", 0.0)
            forecast_price = float(raw_f30) if raw_f30 and raw_f30 > 0 else None
            _raw_fallback_flag = fc_results.get("Forecast_30_Is_Fallback")
            forecast_is_fallback = _raw_fallback_flag if isinstance(_raw_fallback_flag, bool) else None
            _raw_gated_flag = fc_results.get("Forecast_30_Gated_Naive")
            forecast_gated_naive = _raw_gated_flag if isinstance(_raw_gated_flag, bool) else None
        except Exception as exc:
            logger.warning("advisory[%s]: forecast failed — %s", symbol, exc)
            partial_flags.append("forecast_failed")

    # ──────────────────────────────────────────────────────────────────────────
    # Step 7 — Macro regime DTO (use provided or construct a safe default)
    # ──────────────────────────────────────────────────────────────────────────
    if macro_dto is None:
        # No caller-supplied DTO (read-only callers: MCP tools, metrics API,
        # llm_commentary). Build the real one; never invent RISK-ON values
        # (CONSTRAINT #4). A DTO that could not be measured is data_unavailable,
        # which forces market_regime=RECESSION (the hard gate below blocks a
        # fresh BUY) and is disclosed as "macro_unavailable" -> PARTIAL
        # (CONSTRAINT #6). A caller-supplied DTO (the daemon's) is used as-is.
        macro_dto = _resolve_missing_macro_dto()
        macro_dto_is_fallback = True
    # The same disclosure when the caller already ran the fallback resolver
    # for us (AdvisoryOverlayStep resolves a missing ctx.macro_dto once per
    # cycle and passes macro_dto_is_fallback=True). A DTO the caller built
    # from its own pipeline step is not re-flagged.
    if macro_dto_is_fallback and macro_dto.data_unavailable:
        partial_flags.append("macro_unavailable")

    # ──────────────────────────────────────────────────────────────────────────
    # Step 8 — StrategyEngine.evaluate_security()
    # ──────────────────────────────────────────────────────────────────────────
    strategy_out: Dict[str, Any] = {}
    raw_signal = "HOLD"
    score: int = 50
    kelly_fraction_raw: float = 0.0

    # Resolve the ONE transactions store used for this call — the caller-supplied
    # store (tests inject an in-memory DB) or the process-wide singleton. This
    # same object is threaded into StrategyEngine, _compute_kelly_sizing, and the
    # verbose-rationale win-rate calc so there is exactly ONE store per process
    # (not one per symbol, and not 2-3 rebuilds per call as before).
    resolved_store = (
        transactions_store if transactions_store is not None else _get_transactions_store()
    )

    try:
        if strategy_engine is not None:
            se = strategy_engine
        else:
            se = _get_strategy_engine(resolved_store)
        strategy_out = se.evaluate_security(
            bar=bar_dto,
            fundamentals=fund_dto,
            macro=macro_dto,
            forecast_price=forecast_price or 0.0,
            # F2: a fallback forecast scores neutral in forecast_alignment.
            forecast_is_fallback=forecast_is_fallback,
            garch_vol=garch_vol,
            # Technical inputs from ProcessingEngine, mapped by the one helper
            # api/metrics_api.py also uses (see security_inputs_from_technicals
            # for each default and why), with the Edge Ratio replaced by the
            # scored value below.
            **{
                **security_inputs_from_technicals(
                    tech, n_bars=0 if bars_df is None else len(bars_df),
                ),
                "edge_ratio": _scoring_edge_ratio(
                    context_extras, symbol, "bar_dto_synthetic" in partial_flags,
                ),
            },
            # Pass every pre-computed universe-wide field (xsec ranks,
            # multifactor, news, ...) so the cross-sectional modules score
            # correctly (not neutral/0) when called per symbol.
            context_extras=context_extras,
        )
        raw_signal = strategy_out.get("Action Signal", "HOLD")
        score = int(strategy_out.get("Score", 50))
        kelly_fraction_raw = float(strategy_out.get("Kelly Target", 0.0))
    except Exception as exc:
        logger.warning("advisory[%s]: strategy engine failed — %s", symbol, exc)
        partial_flags.append("strategy_engine_failed")

    # ──────────────────────────────────────────────────────────────────────────
    # Step 8b — Macro-triggered advisory gating
    # Systemic macro risk gates applied BEFORE the holding-aware overlay so
    # risk-off conditions consistently reduce position signals for all holders.
    # The gates never escalate a signal — they only suppress or penalise.
    # Existing holders may still receive a SELL from the overlay (Case A) even
    # when a macro gate is in place; this function only blocks fresh BUYs.
    # ──────────────────────────────────────────────────────────────────────────
    macro_gate_reason: str = ""
    adjusted_score: int = score  # may be reduced by soft gate below

    if macro_dto.market_regime in ("RECESSION", "CREDIT EVENT"):
        # Hard gate: any fresh BUY recommendation is a systemic-risk signal
        # that the advisory layer refuses to issue during a crisis regime.
        if raw_signal in ("STRONG BUY", "BUY"):
            raw_signal = "HOLD"
            adjusted_score = min(adjusted_score, CONFIG["buy_score_threshold"] - 1)
        macro_gate_reason = (
            f"Macro regime is {macro_dto.market_regime}: systemic risk gate "
            f"halts fresh equity allocations."
        )
        logger.info(
            "advisory[%s]: macro hard gate — regime=%s → signal capped at HOLD",
            symbol, macro_dto.market_regime,
        )
    elif (
        macro_dto.vix > CONFIG["macro_vix_gate_threshold"]
        or macro_dto.sahm_rule_indicator >= CONFIG["macro_sahm_gate_threshold"]
        # Defense-in-depth (CONSTRAINT #4/#6), mirroring the same pattern
        # execution/risk_gate.py::stress_scenario_check applies independently
        # of killSwitch: this branch is currently UNREACHABLE whenever
        # data_unavailable=True, because the hard gate above (checking
        # market_regime, which dto_models.py::_rules_based_regime forces to
        # "RECESSION" the instant data_unavailable is set) always fires
        # first in that state. Kept as an explicit, independent check anyway
        # so a future change to the if/elif coupling above can't silently
        # let a fabricated VIX/Sahm reading (e.g. from
        # data_engine.py::DataEngine's hardcoded emergency fallback) read as
        # real "not stressed" data for this softer gate.
        or macro_dto.data_unavailable
    ):
        # Soft gate: elevated systemic stress → penalty on composite score.
        _penalty = _macro_score_penalty()
        adjusted_score = max(0, adjusted_score - _penalty)
        # Non-finite readings (an unavailable DTO is all-NaN) are left out
        # rather than printed as "VIX=nan".
        _vix_part = (
            f"VIX={macro_dto.vix:.1f}"
            if macro_dto.vix and math.isfinite(macro_dto.vix) else ""
        )
        _sahm_part = (
            f"Sahm={macro_dto.sahm_rule_indicator:.2f}"
            if macro_dto.sahm_rule_indicator
            and math.isfinite(macro_dto.sahm_rule_indicator) else ""
        )
        _stress_desc = ", ".join(x for x in [_vix_part, _sahm_part] if x)
        if macro_dto.data_unavailable:
            _stress_desc = (
                f"{_stress_desc}, macro data unavailable" if _stress_desc
                else "macro data unavailable"
            )
        macro_gate_reason = (
            f"Systemic stress indicators elevated ({_stress_desc}) — "
            f"-{_penalty}pt score penalty applied."
        )
        logger.info(
            "advisory[%s]: macro soft gate — %s, score %d → %d",
            symbol, _stress_desc, score, adjusted_score,
        )
        # Re-map the penalised score onto the action (audit f0684, operator
        # 2026-11-30, "stricter only"). The base action below is derived from
        # raw_signal, so a penalty that only lowered adjusted_score left a
        # STRONG BUY / BUY a sized BUY under VIX/Sahm stress -- on the path that
        # feeds the real-money Robinhood queue. Same score bands as
        # StrategyEngine's Phase-5 mapping (>= buy -> BUY, >= sell -> HOLD,
        # else RISK REDUCE). Only a STRONG BUY / BUY is ever touched: a HOLD or
        # RISK REDUCE is never promoted, and a BUY that clears the buy line
        # after the penalty is kept as it was.
        _demoted_to: Optional[str] = None
        _demote_line: Optional[int] = None
        if raw_signal in ("STRONG BUY", "BUY"):
            if adjusted_score < CONFIG["sell_score_threshold"]:
                _demoted_to, _demote_line = "RISK REDUCE", CONFIG["sell_score_threshold"]
            elif adjusted_score < CONFIG["buy_score_threshold"]:
                _demoted_to, _demote_line = "HOLD", CONFIG["buy_score_threshold"]
        if _demoted_to is not None:
            macro_gate_reason = (
                f"{macro_gate_reason} {raw_signal} demoted to {_demoted_to} "
                f"(penalised score {adjusted_score} < {_demote_line})."
            )
            logger.info(
                "advisory[%s]: macro soft gate demoted %s → %s (score %d)",
                symbol, raw_signal, _demoted_to, adjusted_score,
            )
            raw_signal = _demoted_to

    # Sector-specific veto: Finance / Real Estate when yield curve is inverted
    # or HY credit spreads are at systemic-crisis levels.  These sectors face
    # direct structural headwinds that override individual security signals.
    # MacroEconomicDTO stores init param yield_curve_10y_2y as self.yield_curve
    # and high_yield_oas as self.credit_spread.
    _veto_sectors_lower = {s.lower() for s in CONFIG["macro_veto_sectors"]}
    _sector_lower = (fund_dto.sector or "").lower()
    _yield_inverted = (
        macro_dto.yield_curve < CONFIG["macro_veto_yield_curve_threshold"]
    )
    _spreads_extreme = (
        macro_dto.credit_spread > CONFIG["macro_veto_oas_threshold"]
    )
    if (
        _sector_lower in _veto_sectors_lower
        and (_yield_inverted or _spreads_extreme)
        and raw_signal in ("STRONG BUY", "BUY")
    ):
        raw_signal = "HOLD"
        adjusted_score = min(adjusted_score, CONFIG["buy_score_threshold"] - 1)
        _veto_conditions: list[str] = []
        if _yield_inverted:
            _veto_conditions.append(
                f"yield curve inverted ({macro_dto.yield_curve:.2f})"
            )
        if _spreads_extreme:
            _veto_conditions.append(
                f"HY OAS={macro_dto.credit_spread:.1f}%"
            )
        _veto_reason = (
            f"{fund_dto.sector} sector vetoed: "
            f"{' and '.join(_veto_conditions)} "
            f"create structural headwinds for this sector."
        )
        macro_gate_reason = (
            f"{macro_gate_reason} {_veto_reason}".strip()
            if macro_gate_reason else _veto_reason
        )
        logger.info(
            "advisory[%s]: sector veto — %s under %s",
            symbol, fund_dto.sector, " + ".join(_veto_conditions),
        )

    # ──────────────────────────────────────────────────────────────────────────
    # Step 9 — Holding-aware overlay
    # ──────────────────────────────────────────────────────────────────────────
    is_holding = position is not None and position.quantity > 0
    # None = unknown for a holder whose cost basis is missing (see below):
    # every rule that reads it treats None as "not applicable".
    unrealized_pl_pct: Optional[float] = 0.0
    # None = unknown (an Agentic-account position: the Robinhood MCP does not
    # report per-position dividends; execution/agentic_holdings.py). Unknown
    # means no dividend adjustment of the cost basis and no dividends-received
    # hold bias -- the same decision as $0 -- and the rationale says
    # "unknown" instead of citing a $0 that was never measured (CONSTRAINT #4).
    dividends_received: Optional[float] = 0.0
    dividend_yield = fund_dto.dividend_yield or 0.0

    if is_holding:
        # Total-return cost basis: reduce raw avg cost by dividends-per-share so
        # the P&L reflects the full economic gain (price + income).
        dividends_received = position.dividends_received
        divs_per_share = (
            dividends_received / position.quantity
            if dividends_received is not None and position.quantity > 0
            else 0.0
        )
        # No real cost basis (average_cost <= 0, or dividends that exhaust it)
        # -> the gain/loss is unknown (None), never a P&L against an invented
        # $0.01 basis (avg cost 0 at $100 read as +999,900%, which flipped a
        # BUY to HOLD via case C). Mirrors execution/agentic_holdings.py,
        # which skips a position with cost <= 0.
        try:
            _avg_cost = float(position.average_cost)
        except (TypeError, ValueError):
            _avg_cost = float("nan")
        effective_cost = _avg_cost - divs_per_share
        if (
            math.isfinite(_avg_cost) and _avg_cost > 0
            and math.isfinite(effective_cost) and effective_cost >= 1e-12
        ):
            unrealized_pl_pct = ((current_price - effective_cost) / effective_cost) * 100.0
        else:
            unrealized_pl_pct = None
            logger.warning(
                "advisory[%s]: no usable cost basis (average_cost=%r, dividends/share=%r); "
                "unrealized P&L unknown, gain/loss rules not applied.",
                symbol, position.average_cost, divs_per_share,
            )

    # Classify forecast direction (symmetric — A3)
    is_bearish_forecast = False
    is_bullish_forecast = False
    # A forecast known to be the every-model-failed fallback carries no
    # direction: the scoring already treats it as neutral (forecast_alignment),
    # so it must not drive Case A's full exit or the bullish boost either. It
    # reads as "flat" here (neither flag set). Unknown (None) keeps the old
    # behaviour -- only an explicit True is excluded.
    if (
        forecast_price is not None and forecast_price > 0 and current_price > 0
        and forecast_is_fallback is not True
    ):
        forecast_chg = (forecast_price - current_price) / current_price
        is_bearish_forecast = forecast_chg < CONFIG["bearish_forecast_pct_threshold"]
        is_bullish_forecast = forecast_chg > CONFIG["bullish_forecast_pct_threshold"]

    # Derive flags for holding-aware rules
    _high_yield_holder = is_holding and (
        dividend_yield >= CONFIG["dividend_yield_hold_bias_threshold"]
        or (dividends_received is not None
            and dividends_received >= CONFIG["dividend_total_received_hold_bias_usd"])
    )
    _significant_gain = (
        is_holding and unrealized_pl_pct is not None
        and unrealized_pl_pct >= CONFIG["unrealized_gain_hold_bias_pct"]
    )
    _significant_loss = (
        is_holding and unrealized_pl_pct is not None
        and unrealized_pl_pct <= CONFIG["unrealized_loss_sell_threshold_pct"]
    )

    # Map raw StrategyEngine signal → base action and conviction
    if raw_signal in ("STRONG BUY", "BUY"):
        base_action: Literal["BUY", "SELL", "HOLD"] = "BUY"
        base_conviction = (
            CONFIG["conviction_strong_buy"]
            if raw_signal == "STRONG BUY"
            else CONFIG["conviction_buy"]
        )
    elif raw_signal == "HOLD":
        base_action = "HOLD"
        base_conviction = CONFIG["conviction_hold"]
    else:  # "RISK REDUCE" or any unknown signal → SELL
        base_action = "SELL"
        base_conviction = CONFIG["conviction_sell"]

    final_action = base_action
    final_conviction = base_conviction
    holding_override_reason = ""
    _case_a_fired = False  # loss+bearish-forecast escalation -> full-exit sizing
    _case_c_fired = False  # gain + non-bullish/non-bearish forecast -> BUY held (F6a record only)

    if is_holding:
        # ── CASE A: Below effective cost + bearish forecast → escalate to SELL ──
        # The signal may still be neutral but the position is structurally
        # deteriorating — cut losses when the market agrees with the P&L signal.
        if _significant_loss and is_bearish_forecast:
            if final_action in ("BUY", "HOLD"):
                final_action = "SELL"
            final_conviction = max(final_conviction, CONFIG["conviction_strong_sell"])
            _case_a_fired = True
            holding_override_reason = (
                f"Position is {unrealized_pl_pct:.1f}% below the dividend-adjusted cost "
                f"basis and the 30-day forecast implies further downside. "
                f"Cutting losses is warranted."
            )

        # ── CASE B: DIVIDEND HOLD BIAS RULE ────────────────────────────────────
        # A high-yield / high-income holder on a weak-but-non-bearish signal
        # should retain the position rather than triggering a sale or adding more
        # capital on a sub-threshold signal.
        elif _high_yield_holder and final_action in ("BUY", "HOLD"):
            # If the signal is genuinely strong (adjusted_score ≥ buy_score_threshold),
            # the BUY stands — only suppress on weak/neutral readings.
            # adjusted_score already incorporates any macro score penalty.
            if adjusted_score < CONFIG["buy_score_threshold"]:
                final_action = "HOLD"
                final_conviction = max(final_conviction, CONFIG["conviction_hold"])
                holding_override_reason = (
                    f"Forward dividend yield of {dividend_yield * 100:.1f}% "
                    f"({_dividends_received_text(dividends_received)}) "
                    f"supports retaining this position on a neutral signal. "
                    f"Dividend compounding reduces effective cost basis over time."
                )

        # ── CASE C: Meaningful unrealized gain + FLAT forecast → HOLD ──────────
        # Don't pile into a winner that has already appreciated past the gain
        # threshold — hold existing exposure instead of buying at elevated prices.
        # A3: only override when the forecast is genuinely flat.  A bullish
        # forecast (confirmed continuation) keeps the BUY — the gain-capture
        # heuristic must not silence a signal the forecast independently agrees
        # with.
        elif (
            _significant_gain
            and final_action == "BUY"
            and not is_bearish_forecast
            and not is_bullish_forecast
        ):
            _case_c_fired = True
            final_action = "HOLD"
            final_conviction = max(final_conviction, CONFIG["conviction_hold"])
            holding_override_reason = (
                f"Position is already up {unrealized_pl_pct:.1f}% on a "
                f"dividend-adjusted cost basis. Forecast is flat, not bullish; "
                f"hold existing exposure rather than adding at elevated prices."
            )

    # A3 — Bullish-forecast confirmation of a surviving BUY.  Mirror image of
    # Case A (loss + bearish → conviction_strong_sell): when the action is still
    # BUY and the independent 30-day forecast confirms upside, raise conviction
    # to the strong-buy level.
    _bullish_boost_fired = False  # F6a record only; never read by the decision
    if final_action == "BUY" and is_bullish_forecast:
        _bullish_boost_fired = final_conviction < CONFIG["conviction_strong_buy"]
        final_conviction = max(final_conviction, CONFIG["conviction_strong_buy"])

    # ──────────────────────────────────────────────────────────────────────────
    # Suggested exit sizing (SELL only) — how much of the HELD quantity to exit.
    # Meaningless (and left at 0.0) unless the symbol is both a SELL and held;
    # there is nothing to reduce in a non-held SELL (never fabricated).
    # ──────────────────────────────────────────────────────────────────────────
    suggested_exit_pct: float = 0.0
    if final_action == "SELL" and is_holding:
        suggested_exit_pct = (
            CONFIG["exit_fraction_strong_sell"] if _case_a_fired
            else CONFIG["exit_fraction_normal_sell"]
        )

    # ──────────────────────────────────────────────────────────────────────────
    # Step 10 — Kelly-based position sizing (BUY only)
    # ──────────────────────────────────────────────────────────────────────────
    suggested_position_pct: float = 0.0
    sizing_was_capped: bool = False
    sizing_binding_constraint: Optional[str] = None
    advisory_size_pre_regime: float = float("nan")
    advisory_sizing_unmeasured: float = 0.0
    # Read once: the BUY size here and the headline below use the same answer.
    _edge = _read_edge(resolved_store)
    if final_action == "BUY":
        advisory_size_pre_regime, sizing_was_capped, sizing_binding_constraint = (
            _compute_kelly_sizing_detailed(
                garch_vol=garch_vol,
                transactions_store=resolved_store,
                max_pct=CONFIG["max_single_position_pct"],
                edge=_edge,
            )
        )
        # Compose through the paper pipeline's own sizing pipeline
        # (sizing/position_sizer.py::size_position): pre-regime weight x HMM
        # regime multiplier x meta-label composite, re-clamped to advisory's
        # tighter single-name cap. Both multipliers come from the
        # StrategyEngine.evaluate_security() call above, on this same
        # macro_dto -- the exact factors the paper pipeline applies. An
        # unmeasured one (None/NaN, or strategy_out empty because the engine
        # failed) sizes the new entry at 0: a missing risk opinion is not a
        # "yes" (CONSTRAINT #4/#6). Operator sign-off 2026-11-25
        # (docs/known_issues/advisory_invented_macro_defaults_2026_11.md item 4);
        # before, this real-money path skipped both multipliers.
        from sizing.position_sizer import size_position
        _decision = size_position(
            advisory_size_pre_regime,
            regime_multiplier=strategy_out.get("Regime_Multiplier"),
            meta_label_composite=strategy_out.get("Meta_Label_Composite"),
            max_position_weight=CONFIG["max_single_position_pct"],
        )
        suggested_position_pct = _decision.final_weight
        _sizing_note: Optional[str] = None
        if _decision.unmeasured_inputs:
            advisory_sizing_unmeasured = 1.0
            _sizing_note = (
                "Not sized: " + " and ".join(_decision.unmeasured_inputs)
                + " unmeasured this cycle; a missing risk opinion is not a yes "
                "(new entry sized at 0)."
            )
        else:
            # The bear-regime size-down (operator, 2026-11-23) is now inside the
            # regime multiplier (signals/regime_multiplier.py::bear_sizing_multiplier,
            # the one formula), so it is NOT multiplied in a second time here;
            # _bear_regime_size_factor only supplies its explanatory note.
            _bear_factor, _sizing_note = _bear_regime_size_factor(macro_dto)
        if _sizing_note is not None:
            macro_gate_reason = (
                f"{macro_gate_reason} {_sizing_note}".strip()
                if macro_gate_reason else _sizing_note
            )

    # ──────────────────────────────────────────────────────────────────────────
    # Step 10b — Task 1.5: verbose-rationale pre-computation
    # Runs only when RATIONALE_VERBOSITY=verbose; a single attribute read on
    # the standard path makes the overhead immeasurable.
    # All data gathered here is passed into _build_rationale() so that function
    # remains a pure string-builder with no I/O of its own.
    # ──────────────────────────────────────────────────────────────────────────
    _verbose_win_rate: Optional[tuple] = None   # (p, b, n_trades)
    _verbose_module_docs: Dict[str, str] = {}

    if settings.RATIONALE_VERBOSITY == "verbose":
        # Win-rate calibration — reuses the transactions_store already bound
        # by _compute_kelly_sizing; pre-computing here so _build_rationale is I/O-free.
        try:
            _ts_v = resolved_store
            _since_v = str(settings.KELLY_SAMPLE_START_DATE or "").strip() or None

            def _verbose_estimate() -> tuple:
                _cdf = cached_closed_trades(_ts_v)  # one read per cycle store
                # The same sample production Kelly sizes from: model trades only,
                # entered on or after KELLY_SAMPLE_START_DATE.
                from execution.model_trade_policy import filter_model_trades
                _cdf = filter_model_trades(
                    _cdf, strategy_col="strategy", since=_since_v,
                )
                return estimate_win_rate_and_payoff(_cdf, lookback_trades=100)

            # Identical for every symbol in a cycle: computed once per sizing cycle.
            _vp, _vb, _vn = cached_cycle_value(
                _ts_v, ("verbose_win_rate", _since_v, 100), _verbose_estimate,
            )
            if not (math.isnan(_vp) or math.isnan(_vb)):
                _verbose_win_rate = (_vp, _vb, _vn)
        except Exception:
            pass  # CONSTRAINT #6 — calibration failure must never abort the rationale

        # Active signal-module docstrings (lazy import to avoid circular imports)
        try:
            from signals.registry import global_registry as _gr
            for _mn, _mod in _gr.get_all().items():
                if not _mod.is_active_in_regime(macro_dto):
                    continue
                _cdoc = type(_mod).__doc__ or ""
                for _dl in _cdoc.splitlines():
                    _dl = _dl.strip()
                    # Skip empty lines, the boilerplate heading, and separator lines
                    if (
                        _dl
                        and "InvestYo Quant Platform" not in _dl
                        and not set(_dl).issubset(set("=-"))
                    ):
                        _verbose_module_docs[_mn] = _dl
                        break
        except Exception:
            pass  # CONSTRAINT #6 — docstring collection must never crash the pipeline

    # A2 — When OHLCV history was missing, the technical indicators were computed
    # on a flat synthetic bar and carry no information.  Suppress them from the
    # rationale (passing None makes _build_rationale skip each driver) so the
    # explanation never cites an "RSI"/"Aroon" that was fabricated from a
    # single price point.
    synthetic_inputs = "bar_dto_synthetic" in partial_flags
    _r_rsi = None if synthetic_inputs else tech.get("RSI")
    _r_aroon = None if synthetic_inputs else tech.get("Aroon Oscillator")
    _r_rsi_2 = None if synthetic_inputs else tech.get("RSI_2")
    _r_sma_200 = None if synthetic_inputs else tech.get("SMA_200")

    # ──────────────────────────────────────────────────────────────────────────
    # Step 11 — Plain-English rationale (top 2-3 drivers in standard mode;
    # four annotated verbose sections appended when RATIONALE_VERBOSITY=verbose)
    # ──────────────────────────────────────────────────────────────────────────
    rationale = _build_rationale(
        symbol=symbol,
        action=final_action,
        score=adjusted_score,
        raw_signal=raw_signal,
        macro_regime=macro_dto.market_regime,
        forecast_price=forecast_price,
        current_price=current_price,
        unrealized_pl_pct=unrealized_pl_pct,
        dividend_yield=dividend_yield,
        dividends_received=dividends_received,
        is_holding=is_holding,
        holding_override_reason=holding_override_reason,
        rsi=_r_rsi,
        aroon_osc=_r_aroon,
        garch_vol=garch_vol,
        macro_gate_reason=macro_gate_reason,
        # ── Task 1.5 verbose-rationale additions ────────────────────────────
        hmm_risk_on_probability=macro_dto.hmm_risk_on_probability,
        vix_value=macro_dto.vix,
        sahm_rule_indicator=macro_dto.sahm_rule_indicator,
        yield_curve=macro_dto.yield_curve,
        macro_data_unavailable=bool(macro_dto.data_unavailable),
        win_rate_data=_verbose_win_rate,
        active_module_docs=_verbose_module_docs,
        strategy_explainer_notes=strategy_out.get("Strategy Explainer Notes", ""),
        rsi_2=_r_rsi_2,
        sma_200=_r_sma_200,
        sector=fund_dto.sector or "",
        forecast_is_fallback=forecast_is_fallback,
        forecast_gated_naive=forecast_gated_naive,
    )

    # ──────────────────────────────────────────────────────────────────────────
    # Step 12 — key_indicators dict
    # ──────────────────────────────────────────────────────────────────────────
    nan = float("nan")
    forecast_30d_pct = nan
    if forecast_price is not None and current_price > 0:
        forecast_30d_pct = (forecast_price - current_price) / current_price

    # Fama-French multifactor Z-scores for this symbol, pre-computed universe-wide
    # by main._build_context_extras()/signals.multifactor.py's pre_compute() hook
    # and threaded straight through as context_extras (see Step 8 above). Empty
    # dict (never fabricated) when context_extras is None, pre-compute failed, or
    # this symbol was microcap-excluded — the .get(...) chain below then yields
    # NaN for every key, exactly like every other unavailable indicator here.
    _mf_scores: Dict[str, Any] = (context_extras or {}).get("multifactor_scores", {}).get(symbol, {})

    # Additional universe-wide values pre-computed once per cycle by
    # main._build_context_extras() and threaded through context_extras (same pipe
    # as _mf_scores above). Each degrades to NaN (never a fabricated 0.0 —
    # CONSTRAINT #4) when the value is unavailable for this symbol/cycle: the raw
    # 12-1m return, the cross-sectional momentum percentile rank (already passed in
    # for scoring), per-symbol news sentiment, the portfolio-wide CoVaR proxy, and
    # the per-symbol post-trade excursion (MFE/MAE/Edge Ratio). This closes the
    # advisory-vs-rich snapshot-writer gap that left these null on the advisory path.
    _ce: Dict[str, Any] = context_extras or {}
    _xsec_12_1m_map: Dict[str, Any] = _ce.get("xsec_12_1m") or {}
    _xsec_rank_map: Dict[str, Any] = _ce.get("xsec_percentile_ranks") or {}
    _news_map: Dict[str, Any] = _ce.get("news_sentiment") or {}
    _excursion_sym: Dict[str, Any] = (_ce.get("excursion") or {}).get(symbol, {})

    key_indicators: Dict[str, float] = {
        "score": float(score),
        "rsi": _safe_float(tech.get("RSI"), nan),
        "rsi_2": _safe_float(tech.get("RSI_2"), nan),
        "macd_line": _safe_float(tech.get("MACD_Line"), nan),
        "atr": _safe_float(tech.get("ATR"), nan),
        "aroon_osc": _safe_float(tech.get("Aroon Oscillator"), nan),
        "sortino": _safe_float(tech.get("Sortino Ratio"), nan),
        "max_drawdown": _safe_float(tech.get("Max Drawdown"), nan),
        "rs_vs_spy": _safe_float(tech.get("RS vs SPY"), nan),
        "garch_vol": _safe_float(garch_vol, nan),
        "forecast_30d_pct": forecast_30d_pct,
        # Disclosure flag (CONSTRAINT #4) for forecast_price/forecast_30d_pct
        # above -- encoded 1.0/0.0 (not a bool), same convention as
        # kelly_raw_was_capped below, since every key_indicators value is
        # passed through math.isnan(). NaN (never a fabricated 0.0) when the
        # fallback status genuinely isn't known for this cycle -- see
        # forecast_is_fallback's own docstring a few lines above Step 12.
        "forecast_is_fallback": (
            nan if forecast_is_fallback is None
            else (1.0 if forecast_is_fallback else 0.0)
        ),
        # NaN (not a number that was never measured) when the cost basis is
        # unknown; every key_indicators value goes through math.isnan().
        "unrealized_pl_pct": nan if unrealized_pl_pct is None else unrealized_pl_pct,
        "dividend_yield": dividend_yield,
        # REUSE: surface the liquidity ratio (Agent 2 added dto.current_ratio to
        # FundamentalDataDTO). getattr-guarded so it never raises if the DTO field
        # isn't present yet; NaN when absent (CONSTRAINT #4).
        "current_ratio": _safe_float(getattr(fund_dto, "current_ratio", float("nan")), nan),
        "kelly_raw": kelly_fraction_raw,
        # Informational only -- StrategyEngine's OWN guardrail telemetry for
        # kelly_raw above (NOT this recommendation's actual sizing decision;
        # see Recommendation.sizing_was_capped for that). Encoded as 0.0/1.0
        # (not a bool) because every key_indicators value is passed through
        # math.isnan() below -- a bool survives that (bool is an int subtype)
        # but a string binding-constraint name would raise, so that lives on
        # Recommendation.sizing_binding_constraint instead, not here.
        "kelly_raw_was_capped": 1.0 if strategy_out.get("Sizing_Was_Capped") else 0.0,
        # GUI Strategy Matrix decomposition scalars (additive) — sourced from
        # StrategyEngine.evaluate_security()'s Score_Components/meta-label/
        # regime-multiplier fields (see strategy_engine.py). Scalars only;
        # the per-module Score_Components dict itself is NOT numeric so it
        # cannot live in this flat float dict — it is threaded separately via
        # _write_state_snapshot's "score_components" per-signal key below.
        "meta_label_composite": _safe_float(strategy_out.get("Meta_Label_Composite"), nan),
        "regime_multiplier": _safe_float(strategy_out.get("Regime_Multiplier"), nan),
        "kelly_target_pre_regime": _safe_float(strategy_out.get("Kelly_Target_Pre_Regime"), nan),
        "kelly_target_post_regime": _safe_float(strategy_out.get("Kelly_Target_Post_Regime"), nan),
        # This recommendation's own BUY size before / after the regime x
        # meta-label composition (size_position); NaN when not a BUY.
        "advisory_size_pre_regime": _safe_float(advisory_size_pre_regime, nan),
        "advisory_sizing_unmeasured": advisory_sizing_unmeasured,
        # Fama-French factor Z-scores (signals/multifactor.py) — see _mf_scores
        # above. NaN (never fabricated) when unavailable for this symbol/cycle.
        "value_z": _safe_float(_mf_scores.get("Value_Z"), nan),
        "quality_z": _safe_float(_mf_scores.get("Quality_Z"), nan),
        "lowvol_z": _safe_float(_mf_scores.get("LowVol_Z"), nan),
        "size_z": _safe_float(_mf_scores.get("Size_Z"), nan),
        "multifactor_composite": _safe_float(_mf_scores.get("Multifactor_Composite"), nan),
        # Cross-sectional momentum (signals/cross_sectional_momentum.py) — raw
        # 12-1m return + percentile rank, from context_extras. NaN when this
        # symbol lacked enough history in the pre-compute pass.
        "xsec_12_1m": _safe_float(_xsec_12_1m_map.get(symbol), nan),
        "xsec_momentum_rank": _safe_float(_xsec_rank_map.get(symbol), nan),
        # Per-symbol news sentiment (signals/news_catalyst.py FinBERT). NaN when
        # the module didn't run (news provider not configured) — never fabricated.
        "news_sentiment": _safe_float(_news_map.get(symbol), nan),
        # Portfolio-wide CoVaR tail-dependency proxy (research_engine Topic 30),
        # broadcast to every symbol. NaN when <2 symbols had returns this cycle.
        "covar_proxy": _safe_float(_ce.get("covar_proxy"), nan),
        # Post-trade excursion (evaluation_engine Topic — MFE/MAE and the derived
        # Edge Ratio of the latest closed trade; display only -- Step 8 scores
        # with _scoring_edge_ratio, the multi-trade value the pipeline scores
        # with). NaN when this symbol has no closed trade history.
        "mfe": _safe_float(_excursion_sym.get("MFE"), nan),
        "mae": _safe_float(_excursion_sym.get("MAE"), nan),
        "edge_ratio": _safe_float(_excursion_sym.get("Edge Ratio"), nan),
        # Per-symbol Realized Slippage: the latest closed trade's entry fill against
        # the price its decision used (execution.trade_context.entry_slippage_by_trade),
        # the same value as dashboard_df's 'Realized Slippage' column; NaN when the
        # decision price was not recorded. NOT the portfolio-wide bps scalar from research_engine's
        # calculate_realized_slippage(transactions_df) — that needs a Trans-Code/
        # Amount/Commission transactions sheet neither path actually threads into
        # the dashboard. NaN when this symbol has no closed trade history.
        "realized_slippage": _safe_float(_excursion_sym.get("Realized Slippage"), nan),
    }

    # A2 — bar-derived technicals are meaningless on a synthetic flat bar; report
    # them as NaN rather than a fabricated number so consumers can't be misled.
    if synthetic_inputs:
        for _tk in ("rsi", "rsi_2", "macd_line", "atr", "aroon_osc",
                    "sortino", "max_drawdown", "rs_vs_spy",
                    # excursion is symbol-specific + bar-derived; the universe-wide
                    # xsec/news/covar values stay valid and are deliberately not nulled.
                    "mfe", "mae", "edge_ratio", "realized_slippage"):
            key_indicators[_tk] = nan

    # ──────────────────────────────────────────────────────────────────────────
    # Step 13 — Data quality
    # ──────────────────────────────────────────────────────────────────────────
    data_quality: Literal["OK", "STALE", "PARTIAL"]
    if partial_flags:
        data_quality = "PARTIAL"
    elif is_stale:
        data_quality = "STALE"
    else:
        data_quality = "OK"

    # A1 — decay conviction to match data quality.  The base conviction reflects
    # the action/holding overlay; here we discount it for degraded inputs so the
    # number the operator sees is honest.  OK keeps ×1.0.
    if data_quality == "PARTIAL":
        final_conviction *= CONFIG["conviction_partial_multiplier"]
    elif data_quality == "STALE":
        final_conviction *= CONFIG["conviction_stale_multiplier"]

    strategy_name = _derive_strategy_name(raw_signal, score, macro_dto.market_regime, partial_flags)

    # Display only (shared/advice_label.py): decided after, and read by, no rule above.
    _evidence_status, _evidence_note = _advice_evidence(_edge)
    _headline = advice_headline(final_action, _evidence_status, suggested_position_pct)
    if _headline == HEADLINE_NO_SIZE:
        _evidence_note = NO_SIZE_NOTE

    _score_components_raw = strategy_out.get("Score_Components")
    score_components_out: Optional[Dict[str, float]] = (
        {k: round(float(v), 6) for k, v in _score_components_raw.items()}
        if isinstance(_score_components_raw, dict) and _score_components_raw
        else None
    )

    return Recommendation(
        symbol=symbol,
        action=final_action,
        strategy=strategy_name,
        conviction=round(final_conviction, 4),
        rationale=rationale,
        suggested_position_pct=round(max(0.0, suggested_position_pct), 6),
        forecast=forecast_price,
        key_indicators={k: round(v, 6) if not math.isnan(v) else v for k, v in key_indicators.items()},
        data_quality=data_quality,
        synthetic_inputs=synthetic_inputs,
        score_components=score_components_out,
        buy_range=str(strategy_out.get("buyRange") or ""),
        sell_range=str(strategy_out.get("sellRange") or ""),
        suggested_exit_pct=round(suggested_exit_pct, 4),
        # GICS sector from the fundamentals DTO (source of truth). "" when the
        # fundamentals stage failed or the DTO carries no sector — never
        # fabricated (CONSTRAINT #4). Populated inside the existing try/except
        # dead-letter structure: on any fundamentals failure fund_dto is
        # _default_fund_dto() (FundamentalDataDTO.unavailable, sector="Unknown"),
        # so this read is safe.
        sector=(fund_dto.sector or ""),
        # Guardrail telemetry for THIS recommendation's own sizing path (Step 10
        # above) -- see the Recommendation.sizing_was_capped docstring note.
        sizing_was_capped=sizing_was_capped,
        sizing_binding_constraint=sizing_binding_constraint,
        # Forecasting rebuild F6a: a record of which forecast-driven rule
        # fired above, built from the same flags (decision-neutral).
        price_source=price_source,
        price_as_of=price_as_of,
        headline=_headline,
        evidence_status=_evidence_status,
        evidence_note=_evidence_note,
        evaluated_price=float(current_price),
        forecast_effects=tuple(
            tag for tag, fired in (
                (FORECAST_EFFECT_CASE_A_EXIT, _case_a_fired),
                (FORECAST_EFFECT_CASE_C_HOLD, _case_c_fired),
                (FORECAST_EFFECT_BULLISH_BOOST, _bullish_boost_fired),
            ) if fired
        ),
    )


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _fallback_hold(symbol: str, reason: str) -> Recommendation:
    """Return a safe HOLD/PARTIAL recommendation when the price is unavailable."""
    return Recommendation(
        symbol=symbol,
        action="HOLD",
        strategy="fallback_no_data",
        conviction=0.0,
        rationale=f"Advisory engine could not produce a meaningful recommendation: {reason}",
        suggested_position_pct=0.0,
        forecast=None,
        key_indicators={"score": float("nan")},
        data_quality="PARTIAL",
        price_source="unavailable",
        headline="HOLD",
    )


def _latest_bar_close(bars_df: pd.DataFrame) -> Optional[tuple]:
    """``(close, "YYYY-MM-DD")`` of the newest bar, or None when it is not a finite positive number."""
    try:
        close = float(bars_df["Close"].iloc[-1])
        if not math.isfinite(close) or close <= 0.0:
            return None
        try:
            as_of = str(pd.Timestamp(bars_df.index[-1]).date())
        except Exception:  # noqa: BLE001 -- an unreadable index date is just unlabelled
            as_of = ""
        return close, as_of
    except Exception:  # noqa: BLE001
        return None


def _synthetic_bar_dto(symbol: str, price: float) -> MarketBarDTO:
    """Build a minimal MarketBarDTO when bar history is missing."""
    return MarketBarDTO(
        date=datetime.now(),
        ticker=symbol,
        open_price=price,
        high_price=price,
        low_price=price,
        close_price=price,
        volume=0,
    )


def _default_fund_dto(symbol: str) -> FundamentalDataDTO:
    """The FundamentalDataDTO for a symbol whose fundamentals could not be fetched.

    ``FundamentalDataDTO.unavailable``: every per-share and dividend field is
    "not reported" (NaN), so graham_value and dividend_quality score 0
    ("unavailable") and the dividend yield shows as unknown. Before 2026-11-17
    this built 0.0 EPS / book value / yield / payout plus a made-up 2%
    dividend growth, so a failed fetch scored Graham "-5 No Intrinsic Graham
    Value possible" like a real loss-maker (CONSTRAINT #4). Sector stays
    "Unknown" (no sector rotation adjustment, no sector veto).
    """
    return FundamentalDataDTO.unavailable(symbol, company_name=symbol)


def _aggregate_edge(transactions_store: Any) -> Tuple[float, int, int, str]:
    """``aggregate_kelly_lower_bound`` with this path's own CONFIG fraction/cap,
    memoized once per (store, inputs) inside ``sizing_cycle_cache()``."""
    return cached_cycle_value(
        transactions_store,
        aggregate_kelly_memo_key(fraction=CONFIG["kelly_fraction"], cap=CONFIG["kelly_cap"]),
        lambda: aggregate_kelly_lower_bound(
            cached_closed_trades(transactions_store),
            fraction=CONFIG["kelly_fraction"],
            cap=CONFIG["kelly_cap"],
        ),
    )


def _read_edge(transactions_store: Any) -> Optional[Tuple[float, int, int, str]]:
    """``_aggregate_edge``, or None when the ledger cannot be read. Never raises
    (CONSTRAINT #6). ``evaluate`` reads it once and hands the same answer to the
    BUY size and the headline."""
    try:
        return _aggregate_edge(transactions_store)
    except Exception as exc:  # noqa: BLE001 -- unknown evidence is not proof
        logger.warning("advisory: the measured edge is unavailable -- %s", exc)
        return None


def _advice_evidence(edge: Optional[Tuple[float, int, int, str]]) -> Tuple[str, str]:
    """``(evidence_status, evidence_note)`` for the headline. An unreadable
    ledger (None) is "unmeasured", never "proven"."""
    if edge is None:
        return EVIDENCE_UNMEASURED, evidence_note(EVIDENCE_UNMEASURED)
    lower, n_sample, _n_all, _tag = edge
    status = classify_edge(lower)
    return status, evidence_note(status, n_sample, MIN_TRADES_REQUIRED)


def _compute_kelly_sizing(
    garch_vol: Optional[float],
    transactions_store: Optional[Any],
    max_pct: float,
) -> float:
    """Compute a BUY position size using the canonical fractional-Kelly function.

    Sizes from ``sizing.kelly.aggregate_kelly_lower_bound`` (bootstrap
    5th-percentile Kelly over model trades entered on or after
    ``settings.KELLY_SAMPLE_START_DATE``) and falls back to the
    volatility-target weight when that sample is insufficient (< 30 trades)
    or its payoff ratio is undefined. There is deliberately no floor: a
    measured zero edge sizes 0.0 here (real-money queue). The result is clamped to
    ``[0.0, max_pct]`` at the advisory layer regardless of what the live
    execution layer's MAX_POSITION_WEIGHT permits.

    Parameters
    ----------
    garch_vol : float or None
        Annualized GJR-GARCH realized volatility for the instrument.
        Used by the vol-target fallback.
    transactions_store :
        ``TransactionsStore`` instance or None.  When None a real store
        reading the production DB is used.
    max_pct : float
        Hard ceiling from CONFIG["max_single_position_pct"].
    """
    final_pct, _was_capped, _binding_constraint = _compute_kelly_sizing_detailed(
        garch_vol, transactions_store, max_pct
    )
    return final_pct


def _compute_kelly_sizing_detailed(
    garch_vol: Optional[float],
    transactions_store: Optional[Any],
    max_pct: float,
    edge: Optional[Tuple[float, int, int, str]] = None,
) -> Tuple[float, bool, Optional[str]]:
    """Returns ``(final_pct, was_capped, binding_constraint)`` -- see
    ``_compute_kelly_sizing`` for the position-size contract and parameters.
    ``edge`` is an already-read ``_aggregate_edge`` result; None reads it here.

    ``was_capped`` / ``binding_constraint`` are new guardrail telemetry
    (``Recommendation.sizing_was_capped`` / ``.sizing_binding_constraint``)
    reporting whether advisory's OWN cap bound: either ``CONFIG["kelly_cap"]``
    (the fractional-Kelly formula's own cap) or the tighter
    ``CONFIG["max_single_position_pct"]`` single-name ceiling -- deliberately
    decoupled from ``settings.KELLY_CAP`` / ``settings.MAX_POSITION_WEIGHT``
    (see CONFIG's "Advisory-layer position size cap" note above). The value
    returned here is the PRE-regime weight: since 2026-11-25 ``evaluate()``
    composes it through ``sizing.position_sizer.size_position()`` with the
    StrategyEngine's regime multiplier and meta-label composite (Step 10), so
    the live queue applies the same factors as the paper pipeline. It DOES reuse that module's own
    ``detect_raw_cap_binding()`` / ``clamp_with_binding()`` comparison
    helpers (CONSTRAINT #7 -- integrate, don't reinvent even the cap-
    detection arithmetic a second time) plus its ``KELLY_CAP`` /
    ``VOL_TARGET_LEVERAGE`` constraint-name strings for a consistent
    audit-trail vocabulary across both sizing paths; ``ADVISORY_MAX_POSITION_PCT``
    is advisory-specific since its ceiling is governed by a different,
    tighter setting than StrategyEngine's ``MAX_POSITION_WEIGHT``.
    """
    try:
        if transactions_store is None:
            # Defensive: evaluate() now always passes the resolved singleton, so
            # this branch is effectively dead — kept so a direct caller of this
            # helper still gets the ONE process-wide store, not a fresh build.
            transactions_store = _get_transactions_store()

        # One full-table read per cycle (sizing_cycle_cache), not per symbol;
        # outside a cycle this is a plain read. The read happens inside the
        # memo's compute, so a memo hit costs no table copy (batch review 22
        # br001); a read that raises is never memoized and reaches this
        # function's except, as before.
        # The same helper StrategyEngine's aggregate path calls (CONSTRAINT #7):
        # bootstrap 5th-percentile Kelly over model trades entered on or after
        # KELLY_SAMPLE_START_DATE, with this path's own CONFIG fraction/cap.
        # NO floor here: this path feeds the real-money Robinhood queue, so a
        # measured zero stays zero. (The paper-only probe floor,
        # PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY, lives in main_orchestrator's
        # paper order loop and never reaches this path.)
        # Computed once per (store, inputs) inside sizing_cycle_cache(), not per symbol.
        raw, n_sample, n_all, kelly_tag = (
            edge if edge is not None else _aggregate_edge(transactions_store)
        )
        if not math.isnan(raw):
            return _clamp_and_report(raw, max_pct, path_tag=kelly_tag, kelly_cap=CONFIG["kelly_cap"])

        # Insufficient trade history — fall back to volatility targeting,
        # through the SAME cold-start rule the paper pipeline sizes with
        # (sizing/vol_target.py::cold_start_vol_target_weight, as in
        # StrategyEngine._raw_kelly_or_vol_target_sizing): the vol-target
        # weight is capped at this path's kelly_cap, then ramped by
        # n / MIN_TRADES_REQUIRED. In a true cold start n is every model trade
        # (0 trades -> 0.0); when model history exists but the
        # post-KELLY_SAMPLE_START_DATE sample is short, n is the fresh sample
        # (sizing.kelly.post_cutover_scale_in) -- on real money the date cut
        # must never size LARGER than the measured evidence allowed. Only the
        # advisory constants differ (target_vol 0.10, max_leverage 2.0,
        # CONFIG["kelly_cap"]). Until 2026-11-25 the true cold start used the
        # full vol-target weight with no ramp and no cap (operator sign-off,
        # docs/known_issues/advisory_invented_macro_defaults_2026_11.md item 4).
        if garch_vol is not None and garch_vol > 0.0:
            max_leverage = 2.0
            post = post_cutover_scale_in(n_sample, n_all)
            ramp_n = n_sample if post is not None else n_all
            raw, tag = cold_start_vol_target_weight(
                garch_vol, ramp_n,
                min_trades=MIN_TRADES_REQUIRED, target_vol=0.10,
                max_leverage=max_leverage, kelly_cap=CONFIG["kelly_cap"],
            )
            if post is not None and tag.startswith("vol_target_fallback("):
                capped = KELLY_CAP_TAG_SUFFIX if KELLY_CAP_TAG_SUFFIX in tag else ""
                tag = (f"vol_target_postcut_ramp(scalein={post:.2f},n={n_sample},"
                       f"n_all={n_all}{capped})")
            return _clamp_and_report(
                raw, max_pct, path_tag=tag, kelly_cap=CONFIG["kelly_cap"],
                max_leverage=max_leverage,
            )

    except Exception as exc:
        logger.warning("advisory._compute_kelly_sizing failed — %s; returning 0.0", exc)

    # Cannot size — 0.0 means "recommend BUY but defer to analyst discretion"
    return 0.0, False, None


def _clamp_and_report(
    raw: float,
    max_pct: float,
    *,
    path_tag: str,
    kelly_cap: Optional[float] = None,
    max_leverage: Optional[float] = None,
) -> Tuple[float, bool, Optional[str]]:
    """Shared tail of ``_compute_kelly_sizing_detailed``'s two branches:
    detect the raw formula's own cap, clamp to ``max_pct``, and report
    whichever bound (the clamp wins if both did, matching
    ``size_position()``'s "most recent/most restrictive constraint wins"
    convention) -- entirely via ``sizing.position_sizer``'s reusable helpers.
    """
    from sizing.position_sizer import (
        COLD_START_KELLY_CAP, clamp_with_binding, detect_raw_cap_binding,
    )

    raw_cap_hit = detect_raw_cap_binding(
        path_tag, raw, kelly_cap if kelly_cap is not None else 0.0,
        max_leverage if max_leverage is not None else 0.0,
    )
    final_pct, clamp_hit = clamp_with_binding(raw, max_pct, ADVISORY_MAX_POSITION_PCT)
    binding = clamp_hit or raw_cap_hit
    # The cold-start kelly_cap binds for nearly every name by design: reported
    # as the binding constraint but not a guardrail event, as in size_position().
    return final_pct, binding is not None and binding != COLD_START_KELLY_CAP, binding


def _dividends_received_text(dividends_received: Optional[float]) -> str:
    """``$N cumulative dividends received``, or an honest "unknown" for None."""
    if dividends_received is None:
        return "cumulative dividends received unknown"
    return f"${dividends_received:.0f} cumulative dividends received"


def _stand_in_forecast_text(current_price: float, gated_naive: Optional[bool]) -> str:
    """Rationale wording for a forecast that is only a stand-in
    (``forecast_is_fallback is True``): the number is today's price (or a
    coarse recovery), not a model's view, and ``forecast_alignment`` scores it
    0. Never worded as "0.0% upside", which reads as a prediction
    (CONSTRAINT #4). ``gated_naive`` True names the reason: the naive gate
    admitted no model for this symbol."""
    if gated_naive is True:
        why = "no model has yet proven more accurate than 'price stays flat' for this symbol"
    else:
        why = "every model failed or was held back by the accuracy check"
    return (
        f"no 30-day forecast: {why}, so it adds 0 points to the score "
        f"(current ${current_price:.2f})"
    )


def _build_rationale(
    symbol: str,
    action: str,
    score: int,
    raw_signal: str,
    macro_regime: str,
    forecast_price: Optional[float],
    current_price: float,
    unrealized_pl_pct: Optional[float],
    dividend_yield: float,
    dividends_received: Optional[float],
    is_holding: bool,
    holding_override_reason: str,
    rsi: Optional[float],
    aroon_osc: Optional[float],
    garch_vol: Optional[float],
    macro_gate_reason: str = "",
    # ── Task 1.5 — verbose-mode additions (all optional, safe defaults) ────────
    hmm_risk_on_probability: Optional[float] = None,
    vix_value: float = 18.0,
    sahm_rule_indicator: float = 0.0,
    yield_curve: float = 0.50,
    macro_data_unavailable: bool = False,
    win_rate_data: Optional[tuple] = None,      # (p, b, n_trades) or None
    active_module_docs: Optional[Dict[str, str]] = None,
    strategy_explainer_notes: str = "",         # from StrategyEngine (informational)
    rsi_2: Optional[float] = None,
    sma_200: Optional[float] = None,
    sector: str = "",
    forecast_is_fallback: Optional[bool] = None,
    forecast_gated_naive: Optional[bool] = None,
) -> str:
    """Build a plain-English rationale for the advisory recommendation.

    Standard mode (``RATIONALE_VERBOSITY=standard``, the default):
        One paragraph citing the top 2-3 drivers — composite score,
        30-day forecast direction, and the most decisive holding-aware
        condition (if the symbol is held).

    Verbose mode (``RATIONALE_VERBOSITY=verbose``):
        The standard paragraph PLUS four annotated sections:

        ``[A] Regime context`` — HMM probability and FRED macro snapshot
        so an analyst can immediately understand whether the defensive filters
        are active or bypassed and why.

        ``[B] Historical calibration`` — strategy win-rate and Kelly edge
        estimate derived from closed trades in ``TransactionsStore``, so
        position-sizing conviction is grounded in a track record rather than
        a single-cycle signal.

        ``[C] Signal invalidation thresholds`` — explicit "flip points" that
        would void the current recommendation: RSI reversal levels, score
        breakdowns, macro gate triggers, and sector-veto conditions.

        ``[D] Indicator theory notes`` — first-line ``__doc__`` of each
        active signal module pulled dynamically via ``signals.registry``,
        providing the theoretical basis of each contributing model.

    When a macro gate overrode the signal, ``macro_gate_reason`` is
    prepended so the operator understands why a bullish individual signal
    resulted in a HOLD before reading anything else.
    """
    # ─────────────────────────────────────────────────────────────────────────
    # STANDARD PARAGRAPH — identical to pre-1.5 behaviour
    # ─────────────────────────────────────────────────────────────────────────
    drivers: list[str] = []

    # Driver 0 — macro gate (prepended when active so it is the first thing
    # the operator reads, not buried after the technical score).
    if macro_gate_reason:
        drivers.append(macro_gate_reason)

    # Driver 1 — composite signal score
    score_descriptor = "neutral"
    if score >= CONFIG["strong_buy_score_threshold"]:
        score_descriptor = "strongly bullish"
    elif score >= CONFIG["buy_score_threshold"]:
        score_descriptor = "moderately bullish"
    elif score < CONFIG["sell_score_threshold"]:
        score_descriptor = "bearish"
    drivers.append(
        f"The multi-signal composite score is {score}/100 ({score_descriptor}; "
        f"regime: {macro_regime})"
    )

    # Driver 2 — forecast / momentum. A known stand-in (True only; unknown
    # keeps the old wording) is named as one, never as "0.0% upside".
    if (
        forecast_is_fallback is True
        and forecast_price is not None and forecast_price > 0 and current_price > 0
    ):
        drivers.append(_stand_in_forecast_text(current_price, forecast_gated_naive))
    elif forecast_price is not None and forecast_price > 0 and current_price > 0:
        chg_pct = (forecast_price - current_price) / current_price * 100.0
        direction = "upside" if chg_pct >= 0 else "downside"
        drivers.append(
            f"the 30-day blended forecast implies {abs(chg_pct):.1f}% {direction} "
            f"(target ${forecast_price:.2f} vs current ${current_price:.2f})"
        )
    elif rsi is not None:
        rsi_desc = "overbought" if rsi > 70 else "oversold" if rsi < 30 else "neutral"
        drivers.append(f"RSI({rsi:.0f}) is {rsi_desc}")

    # Driver 3 — holding context or momentum confirmation
    if is_holding:
        if holding_override_reason:
            # The override already contains the key insight — use a condensed form.
            drivers.append(holding_override_reason)
        elif unrealized_pl_pct is None:
            # Unknown cost basis: say so, never cite a percentage.
            drivers.append("unrealised gain/loss unknown (no cost basis on record)")
        elif abs(unrealized_pl_pct) >= 2.0:
            gain_loss = "gain" if unrealized_pl_pct >= 0 else "loss"
            drivers.append(
                f"existing position shows a {abs(unrealized_pl_pct):.1f}% unrealised "
                f"{gain_loss} on a dividend-adjusted cost basis "
                f"({_dividends_received_text(dividends_received)})"
            )
        if dividend_yield >= CONFIG["dividend_yield_hold_bias_threshold"] and not holding_override_reason:
            drivers.append(
                f"forward dividend yield of {dividend_yield * 100:.1f}% provides ongoing income"
            )
    else:
        if aroon_osc is not None:
            trend_desc = (
                "strong uptrend" if aroon_osc > 50
                else "downtrend" if aroon_osc < -50
                else "choppy/neutral trend"
            )
            drivers.append(f"Aroon oscillator ({aroon_osc:.0f}) indicates a {trend_desc}")
        elif garch_vol is not None:
            vol_desc = "elevated" if garch_vol > 0.30 else "moderate" if garch_vol > 0.15 else "low"
            drivers.append(f"GARCH vol of {garch_vol * 100:.1f}% is {vol_desc}")

    # Assemble the standard one-paragraph rationale
    drivers_text = "; ".join(drivers[:3])  # cap at 3 for readability
    action_phrase = {
        "BUY":  "accumulate a new position",
        "SELL": "exit or reduce the position",
        "HOLD": "maintain existing exposure without adding capital",
    }.get(action, action)

    standard_para = (
        f"{symbol}: {action_phrase.capitalize()}. "
        f"{drivers_text.rstrip('.')}. "
        f"(Raw strategy signal: {raw_signal}.)"
    )

    # ─────────────────────────────────────────────────────────────────────────
    # VERBOSE SECTIONS (appended only when RATIONALE_VERBOSITY=verbose)
    # Each section is labelled [A]–[D] so compliance reviewers can cite them.
    # ─────────────────────────────────────────────────────────────────────────
    if settings.RATIONALE_VERBOSITY != "verbose":
        return standard_para

    verbose_parts: list[str] = []

    # ── [A] Regime Context ────────────────────────────────────────────────────
    # Explains whether the HMM and rules-based regime agree and surfaces the
    # key macro variables that drive or suppress the risk filters.
    if hmm_risk_on_probability is not None:
        if hmm_risk_on_probability >= 0.70:
            hmm_desc = f"HMM strongly confirms risk-on (risk-on p={hmm_risk_on_probability:.2f})"
        elif hmm_risk_on_probability >= 0.30:
            hmm_desc = f"HMM is uncertain (risk-on p={hmm_risk_on_probability:.2f})"
        else:
            hmm_desc = (
                f"HMM signals elevated risk-off pressure (risk-on p={hmm_risk_on_probability:.2f})"
                f" — RISK ON classification may be fleeting"
            )
    else:
        hmm_desc = "HMM regime estimate unavailable (insufficient FRED history or first run)"

    def _fmt(v: Any, spec: str) -> str:
        # A data_unavailable DTO's readings are NaN or substituted literals
        # (build_macro_dto's no-FRED DTO carries VIX 18 / Sahm 0): either way
        # they are not measurements, so say so (CONSTRAINT #4).
        if macro_data_unavailable:
            return "unavailable"
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return "unavailable"
        return format(fv, spec) if math.isfinite(fv) else "unavailable"

    verbose_parts.append(
        f"[A] Regime context: {macro_regime} — {hmm_desc}. "
        f"VIX={_fmt(vix_value, '.1f')}, Sahm Rule={_fmt(sahm_rule_indicator, '.2f')}, "
        f"10y-2y spread={_fmt(yield_curve, '+.2f')}."
    )

    # ── [B] Historical Calibration ────────────────────────────────────────────
    # Grounds position sizing in the strategy's actual closed-trade track record
    # so the operator can distinguish a high-conviction edge from a cold start.
    if win_rate_data is not None:
        _p, _b, _n = win_rate_data
        _edge = _p * _b - (1.0 - _p)
        _edge_desc = "positive — edge exists" if _edge > 0 else "negative — edge absent"
        verbose_parts.append(
            f"[B] Calibration: This multi-signal setup has shown a {_p * 100:.0f}% win rate "
            f"over {_n} closed trades (payoff ratio {_b:.1f}:1; "
            f"Kelly edge {_edge:.2f} — {_edge_desc})."
        )
    else:
        verbose_parts.append(
            "[B] Calibration: Insufficient closed-trade history (< 30 trades); "
            "position sizing defaults to volatility targeting."
        )

    # ── [C] Signal Invalidation Thresholds ───────────────────────────────────
    # Defines the explicit 'flip points' that would void or reverse the current
    # recommendation — essential for compliance review and stop-loss logic.
    _void: list[str] = []

    # Score-based action flip
    if action in ("BUY", "HOLD"):
        _void.append(
            f"score drop below {CONFIG['sell_score_threshold']} converts signal to RISK REDUCE"
        )
    else:
        _void.append(
            f"score recovery above {CONFIG['buy_score_threshold']} warrants re-evaluation"
        )

    # RSI mean-reversion void for oversold BUY entries
    if rsi is not None and rsi < 30 and action == "BUY":
        _rsi_exit = CONFIG["rsi_mean_reversion_exit_level"]
        _void.append(
            f"RSI rising above {_rsi_exit} (currently {rsi:.0f}) voids the oversold entry"
        )

    # RSI-2 void for ultra-short mean-reversion entries
    if rsi_2 is not None and rsi_2 < 10 and action == "BUY":
        _rsi2_exit = CONFIG["rsi_2_mean_reversion_exit_level"]
        _void.append(
            f"RSI(2) recovery above {_rsi2_exit} (currently {rsi_2:.0f}) voids the "
            f"ultra-oversold mean-reversion entry"
        )

    # Macro soft-gate flip points (always shown — operator must know the tripwires)
    _void.append(
        f"VIX > {CONFIG['macro_vix_gate_threshold']:.0f} or "
        f"Sahm Rule ≥ {CONFIG['macro_sahm_gate_threshold']:.1f} applies a "
        f"−{_macro_score_penalty()}pt macro penalty"
    )

    # Sector-veto flip point (only surfaced for the affected sectors)
    _sector_lower = sector.lower()
    _veto_lower = {s.lower() for s in CONFIG.get("macro_veto_sectors", [])}
    if _sector_lower in _veto_lower:
        _void.append(
            f"yield curve inversion < 0 with HY OAS > "
            f"{CONFIG['macro_veto_oas_threshold']:.0f}% blocks fresh BUYs "
            f"in {sector or 'this'} sector"
        )

    # SMA-200 trend-filter break
    if sma_200 is not None and sma_200 > 0:
        _void.append(f"close below SMA-200 (${sma_200:.2f}) invalidates the uptrend filter")

    verbose_parts.append(
        "[C] Invalidation: " + "; ".join(_void) + "."
    )

    # ── [D] Active Indicator Theory Notes ────────────────────────────────────
    # Dynamically pulls the first-line __doc__ of each regime-active signal
    # module from signals.registry so the rationale is self-documenting.
    # Capped at 4 entries to remain readable; pre-filtered in evaluate().
    _mods = active_module_docs or {}
    _theory_items: list[str] = []
    for _mname, _mdoc in list(_mods.items())[:4]:
        _display = _mname.replace("_", " ").title()
        _theory_items.append(f"{_display}: {_mdoc}")
    if _theory_items:
        verbose_parts.append(
            "[D] Indicator notes: " + "; ".join(_theory_items) + "."
        )

    return f"{standard_para}\n\n" + "\n".join(verbose_parts)


def _derive_strategy_name(
    raw_signal: str,
    score: int,
    macro_regime: str,
    partial_flags: list[str],
) -> str:
    """Describe the primary driver in a short human-readable strategy label."""
    if partial_flags and "strategy_engine_failed" in partial_flags:
        return "fallback_no_strategy"
    if score >= CONFIG["strong_buy_score_threshold"]:
        base = "high-conviction multi-signal composite"
    elif score >= CONFIG["buy_score_threshold"]:
        base = "multi-signal composite"
    else:
        base = "risk-reduction signal"
    return f"{base} [{macro_regime}]"


def _safe_float(value: Any, default: float) -> float:
    """Safely coerce a value to float; return ``default`` on failure or None."""
    if value is None:
        return default
    try:
        f = float(value)
        return f
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Tier 9 — Claude analyst-rationale enrichment (on-demand only)
# ---------------------------------------------------------------------------
# This function is the ONLY callsite that may invoke an LLM from inside
# engine/advisory.py.  It is deliberately a sibling of ``evaluate()`` rather
# than a step inside it: the plan picked on-demand-only cadence, so every
# per-cycle ``evaluate()`` call must stay byte-identical to pre-Tier-9
# behaviour.  Operators reach this function via the CLI
# (``python -m engine.llm_commentary SYMBOL``) or a future GUI button.
#
# Soft-fail contract (CONSTRAINT #6): on any failure — LLM disabled, missing
# key, provider exception, schema mismatch — return the ORIGINAL recommendation
# unchanged.  The deterministic ``rec.rationale`` template text is never
# overwritten, only enriched alongside it via ``llm_rationale``.
#
# No-fabrication contract (CONSTRAINT #4): the LLM output flows ONLY into
# ``rec.llm_rationale`` (an Optional[Dict[str, Any]]).  It never touches
# ``score``, ``conviction``, ``suggested_position_pct``, ``forecast``,
# ``key_indicators``, or any numeric pipeline scalar.
#
# Tier 9 Scope 4 (Opal): the SAME contract extends to ``rec.research_brief``
# — Opal's grounded research brief is independently opt-in
# (``settings.OPAL_RESEARCH_ENABLED``) and, when generated, is threaded into
# ``context["research_brief"]`` BEFORE the Claude rationale call runs, so
# Claude's own synthesis can cite it.  Opal's failure never blocks Claude's
# call and vice versa — each is independently soft-fail (CONSTRAINT #6).

def enrich_with_llm_rationale(
    rec: Recommendation,
    context: Optional[Dict[str, Any]] = None,
    *,
    run_opal: bool = False,
) -> Recommendation:
    """Return ``rec`` with ``llm_rationale`` / ``research_brief`` populated.

    Parameters
    ----------
    rec :
        A deterministic recommendation produced by :func:`evaluate`.
    context :
        Optional extra payload to forward to the LLM commentary layer
        (macro snippet, regime DTO snapshot, etc.).  Never mutated in
        place — a local copy is used so Opal's injected
        ``"research_brief"`` key never leaks back into the caller's dict.
        A caller MAY pre-populate ``context["research_brief"]`` with an
        already-generated Opal brief (e.g. one cached from the GUI's
        dedicated Opal button); it is then threaded into Claude's prompt
        AND surfaced on the returned rec WITHOUT any new OpenAI call.
    run_opal :
        When ``True`` AND ``settings.OPAL_RESEARCH_ENABLED`` is on, generate
        a FRESH Opal research brief (an OpenAI call) before the Claude call.
        Defaults to ``False`` (Tier 9 Scope 4 decoupling): a plain Claude
        rationale request — the Reports/AI-Insights "Claude analyst note"
        button, the ``engine.llm_commentary`` CLI — must NOT incur a
        surprise OpenAI cost. Those surfaces instead reuse a
        caller-supplied ``context["research_brief"]`` (free) when present.

    Returns
    -------
    Recommendation
        ``rec`` unchanged when nothing was produced, or a new instance with
        ``llm_rationale`` and/or ``research_brief`` populated from whichever
        succeeded — either field independently.

    Notes
    -----
    The frozen dataclass is rebuilt via :func:`dataclasses.replace` so the
    immutability invariant holds.  ``llm.research.generate_research_brief``
    and ``llm.commentary.generate_analyst_rationale`` are each responsible
    for their own caching, schema validation, and soft-fail; this function
    is a thin orchestration layer that sequences Opal BEFORE Claude (so its
    output can enrich Claude's prompt) without letting either's failure
    affect the other.  Every mutation of ``rec`` (including the final
    :func:`dataclasses.replace` calls) is wrapped so the function NEVER
    raises — direct callers such as the ``engine.llm_commentary`` CLI rely
    on this "exit 0 on soft-fail" guarantee (CONSTRAINT #6).
    """
    from dataclasses import replace  # noqa: PLC0415 — stdlib, no SDK-lazy concern

    working_context: Dict[str, Any] = dict(context or {})
    research_brief_dict: Optional[Dict[str, Any]] = None

    # A caller may hand us an already-generated brief (GUI reuse path) — surface
    # it on the returned rec too, without a new OpenAI call.
    _supplied = working_context.get("research_brief")
    if isinstance(_supplied, dict) and _supplied:
        research_brief_dict = _supplied

    # Tier 9 Scope 4 — Opal runs FIRST (front-of-pipeline research), but ONLY
    # on an explicit opt-in (run_opal=True); its success/failure is entirely
    # independent of the Claude call below.
    if run_opal:
        try:
            if getattr(settings, "OPAL_RESEARCH_ENABLED", False):
                # Lazy import: keeps engine/advisory.py free of any LLM/SDK
                # reach at module-load time. Gravity step_74/77 source-grep
                # for top-level imports.
                from llm.research import generate_research_brief  # noqa: PLC0415

                brief = generate_research_brief(rec.symbol, working_context)
                if brief is not None:
                    research_brief_dict = brief.model_dump()
                    working_context["research_brief"] = research_brief_dict
        except Exception as exc:
            logger.warning(
                "enrich_with_llm_rationale: Opal research brief soft-failed for %s: %s",
                getattr(rec, "symbol", "?"),
                exc,
            )

    llm_rationale_dict: Optional[Dict[str, Any]] = None
    try:
        if getattr(settings, "LLM_COMMENTARY_ENABLED", False):
            # Lazy import: see note above.
            from dataclasses import asdict  # noqa: PLC0415
            from llm.commentary import generate_analyst_rationale  # noqa: PLC0415

            rec_skeleton = asdict(rec)
            result = generate_analyst_rationale(rec_skeleton, working_context)
            if result is not None:
                llm_rationale_dict = result.model_dump()
    except Exception as exc:
        logger.warning(
            "enrich_with_llm_rationale soft-failed for %s: %s — returning template-only rec.",
            getattr(rec, "symbol", "?"),
            exc,
        )

    # Apply each field independently, each guarded so a replace() failure
    # (e.g. a future Recommendation refactor) never propagates — the "never
    # raises" contract holds for the whole function body (Fix 7 / CONSTRAINT #6).
    if research_brief_dict is not None and research_brief_dict is not rec.research_brief:
        try:
            rec = replace(rec, research_brief=research_brief_dict)
        except Exception as exc:
            logger.warning(
                "enrich_with_llm_rationale: research_brief replace() failed for %s: %s",
                getattr(rec, "symbol", "?"),
                exc,
            )
    if llm_rationale_dict is not None:
        try:
            rec = replace(rec, llm_rationale=llm_rationale_dict)
        except Exception as exc:
            logger.warning(
                "enrich_with_llm_rationale: llm_rationale replace() failed for %s: %s",
                getattr(rec, "symbol", "?"),
                exc,
            )
    return rec
