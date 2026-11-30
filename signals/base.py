"""
InvestYo Quant Platform - Pluggable Signal Abstractions
======================================================
Defines the abstract base class and data transfer objects for signal modules.

CHANGE LOG
----------
- Added `xsec_percentile_ranks` to SignalContext: an optional dict mapping
  ticker -> float [0, 1] universe-relative percentile rank.  All existing
  modules ignore it (default empty dict = no-op).
- Added `pre_compute(universe_df, context)` no-op hook to SignalModule.
  Cross-sectional modules override it to compute universe-wide statistics
  once per orchestrator cycle instead of redundantly per ticker.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Dict, List, Optional
import pandas as pd

from dto_models import MarketBarDTO, FundamentalDataDTO, MacroEconomicDTO


@dataclass
class SignalContext:
    """Holds metadata and configuration objects for signal evaluation.

    Attributes
    ----------
    bar : MarketBarDTO
    fundamentals : FundamentalDataDTO
    macro : MacroEconomicDTO
    xsec_percentile_ranks : dict[str, float]
        Universe-wide cross-sectional percentile ranks keyed by ticker.
        Populated once per cycle by SignalRegistry.run_pre_compute().
        Empty dict when no cross-sectional module is active.
    multifactor_scores : dict[str, dict[str, float]]
        Per-ticker Fama-French-style factor scores keyed by ticker, each a
        dict with keys "Value_Z", "Quality_Z", "LowVol_Z", "Size_Z",
        "Multifactor_Composite", "excluded_microcap", "excluded_unknown_market_cap"
        (bools). Populated once per cycle by multifactor.pre_compute(). Empty dict when
        the multifactor module hasn't run pre_compute yet this cycle.
    """
    bar: MarketBarDTO
    fundamentals: FundamentalDataDTO
    macro: MacroEconomicDTO
    xsec_percentile_ranks: Dict[str, float] = field(default_factory=dict)
    multifactor_scores: Dict[str, Dict[str, float]] = field(default_factory=dict)
    # Per-ticker LGBM cross-sectional rank percentiles (populated by
    # LGBMRankerSignal.pre_compute; empty dict = module did not run this cycle).
    lgbm_scores: Dict[str, float] = field(default_factory=dict)
    # News sentiment scores (Tier 2.4) keyed by symbol (float in [-1, +1]).
    # Populated by NewsCatalystSignal.pre_compute(); empty when the news provider is
    # not configured or the module hasn't run this cycle.
    news_sentiment_scores: Dict[str, float] = field(default_factory=dict)
    # Next earnings dates as ISO-date strings keyed by symbol ("" = unknown).
    # Populated by NewsCatalystSignal.pre_compute() alongside news_sentiment_scores.
    earnings_dates: Dict[str, str] = field(default_factory=dict)
    # Multi-source credibility-weighted sentiment aggregate (Sentiment Pipeline
    # Phase 4), keyed by symbol, each a dict with keys
    # "credibility_weighted_sentiment", "bot_activity_ratio",
    # "aggregated_source_credibility". Populated once per cycle by
    # NewsCatalystSignal.pre_compute() from
    # HistoricalStore.get_sentiment_aggregate_by_symbol(). Empty dict when no
    # multi-source social documents exist for this trading day (distinct from
    # news_sentiment_scores, which is news-headline-only).
    sentiment_credibility_scores: Dict[str, Dict[str, float]] = field(default_factory=dict)
    # Sector-Neutral Earnings-Quality Rank (SNEQR) percentiles, keyed by
    # ticker (float in [0, 1], a within-sector-standardized composite of
    # accrual quality + gross profitability, ranked cross-sectionally).
    # Populated once per cycle by
    # SectorNeutralQualitySignal.pre_compute(); empty dict when the module
    # hasn't run pre_compute yet this cycle, when Symbol/sector columns are
    # missing, or when the accrual/gross-profitability raw inputs aren't yet
    # present in universe_df (see signals/sector_quality_rank.py).
    sector_quality_ranks: Dict[str, float] = field(default_factory=dict)
    # options_flow_sentiment field removed (step 4b, options desk archive):
    # its only reader/writer, signals/options_flow_sentiment.py, moved to
    # legacy/ -- nothing in active code touches this field any more.


@dataclass
class SignalOutput:
    """Standardized output returned by a single signal module.

    Attributes
    ----------
    score : float
        Scaled directional value in [-1.0, 1.0]. Multiplied by the module's
        configured weight in ``settings.SIGNAL_WEIGHTS`` before being added
        to the 50-point neutral base in ``SignalAggregator``.
    confidence : float
        Sizing probability / reliability metric in [0.0, 1.0]. Used by
        ``regime_multiplier`` to carry the HMM second-opinion multiplier;
        default value of 1.0 is a no-op for all other modules.
    explanation : str
        Rationale log for verbose explainer notes. Lines prefixed
        ``WARNING:`` are collected as warnings; ``DETAIL:`` as details;
        all others as score_log entries.
    meta_label_proba : float
        **Stage 4 placeholder — Lopez de Prado meta-label probability.**
        Represents the meta-model's estimated probability that this signal
        is *currently* generating a true positive (not a false positive).
        Default 1.0 is a multiplicative no-op so the field has zero
        behavioral effect until a real meta-label model is wired in.
        ``SignalAggregator.aggregate()`` collects this across all active
        modules and returns ``meta_label_composite`` (geometric mean of
        active modules' ``meta_label_proba`` values); ``StrategyEngine``
        then multiplies the final Kelly Target by it. When all modules
        return 1.0, ``meta_label_composite = 1.0`` and sizing is unchanged.
    """
    score: float           # Scaled value in [-1.0, 1.0]
    confidence: float      # Sizing probability/reliability metric in [0.0, 1.0]
    explanation: str       # Rationale log for verbose explainer notes
    meta_label_proba: float = 1.0  # Stage 4 meta-label placeholder (default=1.0, no-op)


class SignalModule(ABC):
    """Abstract base class for all signal modules in the strategy engine.

    Per-ticker hook
    ---------------
    ``compute(row, context)`` — called once per ticker per cycle.

    Cross-sectional hook (optional override)
    ----------------------------------------
    ``pre_compute(universe_df, context)`` — called **once per cycle** before
    the per-ticker loop.  Default is a no-op.  Override in cross-sectional
    modules (e.g. CrossSectionalMomentumSignal) to compute universe-wide
    statistics and store them in ``context.xsec_percentile_ranks``.
    """

    name: str = ""
    required_features: List[str] = []
    
    # Meta-labeling schema definitions (read by ml/forecast_backfill.py).
    # Subclasses should override these if they support meta-labeling training.
    # meta_label_features: which of the engine's computed technical columns
    # this strategy trains/infers its meta-labeler on. Empty (the default)
    # means "not meta-labeling-enabled" -- the backfiller skips it entirely.
    meta_label_features: List[str] = []
    # meta_label_horizons: the specific horizon set this strategy predicts
    # for, IF it needs one different from whatever horizons the caller
    # requested (AgenticForecastBackfiller's own `horizons` param, itself
    # sourced from settings.FORECAST_BACKFILL_HORIZONS). Default is None --
    # "no override" -- not a concrete list, deliberately: a concrete default
    # here would silently shadow every caller-requested horizon set for
    # every module that doesn't customize it (which was, in practice, every
    # module), since a present class attribute always wins over a caller's
    # explicit request in the `getattr(module, "meta_label_horizons",
    # self.horizons)` read pattern the backfiller uses. Only set this when a
    # strategy genuinely needs specific horizons regardless of what's asked.
    meta_label_horizons: Optional[List[int]] = None

    def is_active_in_regime(self, macro: MacroEconomicDTO) -> bool:
        """Whether this module should contribute to the aggregate score this cycle.

        Default implementation is always-active (True) — most signals (macro
        regime, valuation, momentum, etc.) are regime-agnostic by design; the
        macro regime itself is already a separate signal input. Override this
        in regime-fragile modules (e.g. RSI(2) mean reversion) to return False
        during RISK-OFF conditions, where the strategy's edge is known to
        degrade or invert (see signals/rsi2_mean_reversion.py).

        Parameters
        ----------
        macro : MacroEconomicDTO
            Current-cycle macro context (``market_regime``, ``vix``, ``killSwitch``).

        Returns
        -------
        bool
            False suppresses this module's contribution entirely for this cycle
            (SignalAggregator skips both its score and its explanation lines).
        """
        return True

    def pre_compute(
        self,
        universe_df: pd.DataFrame,
        context: SignalContext,
    ) -> None:
        """Pre-compute universe-wide statistics before the per-ticker loop.

        Default implementation is a no-op.  Cross-sectional modules override
        this to populate ``context.xsec_percentile_ranks`` in one vectorized
        pass over the full universe DataFrame.

        Parameters
        ----------
        universe_df : pd.DataFrame
            One row per ticker with at least a ``Symbol`` column and any
            features needed for cross-sectional ranking (e.g. ``XSec_12_1M``).
        context : SignalContext
            Shared context object whose ``xsec_percentile_ranks`` dict will be
            mutated in-place.
        """

    def compute_vectorized(self, df: pd.DataFrame, context: SignalContext) -> pd.DataFrame:
        """Executes signal calculation logic in bulk across a universe DataFrame.

        Default implementation falls back to calling the scalar `compute()` method
        row-by-row. Modules that can be vectorized should override this method
        to perform pandas/numpy operations directly.

        Parameters
        ----------
        df : pd.DataFrame
            One row per ticker containing all indicator features.
        context : SignalContext
            Global macro, market, and fundamental data (and xsec ranks).

        Returns
        -------
        pd.DataFrame
            DataFrame with the same index as `df`, and columns:
            ['score', 'confidence', 'explanation', 'meta_label_proba']
        """
        results = df.apply(lambda row: self.compute(row, context), axis=1)
        # Convert list of SignalOutput objects into a DataFrame
        return pd.DataFrame([
            {
                "score": r.score,
                "confidence": r.confidence,
                "explanation": r.explanation,
                "meta_label_proba": r.meta_label_proba
            } for r in results
        ], index=df.index)

    # sleeve_note: one line, set only by a module whose score is NOT a
    # stock-picking ranking by design (a market-level overlay, a sizing
    # carrier, a risk penalty). The module paper sleeves
    # (execution/module_sleeves.py) append it to a skip reason so the report
    # says why that sleeve does not trade. It never changes a score or a
    # selection: a module that does rank names positively still trades.
    sleeve_note: str = ""

    def unscored_reason(self) -> Optional[str]:
        """Why this module measured nothing in its last ``pre_compute``, or
        None (the default: no cycle-level reason known).

        Read only by ``pipeline/production_steps.py::_publish_module_scores``
        when every output of the module this cycle was a missing-input
        placeholder (``is_missing_input``), so the module paper sleeves can
        name the cause instead of a bare "no scores". Scoring never calls it.
        """
        return None

    def is_missing_input(self, ticker: str, output: "SignalOutput") -> bool:
        """True when ``output`` is this module's neutral placeholder for a
        ticker whose input was missing this cycle, not a measured score.

        Several modules return a finite ``score=0.0`` when their input is
        missing (the aggregator then adds nothing, which is the intended
        scoring behaviour). That 0.0 is not a score, so the per-module score
        panel (``signal_module_scores_daily``, ranked by the dynamic-weights
        IC) and the module paper sleeves must not record it:
        ``pipeline/production_steps.py::_module_score_rows`` asks this hook
        and drops the row. Scoring never calls it, so final scores do not
        depend on it.

        Each module answers from the marker its own missing-input branch
        already sets (a confidence that only that branch emits, or its
        reason string). Default ``False``: no known marker, keep the row.
        """
        return False

    def compute_batch_xsec(self, ranks_wide: pd.DataFrame) -> Optional[pd.DataFrame]:
        """Optional vectorized fast path used ONLY by the historical-backfill
        replay (ml/forecast_backfill.py's ``_run_cross_sectional_module``).

        Given a Date x Ticker wide DataFrame of pre-computed cross-sectional
        percentile ranks (the same value ``pre_compute()`` would derive
        per-date from ``XSec_12_1M``, just batched across every date at
        once), return a Date x Ticker wide DataFrame of ``score`` in ONE
        vectorized call instead of once per (date, ticker) via
        ``pre_compute()``/``compute()``. Return ``None`` (the default) to
        keep the existing per-date ``pre_compute()``/per-ticker ``compute()``
        replay -- every module that doesn't implement this keeps working
        exactly as before.

        Parameters
        ----------
        ranks_wide : pd.DataFrame
            Date-indexed, Ticker-columned percentile ranks in [0, 1] (NaN
            wherever a ticker had no valid cross-sectional input that date).

        Returns
        -------
        Optional[pd.DataFrame]
            Date x Ticker wide DataFrame of ``score``, or ``None`` if this
            module has no vectorized fast path.
        """
        return None

    @abstractmethod
    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        """Executes signal calculation logic on a single security observation.

        Parameters
        ----------
        row : pd.Series
            Indicator features for this ticker.
        context : SignalContext
            Global macro, market, and fundamental data (and xsec ranks).

        Returns
        -------
        SignalOutput
            Score, confidence, and explanation.
        """
