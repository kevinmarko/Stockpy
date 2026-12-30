"""
InvestYo Quant Platform - Core Strategy Engine (Calibrated & Tactical Edition)
=============================================================================
Defines the institutional trade-signal generator, allocation optimization 
(Kelly Criterion), options overlays, and verbose explainability logs.

UPDATES IN THIS VERSION:
1. Calibrated Momentum/Forecast Thresholds: Fixed algorithmic pessimism by 
   lowering the 30-day target hurdle from 5.0% to 1.5%.
2. Tactical Ranges: Calculates 'Buy Zones', 'Hold Corridors', and 'Exit/Trim'
   levels across all risk regimes using ATR-based standard deviations.
"""

import logging
import math
import threading
import numpy as np
import pandas as pd
from typing import Dict, Any, List, Tuple, Optional
from datetime import datetime

# Import type-safe data transfer containers
from dto_models import MarketBarDTO, FundamentalDataDTO, MacroEconomicDTO, RobinhoodPositionDTO, ExecutionRangeParameters
from settings import settings
from sizing.kelly import (
    aggregate_kelly_lower_bound,
    aggregate_kelly_memo_key,
    cached_closed_trades,
    cached_cycle_value,
    post_cutover_scale_in,
    warn_once_per_cycle,
    kelly_sizing_for_strategy,
    MIN_TRADES_REQUIRED,
)
from sizing.vol_target import KELLY_CAP_TAG_SUFFIX, cold_start_vol_target_weight
from sizing.position_sizer import size_position

logger = logging.getLogger(__name__)


class _ClosedTradesReadFailed(Exception):
    """The aggregate Kelly path's closed-trades read raised (the cause is chained).
    Raised inside the cycle memo's compute so the failure is never memoized."""


def _nan_if_none(value: Optional[float]) -> float:
    """An unknown (``None``) holdings value as NaN, so it reaches the dashboard
    as null/"—" and ``float(...)`` downstream (pipeline/production_steps.py)
    never sees ``None``."""
    return float("nan") if value is None else float(value)


def _sizing_path(tag: object) -> Optional[str]:
    """The sizing path tag up to its first ``(`` (``"aggregate_kelly_5th_pct"``,
    ``"vol_target_postcut_ramp"``, ...), or None when it is not a non-empty
    string. Log-only: no sizing decision reads it."""
    if not isinstance(tag, str):
        return None
    head = tag.split("(", 1)[0].strip()
    return head[:48] or None


def uncapped_score_from_components(score_components: Dict[str, float]) -> float:
    """Pre-clamp entry score: the 50.0 neutral base plus every finite module
    contribution in ``score_components``. NaN -- never 50.0 or the capped score --
    when no contribution is finite, and NaN when the ``coverage_floor``
    pseudo-entry is present: the floor replaced the score with "HOLD
    (insufficient data)", so no uncapped decision score exists, and showing
    the modules' raw sum next to the floored Score would misstate the
    decision (CONSTRAINT #4). Measurement only; ``Score`` is unaffected."""
    if "coverage_floor" in (score_components or {}):
        return float("nan")
    finite = []
    for name, value in (score_components or {}).items():
        try:
            v = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            finite.append(v)
    if not finite:
        return float("nan")
    return 50.0 + sum(finite)


def precomputed_context_fields() -> Tuple[str, ...]:
    """Names of the ``SignalContext`` fields a universe-wide
    ``global_registry.run_pre_compute()`` pass fills (everything except the
    per-symbol ``bar``/``fundamentals``/``macro``).

    ``evaluate_security`` copies each of these from ``context_extras`` into
    its per-symbol context, and ``pipeline.advisory_inputs.build_context_extras``
    exports each of them, so the two stay in step with ``signals/base.py``.
    """
    import dataclasses

    from signals.base import SignalContext

    return tuple(
        f.name for f in dataclasses.fields(SignalContext)
        if f.name not in ("bar", "fundamentals", "macro")
    )


def apply_tactical_ranges(signal: str, params: ExecutionRangeParameters) -> str:
    """
    Uses the Chandelier Exit to define dynamic, trailing Actionable Advice ranges.
    """
    tactical_range = ""

    if signal in ["STRONG BUY", "BUY"]:
        # Standard ATR-based entry zone for pullbacks
        support = params.current_price - (1.5 * params.safe_atr)
        resistance = params.current_price - (0.5 * params.safe_atr)
        if params.graham_val > 0 and resistance > params.graham_val:
            resistance = params.graham_val
        # A large ATR relative to current_price can drive support (or even
        # resistance) negative even when support <= resistance still holds
        # numerically (e.g. current_price=5.0, safe_atr=12.0) — the existing
        # support > resistance guard alone doesn't catch that case, so also
        # floor on a negative support using the same fallback pair.
        if support > resistance or support < 0:
            support = params.current_price * 0.95
            resistance = params.current_price
        tactical_range = f"Buy Zone: ${support:.2f} - ${resistance:.2f}"

    elif signal == "HOLD":
        # Uses Chandelier Exit for dynamic trailing
        # Instead of static boundaries, we anchor to the Chandelier Long value
        support = params.chandelier_long if params.chandelier_long > 0 else params.current_price - (2.0 * params.safe_atr)
        # Same floor as the Buy Zone above: a large ATR relative to
        # current_price can drive the ATR-derived support negative.
        if support < 0:
            support = params.current_price * 0.95
        resistance = params.current_price + (2.0 * params.safe_atr)
        tactical_range = f"Hold Range: ${support:.2f} - ${resistance:.2f}"

    else: # RISK REDUCE / AVOID
        # Tighten stops aggressively
        trim_point = params.current_price + (0.5 * params.safe_atr)
        # Hard stop tied directly to Chandelier Short for bearish trades, or Chandelier Long failure
        # A stale chandelier_long can sit above current_price (e.g. a price that
        # dropped hard since the trailing high was set); clamp so the stop never
        # sits above where the position could actually be exited.
        stop_loss = max(0.01, min(params.chandelier_long, params.current_price)) if params.chandelier_long > 0 else max(0.01, params.current_price - (1.0 * params.safe_atr))
        tactical_range = f"Trim @ ${trim_point:.2f} | Stop @ ${stop_loss:.2f}"

    return tactical_range


def apply_sell_side_range(
    signal: str,
    params: ExecutionRangeParameters,
) -> str:
    """Compute the dedicated sell-side execution range.

    Whereas ``apply_tactical_ranges`` returns a SINGLE signal-conditional
    corridor ("Buy Zone" XOR "Hold Range" XOR "Trim @"), this helper produces
    a FIRST-CLASS sell-side band that is populated for EVERY action signal.
    This is what a position manager needs to place a resting limit-sell /
    take-profit order regardless of whether the strategy is currently
    accumulating, holding, or reducing.

    Range construction (all lookahead-free — inputs are the same already-causal
    ATR, Chandelier Exit, and ``Forecast_30`` already flowing into
    ``StrategyEngine.evaluate_security``):

    * BUY / STRONG BUY / HOLD — produce a two-leg sell envelope:
        - take-profit lower  = current_price + 1.5 * ATR  (first profit-harvest leg)
        - take-profit upper  = max(current_price + 3.0 * ATR, forecast_price)
          (the forecast wins when fair-value upside exceeds 3 σ — captures
           the bullish-forecast scenario without fabricating a price level
           when forecast_price is zero / unavailable)
        - trailing stop      = min(chandelier_long, current_price) if chandelier_long > 0
          else current_price - 2.5 * ATR (looser than the RISK REDUCE 1.0 ATR stop
          because this leg is for a healthy long that we are NOT trying to flatten;
          clamped to current_price so a stale chandelier_long above the live price
          never produces a nonsensical stop)
        Returned as: ``"Sell Zone: $LO - $HI | Stop @ $STOP"``.

    * RISK REDUCE / AVOID — the take-profit envelope is no longer the
      operating concern; emit an immediate-exit instruction:
        ``"Sell Now @ market | Stop @ $STOP"`` where STOP is chandelier_long
        if available else ``current_price - 1.0 * ATR`` (matches the existing
        ``apply_tactical_ranges`` RISK REDUCE stop policy).

    Failure-closed contract (CONSTRAINT #4 / #5):
      * ``safe_atr`` is the caller-provided fallback (already ``max(atr,
        current_price * 0.02)`` upstream), so the function never divides by /
        consumes a raw ``0.0`` ATR.
      * If both ``chandelier_long == 0`` AND the ATR fallback floor produces
        a negative stop, the stop is clamped to ``max(0.01, ...)`` so the
        emitted string is always parseable and the level is never negative or
        zero — matching the existing ``apply_tactical_ranges`` invariant.

    Parameters
    ----------
    signal :
        One of ``"STRONG BUY"``, ``"BUY"``, ``"HOLD"``, ``"RISK REDUCE"``.
        Unknown signals fall through to the RISK REDUCE branch (fail-closed).
    params :
        Context variables combined in ExecutionRangeParameters. Contains:
        current_price, safe_atr, chandelier_long, chandelier_short, graham_val, forecast_price.

    Returns
    -------
    str
        Sell-side range formatted as either
        ``"Sell Zone: $LO - $HI | Stop @ $STOP"`` (active long) or
        ``"Sell Now @ market | Stop @ $STOP"`` (exit / avoid).
    """
    if signal in ("STRONG BUY", "BUY", "HOLD"):
        take_profit_lo = params.current_price + (1.5 * params.safe_atr)
        atr_resistance = params.current_price + (3.0 * params.safe_atr)
        # forecast_price wins ONLY when it represents real upside above the
        # ATR-derived resistance; never fabricated when forecast is missing (0.0)
        take_profit_hi = max(atr_resistance, params.forecast_price) if params.forecast_price > 0 else atr_resistance

        if params.chandelier_long > 0:
            # Clamp: a stale chandelier_long above current_price is not a
            # sane trailing stop for a resting sell order.
            trailing_stop = min(params.chandelier_long, params.current_price)
        else:
            trailing_stop = max(0.01, params.current_price - (2.5 * params.safe_atr))

        return (
            f"Sell Zone: ${take_profit_lo:.2f} - ${take_profit_hi:.2f} "
            f"| Stop @ ${trailing_stop:.2f}"
        )

    # RISK REDUCE / AVOID / unknown — fail-closed to immediate-exit instruction
    if params.chandelier_long > 0:
        # Clamp: a stale chandelier_long above current_price is not a sane
        # exit stop for a market-now sell.
        stop_loss = min(params.chandelier_long, params.current_price)
    else:
        stop_loss = max(0.01, params.current_price - (1.0 * params.safe_atr))
    return f"Sell Now @ market | Stop @ ${stop_loss:.2f}"



def _kill_switch_forces_hold(macro) -> bool:
    """Whether an active macro kill switch turns a BUY into HOLD.

    True when settings.MACRO_REGIME_GATE_ENABLED is on (the default, unchanged
    behavior), and also with it off when the macro inputs are missing
    (``data_unavailable``: fail closed) or the regime is RECESSION / CREDIT
    EVENT. Only a VIX/Sahm stress reading in a NEUTRAL or RISK ON regime is
    let through when the operator has turned the gate off.
    """
    if bool(getattr(settings, "MACRO_REGIME_GATE_ENABLED", True)):
        return True
    if getattr(macro, "data_unavailable", False) is True:
        return True
    try:
        regime = getattr(macro, "market_regime", None)
    except Exception:  # noqa: BLE001 -- an unreadable regime fails closed
        return True
    return regime in ("RECESSION", "CREDIT EVENT")

class StrategyEngine:
    """
    Multi-phase quantitative engine that translates validated technical, fundamental,
    and macroeconomic parameters into high-conviction allocation instructions.
    """
    
    def __init__(
        self,
        risk_free_rate: float = 0.0425,
        transactions_store: Optional[Any] = None,
        cap_audit_store: Optional[Any] = None,
    ):
        """
        Args:
            risk_free_rate: Annualized risk-free rate used elsewhere in the engine.
            transactions_store: Optional injected TransactionsStore (for testing
                with an in-memory DB). Defaults to a real TransactionsStore()
                instance lazily constructed on first use.
            cap_audit_store: Optional injected sizing.cap_audit_store.CapAuditStore
                (for testing with an in-memory DB). Only read from when
                settings.SIZING_CAP_ESCALATION_ENABLED is True; defaults to a
                real CapAuditStore() instance lazily constructed on first use.
        """
        self.risk_free_rate = risk_free_rate
        self._transactions_store = transactions_store
        self._cap_audit_store = cap_audit_store
        # Guards the lazy store construction below: the advisory singleton is
        # shared by up to 8 threads, which could each build (and leak) a store.
        self._store_init_lock = threading.Lock()

    @staticmethod
    def build_signal_row(
        bar: MarketBarDTO,
        fundamentals: FundamentalDataDTO,
        *,
        forecast_price: float,
        trend_strength: float,
        forecast_is_fallback: Optional[bool] = None,
        atr: float = 0.0,
        macd_line: float = 0.0,
        macd_signal: float = 0.0,
        aroon_osc: Optional[float] = None,
        rsi: Optional[float] = None,
        rsi_14: Optional[float] = None,
        sortino_ratio: Optional[float] = None,
        max_drawdown: Optional[float] = None,
        relative_strength: Optional[float] = None,
        garch_vol: Optional[float] = None,
        edge_ratio: Optional[float] = None,
        chandelier_long: float = 0.0,
        chandelier_short: float = 0.0,
        roc_12m: float = float("nan"),
        sma_200: float = float("nan"),
        rsi_2: float = float("nan"),
        sma_5: Optional[float] = None,
        roc_6m: float = float("nan"),
        vol_20: Optional[float] = None,
        vol_50: Optional[float] = None,
        vol_ratio: Optional[float] = None,
        roc_5: float = float("nan"),
        roc_20: float = float("nan"),
    ) -> pd.Series:
        """The per-symbol row every signal module's ``compute()`` reads.

        ``evaluate_security`` scores this row; ``api/metrics_api.py``'s
        per-module breakdown builds its row with this same method so the two
        cannot drift apart. Defaults equal ``evaluate_security``'s.
        """
        current_price = bar.close
        ticker = bar.ticker
        sector = fundamentals.sector
        # RSI(2) mean reversion (signals/rsi2_mean_reversion.py) needs the
        # already-reverted guard (Close > SMA(5)); default to current_price
        # (i.e. "at" SMA5) when unavailable so the guard fails closed (score 0)
        # rather than firing on missing data.
        sma_5_resolved = sma_5 if sma_5 is not None else current_price

        return pd.Series({
            "forecast_price": forecast_price,
            "forecast_is_fallback": forecast_is_fallback,
            "trend_strength": trend_strength,
            "atr": atr,
            "macd_line": macd_line,
            "macd_signal": macd_signal,
            "aroon_osc": aroon_osc,
            "rsi": rsi,
            "sortino_ratio": sortino_ratio,
            "max_drawdown": max_drawdown,
            "relative_strength": relative_strength,
            "garch_vol": garch_vol,
            "GARCH_Vol": garch_vol,
            "edge_ratio": edge_ratio,
            "chandelier_long": chandelier_long,
            "chandelier_short": chandelier_short,
            "current_price": current_price,
            "Close": current_price,
            "ticker": ticker,
            # The cross-sectional modules (cross_sectional_momentum,
            # multifactor, news_catalyst, sector_quality_rank, lgbm_ranker)
            # look the symbol up as row["Symbol"], the column name the
            # pipeline's vectorized frame uses. Without it they found ""
            # and scored 0 on the live queue every cycle (scoring-parity
            # Phase 1, reason C).
            "Symbol": ticker,
            "sector": sector,
            "roc_12m": roc_12m,
            "ROC_12M": roc_12m,
            "SMA_200": sma_200,
            "RSI_2": rsi_2,
            "SMA_5": sma_5_resolved,
            "roc_6m": roc_6m,
            "ROC_6M": roc_6m,
            "Vol_20": vol_20,
            "Vol_50": vol_50,
            "Vol_Ratio": vol_ratio,
            # Meta-label feature. NaN = missing, where the caller filled ``rsi``.
            "RSI_14": rsi if rsi_14 is None else rsi_14,
            "MACD": macd_line,
            "MACD_Signal": macd_signal,
            "ROC_5": roc_5,
            "ROC_20": roc_20,
        })

    # =============================================================================
    # 1. CORE STRATEGY KERNEL
    # =============================================================================
    def evaluate_security(self, 
                          bar: MarketBarDTO, 
                          fundamentals: FundamentalDataDTO, 
                          macro: MacroEconomicDTO,
                          forecast_price: float,
                          trend_strength: float,
                          atr: float = 0.0,
                          macd_line: float = 0.0,
                          macd_signal: float = 0.0,
                          aroon_osc: Optional[float] = None,
                          rsi: Optional[float] = None,
                          sortino_ratio: Optional[float] = None,
                          max_drawdown: Optional[float] = None,
                          relative_strength: Optional[float] = None,
                          garch_vol: Optional[float] = None,
                          edge_ratio: Optional[float] = None,
                          chandelier_long: float = 0.0,
                          chandelier_short: float = 0.0,
                          roc_12m: float = float("nan"),
                          sma_200: float = float("nan"),
                          rsi_2: float = float("nan"),
                          sma_5: Optional[float] = None,
                          roc_6m: float = float("nan"),
                          vol_20: Optional[float] = None,
                          vol_50: Optional[float] = None,
                          vol_ratio: Optional[float] = None,
                          roc_5: float = float("nan"),
                          roc_20: float = float("nan"),
                          strategy_id: Optional[str] = None,
                          robinhood_position: Optional[RobinhoodPositionDTO] = None,
                          context_extras: Optional[Dict[str, Any]] = None,
                          precomputed_signal_tuple: Optional[tuple] = None,
                          forecast_is_fallback: Optional[bool] = None,
                          signal_weights: Optional[Dict[str, float]] = None,
                          rsi_14: Optional[float] = None) -> Dict[str, Any]:
        """
        Executes multi-phase quantitative scoring across the security.
        Synthesizes technical, fundamental, macro, and volatility factors to produce
        high-precision signals, custom action ranges, and explainability notes.

        Parameters
        ----------
        strategy_id : str or None
            When provided, activates the per-strategy bootstrap-conservative
            Kelly path (Stage 1.7): trades are filtered to this strategy,
            bootstrapped (n=1_000), and the 5th-percentile Kelly fraction is
            used as the sizing weight instead of the global aggregate point
            estimate. Pass None (default) to use the existing global pool path
            (backward-compatible).
        rsi_14 : float or None
            The row's ``RSI_14`` meta-label feature when it differs from
            ``rsi`` (NaN where the caller filled ``rsi``). None = ``rsi``.
        roc_6m, vol_20, vol_50, vol_ratio, roc_5, roc_20 : float or None
            Additive feature-widening params feeding the Forecast Backfill
            Meta-Labeler Bridge's live row (see
            ``ml/meta_bootstrap.py::LIVE_ROW_FEATURE_WHITELIST``). All
            default to missing (NaN / None) when not supplied by a caller. Not consumed by any existing primary-
            signal ``compute()`` method except
            ``signals/options_flow_sentiment.py``, which reads ``ROC_5``/
            ``ROC_20`` as a momentum-proxy fallback for its own score.
        forecast_is_fallback : bool or None
            Forecasting rebuild F2: True when ``forecast_price`` is the
            engine's every-model-failed fallback (``Forecast_30_Is_Fallback``)
            rather than a real blend. ``forecast_alignment`` scores such a
            forecast as neutral (0) instead of bearish. None = unknown (only
            the missing-value rule applies).
        """
        current_price = bar.close
        ticker = bar.ticker
        graham_val = fundamentals.graham_number

        # 1. Package inputs into pd.Series and SignalContext (one builder,
        # shared with api/metrics_api.py's per-module breakdown).
        row = self.build_signal_row(
            bar, fundamentals,
            forecast_price=forecast_price, forecast_is_fallback=forecast_is_fallback,
            trend_strength=trend_strength, atr=atr, macd_line=macd_line,
            macd_signal=macd_signal, aroon_osc=aroon_osc, rsi=rsi, rsi_14=rsi_14,
            sortino_ratio=sortino_ratio, max_drawdown=max_drawdown,
            relative_strength=relative_strength, garch_vol=garch_vol,
            edge_ratio=edge_ratio, chandelier_long=chandelier_long,
            chandelier_short=chandelier_short, roc_12m=roc_12m, sma_200=sma_200,
            rsi_2=rsi_2, sma_5=sma_5, roc_6m=roc_6m, vol_20=vol_20, vol_50=vol_50,
            vol_ratio=vol_ratio, roc_5=roc_5, roc_20=roc_20,
        )
        
        from signals.base import SignalContext
        from signals import global_registry, SignalAggregator

        context = SignalContext(bar=bar, fundamentals=fundamentals, macro=macro)
        # Inject EVERY field the universe-wide pre_compute pass writes onto a
        # SignalContext (xsec ranks, multifactor scores, lgbm scores, SNEQR
        # ranks, news/earnings/credibility maps). The advisory path calls
        # evaluate_security() per symbol without a universe loop, so without
        # this those modules would see empty dicts and score 0. Copying the
        # full field list (not a hand-picked pair) keeps a newly added
        # pre-computed field from being silently dropped here.
        if context_extras:
            for _field_name in precomputed_context_fields():
                _value = context_extras.get(_field_name)
                if _value is not None:
                    setattr(context, _field_name, _value)

        # 2. Run weighted aggregation
        # The weights the score was ACTUALLY aggregated with (Score_Components
        # below must use them, not a settings re-read): the batch aggregator's
        # (passed by StrategyEvalStep with its precomputed tuple) or this
        # call's own aggregator's.
        _applied_weights: Optional[Dict[str, float]] = None
        if precomputed_signal_tuple is not None:
            final_score_raw, score_log, warnings, details, outputs, meta_label_composite = precomputed_signal_tuple
            _applied_weights = signal_weights
        else:
            aggregator = SignalAggregator(global_registry)
            # aggregate() returns a 6-tuple; the 6th element (meta_label_composite)
            # is a Stage 4 placeholder — geometric mean of active modules'
            # meta_label_proba values, always 1.0 until real meta-labels are wired.
            final_score_raw, score_log, warnings, details, outputs, meta_label_composite = aggregator.aggregate(row, context)
            _applied_weights = aggregator.last_effective_weights
            
        final_score = int(round(final_score_raw))

        # ---------------------------------------------------------------------
        # Score-component decomposition (GUI Strategy Matrix "why did this
        # score" breakdown). Mirrors exactly the same active/disabled/regime
        # gating SignalAggregator.aggregate() applies internally, so the sum
        # of these contributions plus the 50.0 neutral base reproduces
        # final_score_raw. Recomputed here (not returned by aggregate()) so
        # this stays additive to the aggregator's public contract.
        # NaN/None-score modules are skipped (never fabricated contributions).
        # ---------------------------------------------------------------------
        if _applied_weights is not None:
            _effective_weights = _applied_weights
        else:
            # No record of the applied weights (a caller-supplied tuple without
            # signal_weights): the one resolver, exactly as the aggregator does.
            from signals.dynamic_weights import resolve_effective_weights as _resolve_effective_weights
            _effective_weights, _ = _resolve_effective_weights(getattr(macro, "market_regime", ""))
        score_components: Dict[str, float] = {}
        for _name, _output in outputs.items():
            if _name in settings.DISABLED_SIGNAL_MODULES:
                continue
            try:
                _module = global_registry.get(_name)
                if not _module.is_active_in_regime(macro):
                    continue
            except Exception:
                continue
            if _output is None or _output.score is None or (
                isinstance(_output.score, float) and math.isnan(_output.score)
            ):
                continue
            _weight = _effective_weights.get(_name, 0.0)
            score_components[_name] = float(_output.score) * float(_weight)

        # Coverage floor: the aggregator holds a ticker with too few measured
        # core inputs at INSUFFICIENT_DATA_SCORE, so the raw per-module
        # contributions no longer add up to final_score_raw. Record the gap
        # as an explicit additive "coverage_floor" entry (not a module; no
        # consumer keys on it) so ``sum(components) + 50 == final_score_raw``
        # always holds and the breakdown shows why. Raw contributions are kept.
        # Measurement only: the aggregate BEFORE the 0-100 clamp and before the
        # coverage floor (50 + the finite module contributions), so names the cap
        # pins at 100 stay distinguishable. NaN when no module contribution is
        # measurable -- never a copy of the capped score (CONSTRAINT #4). Nothing
        # reads this to decide anything; ``Score`` is unchanged.
        score_uncapped = uncapped_score_from_components(score_components)

        from signals.aggregator import INSUFFICIENT_DATA_TEXT as _FLOOR_TEXT
        if any(str(_ln).startswith(_FLOOR_TEXT) for _ln in (score_log or [])):
            _raw_sum = sum(score_components.values())
            score_components["coverage_floor"] = float(final_score_raw) - 50.0 - _raw_sum

        # Determine trend direction for sizing and advice
        if aroon_osc is not None and not pd.isna(aroon_osc):
            is_uptrend = aroon_osc >= 50
        else:
            # An unmeasured trend strength (None/NaN: too little history) is
            # not an uptrend; never a fabricated neutral 50.
            is_uptrend = (
                trend_strength is not None
                and not pd.isna(trend_strength)
                and trend_strength >= 50.0
            )

        # ---------------------------------------------------------------------
        # PHASE 5: ACTION ADVICE GENERATOR
        # ---------------------------------------------------------------------
        if final_score >= 75:
            # Downgrade to BUY if market is choppy
            if aroon_osc is not None and abs(aroon_osc) < 50:
                signal = "BUY"
                advice = f"Favorable setup. Scale in on minor intraday pullbacks (Choppy Market filter active)."
            else:
                signal = "STRONG BUY"
                if graham_val is not None and math.isfinite(graham_val) and graham_val > 0:
                    advice = f"High-conviction entry. Intrinsic value (${graham_val:.2f}) and trend confirm accumulation."
                elif graham_val is not None and math.isfinite(graham_val):
                    # 0.0 = MEASURED non-positive EPS or book value
                    # (FundamentalDTO.graham_number): negative evidence, so it
                    # must never read as confirming the entry (CONSTRAINT #4).
                    advice = "High-conviction entry on trend; no positive intrinsic value (non-positive EPS or book value)."
                else:
                    # Graham number unmeasured (NaN EPS/book): never claim
                    # intrinsic value confirms anything (CONSTRAINT #4).
                    advice = "High-conviction entry. Intrinsic value unavailable; trend confirms accumulation."

        elif 55 <= final_score < 75:
            signal = "BUY"
            advice = f"Favorable setup. Scale in on minor intraday pullbacks."
        elif 35 <= final_score < 55:
            signal = "HOLD"
            advice = f"Consolidation pattern. Hold existing exposure; harvest dividends. Do not allocate fresh capital."
        else:
            signal = "RISK REDUCE"
            advice = f"CRITICAL RISK. Structural deterioration or macro headwinds. Trim position or deploy hedges."

        # The action before the macro kill-switch override below. Measurement
        # for the paper ledger only: main_orchestrator._execute_broker_orders
        # reads it while PAPER_PIPELINE_SKIP_REGIME_GATES is on. "Action
        # Signal" (what the advisory path and the Robinhood queue read) keeps
        # the override exactly as before.
        signal_pre_macro = signal

        # Hard overlay override for killSwitch: force BUY/STRONG BUY signals to HOLD.
        # Honors settings.MACRO_REGIME_GATE_ENABLED (bear-regime size-down,
        # operator 2026-11-23): with the gate off, a VIX/Sahm-only kill switch
        # no longer turns a BUY into HOLD here -- matching the risk gate's
        # macro_kill_switch_check, which already skips when the flag is off.
        # Two cases still force HOLD with the flag off, because they are not
        # "volatile market" but "unknown or crisis": missing macro data (fail
        # closed, CONSTRAINT #6) and a RECESSION / CREDIT EVENT regime.
        if hasattr(macro, 'killSwitch') and macro.killSwitch:
            if signal in ["STRONG BUY", "BUY"] and _kill_switch_forces_hold(macro):
                signal = "HOLD"
                advice = "Fresh capital halted. Systemic Risk Overlay Active (Sahm/VIX Breach)."

        # ---------------------------------------------------------------------
        # PHASE 6: MULTI-TIER TACTICAL RANGES (Buy, Hold, Exit)
        # ---------------------------------------------------------------------
        safe_atr = atr if atr > 0 else (current_price * 0.02)

        range_params = ExecutionRangeParameters(
            current_price=current_price,
            safe_atr=safe_atr,
            chandelier_long=chandelier_long,
            chandelier_short=chandelier_short,
            graham_val=graham_val,
            forecast_price=forecast_price
        )

        tactical_range = apply_tactical_ranges(signal, range_params)

        # Dedicated sell-side range — populated for EVERY signal regardless of
        # buy/hold/reduce action so a position manager always has explicit
        # take-profit + trailing-stop levels (vs. the single-corridor
        # ``tactical_range`` which only emits a sell hint on RISK REDUCE).
        # Surfaced as ``sellRange`` in the return dict, COLUMN_SCHEMA,
        # dashboard_df, JSON payload, state snapshot, and the HTML report.
        sell_side_range = apply_sell_side_range(signal, range_params)

        # ---------------------------------------------------------------------
        # PHASE 7 & 8: SIZING
        # ---------------------------------------------------------------------
        # The text-only "OPTIONS HEDGE" overlay left core with the options desk
        # (2026-09, step 3d), and its always-empty "Option Strategy" output key
        # left with the COLUMN_SCHEMA trim (step 4f).
        raw_weight, kelly_fraction_pre_regime, sizing_path_tag = self._calculate_kelly_sizing_detailed(
            garch_vol, strategy_id=strategy_id
        )

        # HMM regime second opinion (signals/regime_multiplier.py) scales the
        # final Kelly Target down when the HMM's risk_on_probability is low --
        # it never adds directional alpha (its own score contribution is
        # always 0.0; see settings.SIGNAL_WEIGHTS['regime_multiplier']=0.0).
        # NaN (unmeasured) if the signal didn't run or the HMM is unavailable;
        # size_position() then sizes the new entry at 0 (operator decision,
        # 2026-11 -- it used to default to 1.0, i.e. full size).
        regime_multiplier_output = outputs.get('regime_multiplier')
        regime_multiplier = (
            regime_multiplier_output.confidence if regime_multiplier_output else float("nan")
        )

        # meta_label_composite is the geometric mean of active signal modules'
        # meta_label_proba values (1.0 while no MetaLabeler is registered),
        # 0.0 on the hard gate, NaN when a registered MetaLabeler failed.
        # Applied multiplicatively alongside the HMM regime multiplier.
        #
        # Cap-aware escalation (opt-in, settings.SIZING_CAP_ESCALATION_ENABLED,
        # default False): reads this symbol's recent capping history from the
        # durable audit log ONLY when enabled, so a disabled operator sees
        # zero added DB reads and zero behavior change (CONSTRAINT #6 -- an
        # audit-log outage degrades to CapEventSummary(0), never raises).
        recent_cap_events = None
        if settings.SIZING_CAP_ESCALATION_ENABLED:
            try:
                recent_cap_events = self.cap_audit_store.get_consecutive_capped_cycles(
                    ticker, strategy_id=strategy_id,
                )
            except Exception as exc:
                logger.warning(
                    "size_position: cap-history read failed for %s (%s); "
                    "escalation skipped this cycle.", ticker, exc,
                )

        # size_position() is the single ordered sizing-composition pipeline
        # (sizing/position_sizer.py): it composes pre_regime * regime *
        # meta-label, re-clamps to MAX_POSITION_WEIGHT, and reports WHICH
        # constraint (if any) bound -- guardrail telemetry that did not exist
        # before this. The portfolio-level gross cap is a separate, cycle-wide
        # post-pass applied by the orchestrator (pipeline/production_steps.py),
        # not here (this call only ever sees one symbol at a time).
        sizing_decision = size_position(
            kelly_fraction_pre_regime,
            regime_multiplier=regime_multiplier,
            meta_label_composite=meta_label_composite,
            max_position_weight=settings.MAX_POSITION_WEIGHT,
            path_tag=sizing_path_tag,
            raw_weight=raw_weight,
            kelly_cap=settings.KELLY_CAP,
            max_leverage=settings.MAX_LEVERAGE,
            recent_cap_events=recent_cap_events,
            escalation_threshold=(
                settings.SIZING_CAP_ESCALATION_THRESHOLD_CYCLES
                if settings.SIZING_CAP_ESCALATION_ENABLED else None
            ),
            escalation_factor=(
                settings.SIZING_CAP_ESCALATION_FACTOR
                if settings.SIZING_CAP_ESCALATION_ENABLED else None
            ),
        )
        kelly_fraction = sizing_decision.final_weight

        # ---------------------------------------------------------------------
        # PHASE 9: COMPILE VERBOSE NOTES
        # ---------------------------------------------------------------------
        trend_status = "Uptrend" if is_uptrend else "No Uptrend"
        actionable_advice_signal = f"{signal}: {advice} (Regime: {macro.market_regime}, Trend: {trend_status})"

        verbose_notes = [
            f"SCORE {final_score}/100: {'; '.join(score_log)}.",
            f"MACD ENV: {macro.market_regime} | Ticker: {ticker}.",
            f"RISK FRAME: Sizing target {kelly_fraction * 100:.1f}% based on win probability models [{sizing_path_tag}].",
        ]
        if warnings:
            verbose_notes.append(f"CRITICAL WARNINGS: {', '.join(warnings)}")

        return {
            "Symbol": ticker,
            "Price": current_price,
            "Action Signal": signal,
            # Paper-only: the action before the macro kill-switch BUY->HOLD
            # override (equal to "Action Signal" when the switch is off).
            "Action_Signal_Pre_Macro": signal_pre_macro,
            "Advice": advice,
            "Actionable Advice Signal": actionable_advice_signal,
            "Score": final_score,
            "Score_Uncapped": score_uncapped,
            "Kelly Target": kelly_fraction,
            # ── GUI Strategy Matrix decomposition fields (additive; consumed
            # by gui/panels/strategy_matrix.py's score-breakdown, regime-impact,
            # and symbol-comparison sections) ──────────────────────────────────
            "Score_Components": score_components,
            "Meta_Label_Composite": float(meta_label_composite),
            "Regime_Multiplier": float(regime_multiplier),
            "Kelly_Target_Pre_Regime": float(kelly_fraction_pre_regime),
            "Kelly_Target_Post_Regime": float(kelly_fraction),
            # Which sizing path set the weight (the path tag up to its first
            # "(", e.g. aggregate_kelly_5th_pct vs vol_target_postcut_ramp).
            # Log-only (entry-decision log, rule study S6 operator answer 5);
            # not in config.COLUMN_SCHEMA. None when the tag is unusable.
            "Sizing_Path": _sizing_path(sizing_path_tag),
            # New guardrail telemetry (sizing/position_sizer.py) -- did any
            # hard sizing ceiling (KELLY_CAP, MAX_POSITION_WEIGHT, or
            # cap-aware escalation) bind this cycle, and which one. Never
            # true merely because the HMM regime multiplier < 1.0 -- see
            # sizing/position_sizer.py's module docstring for why.
            "Sizing_Was_Capped": bool(sizing_decision.was_capped),
            "Sizing_Binding_Constraint": sizing_decision.binding_constraint,
            "GARCH_Vol": float(garch_vol) if garch_vol is not None else float("nan"),
            "buyRange": tactical_range,
            # NEW: first-class sell-side range surfaced alongside buyRange.
            # See ``apply_sell_side_range`` docstring for construction details.
            "sellRange": sell_side_range,
            "Robinhood Shares": robinhood_position.shares if robinhood_position else 0.0,
            # NaN (unknown -> JSON null) when the position's cost basis or
            # dividend total is unknown; 0.0 only for a measured "no position".
            "Robinhood Avg Cost": _nan_if_none(robinhood_position.average_cost) if robinhood_position else 0.0,
            "Robinhood Dividends": _nan_if_none(robinhood_position.total_dividends) if robinhood_position else 0.0,
            "Robinhood Advice": self._generate_robinhood_advice(signal, current_price, robinhood_position) if robinhood_position else "N/A",
            "Strategy Explainer Notes": "\n".join(verbose_notes)
        }

    def _generate_robinhood_advice(self, signal: str, current_price: float, position: RobinhoodPositionDTO) -> str:
        """Generates contextual advice based on actual holdings."""
        if position.shares <= 0:
            return "No current position. Follow system signal for entry."

        if position.true_break_even is None:
            # Unknown cost basis: keep the signal's advice, state no return
            # (a fabricated "Up 0.00%" was printed here before).
            if signal in ["STRONG BUY", "BUY"]:
                return "Accumulate more. Cost basis unknown, so the return can't be measured."
            elif signal == "HOLD":
                return f"Maintain existing {position.shares} shares. Return unknown (no cost basis)."
            else:
                return f"Consider trimming {position.shares} shares. Return unknown (no cost basis)."

        if position.true_break_even <= 0:
            # Dividends have paid back the whole cost: there is no cost left to
            # measure a percentage against (a made-up "0.00%" was printed here).
            note = "Dividends have paid back the full cost, so a percentage return can't be measured"
            if signal in ["STRONG BUY", "BUY"]:
                return f"Accumulate more. {note}."
            elif signal == "HOLD":
                return f"Maintain existing {position.shares} shares. {note}."
            else:
                return f"Consider trimming {position.shares} shares. {note}."

        unrealized_return = (current_price / position.true_break_even) - 1.0
        pct_str = f"{abs(unrealized_return) * 100:.2f}%"
        is_loss = unrealized_return < 0

        if signal in ["STRONG BUY", "BUY"]:
            direction = "down" if is_loss else "up"
            return f"Accumulate more. Current position {direction} {pct_str} (adj. for divs)."
        elif signal == "HOLD":
            direction = "Down" if is_loss else "Up"
            return f"Maintain existing {position.shares} shares. {direction} {pct_str}."
        elif is_loss:
            return f"Consider trimming {position.shares} shares. Position is at a loss of {pct_str}."
        else:
            return f"Consider trimming {position.shares} shares to lock in {pct_str}."

    # =============================================================================
    # OPTION STRATEGY OVERLAY SELECTION MATRIX
    # =============================================================================
    # =============================================================================
    # POSITION SIZING: VOLATILITY TARGETING + ESTIMATED-p FRACTIONAL KELLY
    # =============================================================================
    @property
    def transactions_store(self):
        """Lazily constructs a real TransactionsStore if none was injected.

        A DB connectivity failure (e.g. an unreachable Postgres
        ``DATABASE_URL`` host) degrades to ``_OfflineTransactionsStore`` — a
        read-only stub reporting zero closed trades — instead of raising out
        of this property. Every sizing call site already treats zero closed
        trades as a normal cold-start condition and falls back to
        volatility-target sizing (CONSTRAINT #6), so this keeps a DB outage
        from aborting the entire evaluate_security() call for a symbol.
        """
        if self._transactions_store is None:
            with self._lazy_store_lock():
                if self._transactions_store is None:
                    from transactions_store import TransactionsStore, _OfflineTransactionsStore
                    try:
                        self._transactions_store = TransactionsStore()
                    except Exception as exc:
                        logger.error(
                            "TransactionsStore unavailable (%s: %s); Kelly sizing will "
                            "use the vol-target fallback for this instance.",
                            type(exc).__name__, exc,
                        )
                        self._transactions_store = _OfflineTransactionsStore()
        return self._transactions_store

    def _lazy_store_lock(self) -> threading.Lock:
        """The lock guarding lazy store construction (made on demand for an
        instance built without ``__init__``, e.g. via ``object.__new__``)."""
        lock = getattr(self, "_store_init_lock", None)
        if lock is None:
            lock = self.__dict__.setdefault("_store_init_lock", threading.Lock())
        return lock

    @property
    def cap_audit_store(self):
        """Lazily constructs a real CapAuditStore if none was injected.

        Only consulted when ``settings.SIZING_CAP_ESCALATION_ENABLED`` is
        True (see ``evaluate_security``'s ``size_position`` call). A DB
        connectivity failure degrades to ``_OfflineCapAuditStore`` -- a
        stub reporting zero consecutive capped cycles -- rather than raising,
        mirroring ``transactions_store``'s degrade contract (CONSTRAINT #6):
        an audit-log outage must never itself cause escalation, nor abort
        sizing for a symbol.
        """
        if self._cap_audit_store is None:
            with self._lazy_store_lock():
                if self._cap_audit_store is None:
                    from sizing.cap_audit_store import CapAuditStore, _OfflineCapAuditStore
                    try:
                        self._cap_audit_store = CapAuditStore()
                    except Exception as exc:
                        logger.error(
                            "CapAuditStore unavailable (%s: %s); cap-aware escalation "
                            "will see zero consecutive capped cycles for this instance.",
                            type(exc).__name__, exc,
                        )
                        self._cap_audit_store = _OfflineCapAuditStore()
        return self._cap_audit_store

    def _calculate_kelly_sizing(
        self,
        realized_vol: Optional[float] = None,
        strategy_id: Optional[str] = None,
    ) -> Tuple[float, str]:
        """
        Single source-of-truth position sizing call. Returns (weight, sizing_path_tag).

        When ``strategy_id`` is provided (Stage 1.7 per-strategy bootstrap path):
          - Delegates to ``kelly_sizing_for_strategy(transactions_store, strategy_id,
            realized_vol)`` which:
              1. Filters closed trades to ``strategy_id``.
              2. If < 30 per-strategy trades: falls back to vol-target-only,
                 tagged "vol_target_fallback".
              3. Otherwise bootstraps 1_000 resamples and takes the
                 5th-percentile Kelly fraction -- the conservative/epistemic-
                 humility sizing -- tagged "bootstrap_kelly_5th_pct(...)".

        When ``strategy_id`` is None (the production aggregate path):
          - Calls ``sizing.kelly.aggregate_kelly_lower_bound`` on the model
            trades only (``execution/model_trade_policy.py`` allowlist, no
            excluded trades, entered on or after
            ``settings.KELLY_SAMPLE_START_DATE``) and takes the bootstrap
            5th-percentile Kelly -- a lower confidence bound, not the point
            estimate. Tagged "aggregate_kelly_5th_pct(...)". With fewer than
            30 sample trades it falls back to vol-target x scale-in: during the
            true cold start (< 30 model trades in all) the scale-in is
            n_model_all / 30, tagged "vol_target_fallback(...)"; once that
            history exists it ramps on the post-cut sample, n_sample / 30
            (``post_cutover_scale_in``), tagged "vol_target_postcut_ramp(...)",
            so the date cut never sizes larger than the evidence allowed.

        The returned weight IS already clamped to ``settings.MAX_POSITION_WEIGHT``
        here -- this is a directly-tested contract (``tests/test_kelly_no_history.py``,
        ``tests/test_kelly_order_sizing.py``, ``Gravity AI Review Suite.py`` step 16
        all call this method standalone and assert the clamp fires), so it is
        preserved exactly as-is. ``evaluate_security()`` composes a SECOND,
        separate multiplication (the HMM regime multiplier and meta-label
        composite) on top of this already-clamped value via
        ``sizing.position_sizer.size_position()``, re-clamping once more --
        see that function's docstring for the full ordered pipeline.
        """
        _raw_weight, clamped_weight, path_tag = self._calculate_kelly_sizing_detailed(
            realized_vol, strategy_id=strategy_id
        )
        return clamped_weight, path_tag

    def _calculate_kelly_sizing_detailed(
        self,
        realized_vol: Optional[float] = None,
        strategy_id: Optional[str] = None,
    ) -> Tuple[float, float, str]:
        """Returns ``(raw_weight, clamped_weight, path_tag)`` -- the pre- and
        post-``MAX_POSITION_WEIGHT``-clamp weights plus the sizing path tag.

        ``_calculate_kelly_sizing`` (the public, back-compat-tested entry
        point) wraps this and returns only the last two elements.
        ``evaluate_security`` calls this directly so it can feed BOTH the raw
        and clamped weights into ``sizing.position_sizer.size_position()`` for
        full guardrail telemetry (detecting whether the raw KELLY_CAP /
        MAX_LEVERAGE saturated, and whether this clamp itself bound), without
        computing the sizing path -- including the per-strategy path's
        1_000-resample bootstrap -- a second time.
        """
        raw_weight, path_tag = self._raw_kelly_or_vol_target_sizing(
            realized_vol, strategy_id=strategy_id
        )
        clamped_weight = max(0.0, min(raw_weight, settings.MAX_POSITION_WEIGHT))
        return raw_weight, clamped_weight, path_tag

    def _raw_kelly_or_vol_target_sizing(
        self,
        realized_vol: Optional[float],
        strategy_id: Optional[str] = None,
    ) -> Tuple[float, str]:
        """Unclamped sizing weight -- see _calculate_kelly_sizing for the clamp.

        Dispatches to the per-strategy bootstrap path (Stage 1.7) when
        ``strategy_id`` is provided, otherwise uses the global aggregate
        point-estimate path (Stage 1.6 backward-compatible).
        """
        # --- Stage 1.7: per-strategy bootstrap path ---
        if strategy_id is not None:
            weight, tag = kelly_sizing_for_strategy(
                self.transactions_store,
                strategy_id=strategy_id,
                realized_vol=realized_vol,
                min_trades=MIN_TRADES_REQUIRED,
                n_bootstraps=1_000,
                fraction=settings.KELLY_FRACTION,
                cap=settings.KELLY_CAP,
                target_vol=settings.VOL_TARGET,
                max_leverage=settings.MAX_LEVERAGE,
            )
            return weight, tag

        # --- Aggregate path: bootstrap lower bound over model trades ---
        # (sizing.kelly.aggregate_kelly_lower_bound; the advisory/live-queue
        # path calls the same helper.)
        def _aggregate(closed_trades_df):
            return aggregate_kelly_lower_bound(
                closed_trades_df, fraction=settings.KELLY_FRACTION, cap=settings.KELLY_CAP,
            )

        def _aggregate_from_store():
            # The store read happens only on a memo miss, so a memo hit costs no
            # full-table copy per symbol (batch review 22 br001).
            try:
                closed_trades_df = cached_closed_trades(self.transactions_store)
            except Exception as e:
                raise _ClosedTradesReadFailed() from e
            return _aggregate(closed_trades_df)

        # The bootstrap is the same for every symbol in a cycle: compute it once
        # per (store, inputs) inside sizing_cycle_cache(). A failed store read
        # is never memoized (the next symbol retries the read, as before) and
        # sizes from an empty sample, uncached.
        try:
            k5, n_sample, n_trades, kelly_tag = cached_cycle_value(
                self.transactions_store,
                aggregate_kelly_memo_key(fraction=settings.KELLY_FRACTION, cap=settings.KELLY_CAP),
                _aggregate_from_store,
            )
        except _ClosedTradesReadFailed as failed:
            logger.error(f"Kelly sizing: failed to read transactions store: {failed.__cause__}")
            k5, n_sample, n_trades, kelly_tag = _aggregate(pd.DataFrame())
        if not math.isnan(k5):
            return k5, kelly_tag

        warn_once_per_cycle(
            logger,
            "Kelly sizing disabled (%s: %s model trades in the Kelly sample, %s in all; "
            "need >= 30 in the sample). Falling back to volatility-target-only sizing.",
            kelly_tag, n_sample, n_trades,
        )

        # Model history exists but the post-KELLY_SAMPLE_START_DATE sample is
        # short: ramp on the FRESH evidence (n_sample / 30), never a full
        # vol-target weight the old measured evidence never allowed
        # (sizing.kelly.post_cutover_scale_in, 2026-11-23 review). Either way
        # the vol-target weight is capped at KELLY_CAP before the ramp, like
        # the Kelly path (one implementation, shared with sizing/kelly.py's
        # per-strategy fallback: sizing/vol_target.py::cold_start_vol_target_weight).
        post = post_cutover_scale_in(n_sample, n_trades)
        ramp_n = n_sample if post is not None else n_trades
        weight, tag = cold_start_vol_target_weight(
            realized_vol, ramp_n,
            min_trades=MIN_TRADES_REQUIRED, target_vol=settings.VOL_TARGET,
            max_leverage=settings.MAX_LEVERAGE, kelly_cap=settings.KELLY_CAP,
        )
        if tag == "cold_start_no_vol":
            logger.warning("Kelly sizing fallback: realized_vol unavailable/non-positive; sizing weight = 0.0.")
            return 0.0, tag
        if post is not None and tag.startswith("vol_target_fallback("):
            # Same weight (n_sample / 30 == post), post-cutover tag.
            capped = KELLY_CAP_TAG_SUFFIX if KELLY_CAP_TAG_SUFFIX in tag else ""
            tag = (f"vol_target_postcut_ramp(scalein={post:.2f},n={n_sample},"
                   f"n_all={n_trades}{capped})")
        return weight, tag


# =============================================================================
# OPERATIONAL DEMONSTRATION
# =============================================================================
def test_strategy_engine_runs():
    """Deterministic validation runner showing top-down engine evaluation."""
    print("--- 🧠 RUNNING SYSTEMATIC STRATEGY ENGINE VALIDATION ---")
    
    # Instance 1: High Quality Stock in Hostile Macro regime
    print("\n[Scenario A: High Yield Asset (e.g. AGNC) during hostile spread spikes]")
    bar_a = MarketBarDTO(datetime.now(), "AGNC", 9.80, 10.05, 9.75, 9.85, 2500000)
    fund_a = FundamentalDataDTO(
        ticker="AGNC", company_name="AGNC Investment Corp", sector="Real Estate (mREIT)",
        pe_ratio=11.5, pb_ratio=0.88, book_value=11.20, eps_trailing=0.85,
        dividend_yield=0.145, dividend_growth_rate=-0.02, payout_ratio=0.92,
    )
    # Hostile macro regime with elevated corporate high-yield spreads
    macro_hostile = MacroEconomicDTO(0.05, 5.80, 2.80, 4.0)
    
    engine = StrategyEngine()
    result_a = engine.evaluate_security(
        bar=bar_a, fundamentals=fund_a, macro=macro_hostile, 
        forecast_price=9.20, trend_strength=45.0, atr=0.15
    )
    print(f"Ticker: {result_a['Symbol']}")
    print(f"Action Signal: {result_a['Action Signal']}")
    print(f"Buy Range: {result_a['buyRange']}")
    print(f"Advice: {result_a['Advice']}")
    print(f"Portfolio Sizing Target: {result_a['Kelly Target'] * 100:.2f}%")
    print(f"Action Notes:\n{result_a['Strategy Explainer Notes']}")
 
    # Instance 2: High Quality Asset in Risk-On regime
    print("\n[Scenario B: Defensive Asset (e.g. JNJ) in Bull Market / Risk-On]")
    bar_b = MarketBarDTO(datetime.now(), "JNJ", 155.00, 158.00, 154.50, 157.50, 4500000)
    fund_b = FundamentalDataDTO(
        ticker="JNJ", company_name="Johnson & Johnson", sector="Healthcare",
        pe_ratio=16.5, pb_ratio=1.45, book_value=110.00, eps_trailing=9.50,
        dividend_yield=0.0310, dividend_growth_rate=0.065, payout_ratio=0.52,
    )
    macro_safe = MacroEconomicDTO(0.45, 2.50, 2.10, 4.0)

    result_b = engine.evaluate_security(
        bar=bar_b, fundamentals=fund_b, macro=macro_safe, 
        forecast_price=168.00, trend_strength=72.0, atr=2.50
    )
    print(f"\nTicker: {result_b['Symbol']}")
    print(f"Action Signal: {result_b['Action Signal']}")
    print(f"Buy Range: {result_b['buyRange']}")
    print(f"Portfolio Sizing Target: {result_b['Kelly Target'] * 100:.2f}%")
    print(f"Action Notes:\n{result_b['Strategy Explainer Notes']}")


if __name__ == "__main__":
    test_strategy_engine_runs()