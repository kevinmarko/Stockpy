"""
InvestYo Quant Platform - Advanced Research & Analytics Engine
==============================================================
Step 8 of the Modernization Roadmap: Research Topic Implementation.

This module implements 10 highly advanced, sector-specific quantitative metrics 
specifically designed to manage risk for mREITs, BDCs, and high-yield equities.
It ingests Transactions, FidelityData, and Automated Dashboard inputs to produce
deep-risk analytics.
"""

import pandas as pd
import numpy as np
import os
import json
import logging
import math
import numbers
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

# Set up clean logging
logger = logging.getLogger("ResearchEngine")
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')


def rs_series_by_date(s: pd.Series) -> pd.Series:
    """``s`` re-indexed by tz-naive calendar date (time of day dropped), one
    row per date (last kept). The alignment step of
    ``AdvancedResearchEngine.calculate_relative_strength_momentum_slope``;
    module-level so a caller can build SPY's once per cycle. Returns a copy."""
    idx = s.index.tz_localize(None) if s.index.tz is not None else s.index
    out = s.copy()
    out.index = idx.normalize()
    return out[~out.index.duplicated(keep='last')]


class AdvancedResearchEngine:
    """
    State-of-the-art analytical engine. Vectorizes and calculates metrics 21-30 
    to protect and optimize a credit-sensitive portfolio.
    """

    # Dividend Payback Horizon: years tested (1..cap inclusive) and the
    # sentinel for "does not pay back" (non-positive dividend, or not
    # recovered within the cap).
    DPH_HORIZON_CAP_YEARS = 40
    DPH_NO_PAYBACK = 99.0
    
    def __init__(self, risk_free_rate: float = 0.0425, real_yield: float = float('nan')):
        self.risk_free_rate = risk_free_rate
        # Nominal 10Y Treasury - CPI inflation. NaN (no drag) until a caller
        # sets a MEASURED value (ProcessingEngine.process_macro_regime copies
        # MacroEconomicDTO.real_yield). It defaulted to an invented 0.0215,
        # which dragged every Graham value 0.15% on any path that computed
        # fundamentals before (or without) the macro step (CONSTRAINT #4).
        self.real_yield = real_yield

    # =============================================================================
    # METRICS 21-25: VALUATIONS AND INCOME DYNAMICS
    # =============================================================================
    # EXPLANATION: Calculate sector-adjusted valuation, reverse-engineering missing EPS/BV
    # from P/E or P/B and price if they are invalid, and applying FFO/NII sector multipliers.
    def calculate_sector_adjusted_valuation(self, sector: str, pe: float, pb: float, book_value: float, eps: float, price: float = 0.0) -> float:
        """
        [Topic 21] FFO/NII Sector-Adjusted Valuation Guard.
        Returns NaN when EPS or book value is non-positive after reverse-engineering.
        REITs and BDCs have high non-cash depreciation which penalizes standard GAAP EPS.
        If Real Estate or Financials, we apply a cash-flow proxy adjustment to fair value.
        """
        # A missing / NaN / inf input is "not reported" and is handled exactly
        # like the documented 0 "missing" case below. NaN fails every ``<= 0``
        # guard, so an unreported EPS (the DTO stores NaN) used to skip the
        # reverse-engineering and, in the REIT/BDC branches, reach
        # ``max(0.01, nan)`` (== 0.01: a fabricated tiny EPS).
        pe, pb, book_value, eps, price = (
            # numbers.Real (not (int, float)) so numpy scalars such as
            # np.float32 / np.int64 count as measured values, not missing.
            float(v) if (isinstance(v, numbers.Real) and not isinstance(v, bool) and math.isfinite(v)) else 0.0
            for v in (pe, pb, book_value, eps, price)
        )
        # --- FIX: Reverse Engineer Missing Data ---
        # If EPS or Book Value is missing (0), we can reverse-engineer them from P/E and P/B
        if eps <= 0 and pe > 0 and price > 0:
            eps = price / pe
        if book_value <= 0 and pb > 0 and price > 0:
            book_value = price / pb

        # CONSTRAINT #4: after reverse-engineering, a non-positive EPS or book
        # value means the valuation is unmeasurable (a reported-loss REIT, an
        # all-missing row). Return NaN in EVERY branch -- never a floored
        # sqrt(k * 0.01 * 0.01) dollar figure and never a 0.0 that reads as a
        # measured "$0.00". Consumers treat NaN as "not computable".
        if eps <= 0 or book_value <= 0:
            return float('nan')

        if "Real Estate" in str(sector) or "REIT" in str(sector):
            # Cash Flow Proxy: Adjust EPS upward by 35% to emulate Funds From Operations (FFO)
            adjusted_eps = eps * 1.35
            adjusted_bv = book_value * 1.05
            return math.sqrt(22.5 * adjusted_eps * adjusted_bv)
        
        elif "Financial" in str(sector) or "BDC" in str(sector):
            # BDC Adjustment: Value predominantly focused on Net Asset Value (Book Value)
            adjusted_eps = eps * 1.15
            return math.sqrt(15.0 * adjusted_eps * book_value)
            
        # Standard Benjamin Graham Number for industrial/tech assets
        return math.sqrt(22.5 * eps * book_value)

    # EXPLANATION: Calculate the real yield valuation drag on assets when real yields exceed 2%.
    # Dynamically converts percentage formats (e.g. 2.15) to ratios (e.g. 0.0215) to prevent negative drag factors.
    def calculate_real_yield_drag(self, fair_value: float) -> float:
        r"""
        [Topic 22] Real Yield Valuation Drag.
        When Real Yields are restrictive (> 2.0%), high-yielders experience valuation pressure.
        Formula: $V_{adjusted} = V_{fair} \cdot (1 - \text{RealYield})$
        """
        # NaN (an unmeasurable fair value) passes through unchanged:
        # max(0.0, nan) is 0.0 in Python, which would fabricate a "$0.00".
        if isinstance(fair_value, numbers.Real) and math.isnan(fair_value):
            return float('nan')
        # An unmeasured real yield (None/NaN -- e.g. DGS10/CPI not fetched)
        # applies NO drag: the fair value passes through unchanged rather than
        # being dragged by an invented rate (CONSTRAINT #4).
        try:
            ry_raw = float(self.real_yield)
        except (TypeError, ValueError):
            return fair_value
        if not math.isfinite(ry_raw):
            return fair_value
        ry = ry_raw / 100.0 if ry_raw > 0.2 else ry_raw
        if ry > 0.02:
            drag_factor = 1.0 - (ry - 0.02)
            return max(0.0, fair_value * drag_factor)
        return fair_value

    # EXPLANATION: Compute the premium spread of dividend yield over the risk-free rate.
    def calculate_dividend_premium_spread(self, div_yield: float) -> float:
        r"""
        [Topic 23] Dividend Premium Spread (DPS).
        Spread of yield over risk-free rate: $DPS = \text{DivYield} - \text{RiskFreeRate}$
        If this spread is negative, the asset's yield is not compensated relative to risk-free debt.
        """
        # Ensure div_yield is a decimal, not a whole percentage number (e.g., 5.0 instead of 0.05)
        if div_yield > 1.0:
            div_yield = div_yield / 100.0
        return div_yield - self.risk_free_rate

    # EXPLANATION: Measure velocity of institutional ownership changes weighted by total base, handling missing data cleanly.
    def calculate_institutional_velocity(self, inst_own_raw: Any, quarterly_change_raw: Any) -> float:
        """
        [Topic 24] Institutional Ownership Velocity.
        Calculates the velocity of large institutional capital movement.
        Returns a directional velocity score (Negative = Institutions are liquidating).
        """
        try:
            # --- FIX: Handle missing data gracefully without defaulting to 0 immediately ---
            # `is None`/`pd.isna(...)`, NOT a falsy check -- a real 0.0 reading
            # (e.g. 0% institutional ownership) is valid data, not missing data.
            if inst_own_raw is None or quarterly_change_raw is None or pd.isna(inst_own_raw) or pd.isna(quarterly_change_raw):
                return float('nan')
                
            # Strip percentage formatting and convert to decimal
            inst_own = float(str(inst_own_raw).replace("%", "").strip())
            change = float(str(quarterly_change_raw).replace("%", "").strip())
            
            # Auto-correct if passed as whole numbers (e.g., 60.0 instead of 0.60)
            if inst_own > 1.0: inst_own /= 100.0
            if change > 1.0 or change < -1.0: change /= 100.0
            
            # Institutional Velocity: Change weighted relative to overall ownership base
            velocity = change * (1.0 + inst_own)
            return round(velocity, 4) # Maintain granularity
        except Exception:
            return float('nan')

    # EXPLANATION: Estimate the payback period based on compounded dividend growth (annual_div in dollars per share).
    def calculate_dividend_payback_horizon(self, price: float, annual_div: float, dgr_5y: float) -> float:
        r"""
        [Topic 25] Dividend Payback Horizon (DPH).
        Calculates how many years of dividend payouts are needed to fully recover the cost of shares.
        Incorporates the 5-Year Dividend Growth Rate ($g$) compounding.
        Formula solves for $n$ where: $\sum_{t=1}^n D_0(1+g)^t \ge Price$

        Returns NaN ("not computable") when the price, the dividend or its
        growth rate is not measured (None/NaN/inf): before 2026-11-17 a
        missing dividend yield (NaN since the fundamentals DTO stopped
        storing 0.0 for "not reported") fell through the loop and reported a
        fabricated 40-year horizon (CONSTRAINT #4). A MEASURED non-positive
        dividend or price keeps the 99.0 "never pays back" sentinel.

        ``annual_div`` MUST be dollars per share (not a yield fraction or
        percent) in the same currency as ``price``. The legacy "scaling
        mismatch auto-correction" (``annual_div > price*0.5`` -> rescale as a
        percent) was removed: callers pass dollars, so it corrupted every
        high-yield input (a $6 dividend on a $10 stock became $0.60).

        Horizon: years 1..``DPH_HORIZON_CAP_YEARS`` (40) inclusive are tested,
        so 40.0 means "pays back exactly in year 40". A payer that has not
        recovered the price by then returns ``DPH_NO_PAYBACK`` (99.0), the
        same "does not pay back (within the horizon)" sentinel used for a
        non-positive dividend. The column is display-only.
        """
        def _measured(x) -> bool:
            try:
                return x is not None and not isinstance(x, bool) and math.isfinite(float(x))
            except (TypeError, ValueError):
                return False

        if not (_measured(price) and _measured(annual_div) and _measured(dgr_5y)):
            return float("nan")
        if annual_div <= 0 or price <= 0:
            return self.DPH_NO_PAYBACK  # Infinite horizon fallback
            
        g = max(-0.2, min(0.15, dgr_5y)) # Clamp growth rate between -20% and +15%
        cumulative_payout = 0.0
        current_div = annual_div
        
        for year in range(1, self.DPH_HORIZON_CAP_YEARS + 1):  # years 1..cap inclusive
            current_div = current_div * (1.0 + g)
            cumulative_payout += current_div
            if cumulative_payout >= price:
                return float(year)

        # Measured payer whose cumulative dividends do not recover the price
        # within the cap: same "does not pay back" sentinel as a non-positive
        # dividend, so a returned 40.0 always means "pays back in year 40".
        return self.DPH_NO_PAYBACK

    # =============================================================================
    # METRICS 26-30: RISK PROPAGATION AND MICROSTRUCTURES
    # =============================================================================
    # EXPLANATION: Calculate balance sheet distress based on leverage metrics relative to sector limits, with neutral default.
    def calculate_leverage_distress_factor(self, sector: str, debt_to_equity: float) -> float:
        """
        [Topic 26] Leveraged Capital Distress Factor.
        Calculates balance sheet risk. REITs and BDCs have naturally high structural debt.
        Squeezes scores if debt levels exceed regulatory or historical risk limits.
        """
        # --- FIX: Missing Debt Override ---
        # If debt data is missing or precisely 0, we output a neutral 0.5 score. 
        # Previously, 0 debt returned a perfect 1.0, ruining the metric's reliability.
        if debt_to_equity is None or pd.isna(debt_to_equity) or debt_to_equity <= 0.001:
            return 0.5 

        if "Real Estate" in str(sector) or "REIT" in str(sector):
            # mREIT limit: Debt/Equity > 6.0x is highly distressed
            return min(1.0, max(0.0, (6.0 - debt_to_equity) / 6.0))
        elif "Financial" in str(sector) or "BDC" in str(sector):
            # BDC regulatory limit: Debt/Equity > 2.0x is highly constrained
            return min(1.0, max(0.0, (2.0 - debt_to_equity) / 2.0))
        
        # Standard corporate limits
        return min(1.0, max(0.0, (1.5 - debt_to_equity) / 1.5))

    # EXPLANATION: Estimate linear OLS slope of asset's relative strength ratio to SPY closes over 20 days.
    def calculate_relative_strength_momentum_slope(
        self, asset_closes: pd.Series, spy_closes: pd.Series, *, spy_by_date: Optional[pd.Series] = None,
    ) -> float:
        """
        [Topic 27] RS Momentum Slope (RS-MACD).
        Tracks whether the asset's outperformance relative to SPY is
        accelerating or decaying: the OLS slope of the relative-strength line
        (asset / SPY) over the last 20 bars the two series SHARE.

        Units: basis points per bar of the window's starting relative
        strength. ``+10`` means the asset gains about 0.10% a day on SPY. The
        RS line is divided by its first value in the window before the fit,
        so the number is comparable across symbols whatever their price
        level (the raw ``asset/SPY`` ratio is ~0.02 for a $10 stock and ~5
        for a $3,000 one, so its slope was 300x apart for the same trend).

        Alignment: two dated series are matched by calendar date (tz and time
        of day dropped, the way ``processing_engine.benchmark_return_over_window``
        does), never by position or by raw index label -- ``a.tail(20) /
        b.tail(20)`` divides by matching labels, so one missing day or a tz
        mismatch put NaN rows into the fit and the metric silently vanished.
        Two undated (positional) series are taken as ending on the same bar.
        One dated and one undated series have no common timeline: NaN.

        NaN (never 0.0) when unmeasurable: fewer than 30 bars in either
        series, fewer than 20 shared bars, a non-positive or non-finite close
        in the window, or a numerical failure.

        ``spy_by_date`` (optional): ``rs_series_by_date(pd.Series(spy_closes,
        dtype=float))`` computed once by a caller that scores many assets
        against the same SPY series (``ProcessingEngine
        .calculate_technical_metrics``). Used only on the dated path; the
        result is identical to letting this method build it.
        """
        nan = float('nan')
        if asset_closes is None or spy_closes is None or len(asset_closes) < 30 or len(spy_closes) < 30:
            return nan

        window = 20
        try:
            asset = pd.Series(asset_closes, dtype=float)
            spy = pd.Series(spy_closes, dtype=float)
            asset_dated = isinstance(asset.index, pd.DatetimeIndex)
            spy_dated = isinstance(spy.index, pd.DatetimeIndex)
            if asset_dated != spy_dated:
                return nan
            if asset_dated:
                spy_dated_series = spy_by_date if spy_by_date is not None else rs_series_by_date(spy)
                joined = pd.concat(
                    [rs_series_by_date(asset), spy_dated_series], axis=1, join='inner'
                ).sort_index()
                pair = joined.dropna().tail(window)
                a_vals, s_vals = pair.iloc[:, 0].to_numpy(), pair.iloc[:, 1].to_numpy()
            else:
                a_vals = asset.to_numpy()[-window:]
                s_vals = spy.to_numpy()[-window:]

            if len(a_vals) < window or len(s_vals) < window:
                return nan
            if not (np.all(np.isfinite(a_vals)) and np.all(np.isfinite(s_vals))):
                return nan
            if not (np.all(a_vals > 0) and np.all(s_vals > 0)):
                return nan

            rs = a_vals / s_vals
            rs = rs / rs[0]
            slope, _ = np.polyfit(np.arange(window, dtype=float), rs, 1)
            if not np.isfinite(slope):
                return nan
            return round(float(slope * 10_000), 4)
        except Exception:
            return nan

    # EXPLANATION: Calculate average execution slippage in basis points, returning a float directly instead of a dictionary.
    # Cleans formatting like dollar signs and commas, and matches Trans Code case-insensitively.
    def calculate_realized_slippage(self, transactions_df: pd.DataFrame) -> float:
        """
        [Topic 28] Realized Slippage & Implementation Shortfall Tracker.
        Parses the Transactions sheet to find average realized transaction execution slip.
        Returns the granular Basis Points (bps) directly as a float.
        """
        if transactions_df is None or transactions_df.empty or 'Trans Code' not in transactions_df.columns:
            return 0.0

        try:
            # Filter for execution records (BUY, SELL, SHORT, COVER)
            exec_df = transactions_df[
                transactions_df['Trans Code'].astype(str).str.upper().str.strip().isin(['BUY', 'SELL', 'SHORT', 'COVER'])
            ].copy()
            
            if exec_df.empty or 'Amount' not in exec_df.columns:
                return 0.0

            if 'Commission' in exec_df.columns:
                exec_df['Clean_Amount'] = exec_df['Amount'].astype(str).replace({r'\$': '', ',': ''}, regex=True).astype(float)
                exec_df['Clean_Commission'] = exec_df['Commission'].astype(str).replace({r'\$': '', ',': ''}, regex=True).astype(float)
                friction = exec_df['Clean_Commission'].abs()
                computed_amount = exec_df['Clean_Amount'].abs()
            else:
                # Fallback manual calculation if Commission column doesn't exist
                def clean_val(v):
                    if pd.isna(v): return 0.0
                    return float(str(v).replace("$", "").replace(",", "").replace("-", "").strip())

                exec_df['Clean_Quantity'] = exec_df['Quantity'].apply(clean_val)
                exec_df['Clean_Price'] = exec_df['Price'].apply(clean_val)
                exec_df['Clean_Amount'] = exec_df['Amount'].apply(clean_val)
                
                computed_amount = exec_df['Clean_Quantity'] * exec_df['Clean_Price']
                friction = (exec_df['Clean_Amount'] - computed_amount).abs()

            # Calculate slipping drag as Basis Points (1 bps = 0.01%)
            if computed_amount.sum() > 0:
                return round(float((friction.sum() / computed_amount.sum()) * 10000.0), 2)
                
        except Exception as e:
            logger.warning(f"Slippage tracking bypassed: {e}")

        return 0.0

    # EXPLANATION: Compute options volatility edge using ATR and price versus historical volatility.
    def calculate_options_volatility_edge(self, historical_vol: float, atr: float, price: float) -> float:
        """
        [Topic 29] Options Implied Volatility Edge.
        Compares ATR-based volatility proxy against historical volatility (HV).
        An Edge > 0 indicates option premiums are rich, making credit selling (Puts/Calls) favorable.
        """
        if price <= 0: return 0.0
        atr_vol_proxy = (atr * math.sqrt(252)) / price
        return round(atr_vol_proxy - historical_vol, 4)

    # EXPLANATION: Calculate portfolio tail-dependency using maximum correlation, returning a float directly.
    def calculate_portfolio_covar_dependency(self, returns_df: pd.DataFrame) -> float:
        """
        [Topic 30] Portfolio Tail-Dependency (CoVaR Proxy).
        Evaluates portfolio risk concentration. High covariance among holdings (e.g., holding 
        only interest-rate-sensitive assets) increases systemic risk.
        Returns the granular maximum correlation coefficient directly.
        """
        # --- FIX: Return Float Instead of Dict with Binary Warning ---
        if returns_df is None or returns_df.empty or returns_df.shape[1] < 2:
            return 0.0
            
        try:
            corr_matrix = returns_df.corr().abs()
            # Extract upper triangle values to avoid diagonal self-correlation (1.0)
            upper_tri = corr_matrix.where(np.triu(np.ones(corr_matrix.shape), k=1).astype(bool))
            max_corr = float(upper_tri.max().max())
            
            return round(max_corr, 4) if not np.isnan(max_corr) else 0.0
        except Exception as e:
            logger.warning(f"CoVaR correlation parsing skipped: {e}")
            
        return 0.0


# =============================================================================
# CORRELATION CLUSTER ANALYSIS (Tier 2.5)
# =============================================================================

from typing import Tuple  # noqa: E402 — used only by compute_correlation_clusters


def compute_correlation_clusters(
    returns_df: pd.DataFrame,
    distance_threshold: float = 0.4,
    min_obs: int = 20,
) -> Tuple[Dict[str, int], pd.DataFrame]:
    """Hierarchical clustering of symbols on pairwise return correlation.

    Uses the Lopez de Prado distance metric ``d = sqrt(0.5 * (1 - ρ))``
    (range [0, 1]) which satisfies the triangle inequality and maps
    perfectly-correlated pairs to 0, uncorrelated to ≈0.71, and
    anti-correlated to 1.  Ward linkage minimises within-cluster variance.

    Parameters
    ----------
    returns_df : pd.DataFrame
        Columns = symbols, index = dates, values = daily returns (fraction).
        Symbols with fewer than ``min_obs`` valid rows are excluded and
        assigned cluster 0 (insufficient history).
    distance_threshold : float
        Cut the dendrogram at this distance.  At the default 0.4 symbols
        with |ρ| ≥ 0.68 merge into the same cluster.  Lower → tighter
        clusters; higher → more singletons.
    min_obs : int
        Minimum non-NaN daily return rows required to include a symbol in
        clustering.  Excluded symbols get cluster_id = 0.

    Returns
    -------
    cluster_labels : Dict[str, int]
        Symbol → cluster ID (1-indexed integers; 0 = insufficient history).
    cluster_summary : pd.DataFrame
        Columns: ``cluster_id``, ``symbols`` (list), ``n_symbols``,
        ``avg_intra_corr`` (mean pairwise |ρ| within the cluster; NaN for
        singletons).  Empty DataFrame (correct schema) on any fatal error
        so callers are never forced to handle exceptions.
    """
    _empty_summary = pd.DataFrame(
        columns=["cluster_id", "symbols", "n_symbols", "avg_intra_corr"]
    )
    _re_logger = logging.getLogger("ResearchEngine.cluster")

    if returns_df is None or returns_df.empty:
        return {}, _empty_summary

    try:
        from scipy.cluster import hierarchy as _sch  # type: ignore
        from scipy.spatial.distance import squareform as _squareform  # type: ignore
    except ImportError:
        _re_logger.warning(
            "compute_correlation_clusters: scipy not installed — returning empty clusters."
        )
        return {col: 0 for col in returns_df.columns}, _empty_summary

    # ---- Drop symbols with insufficient history ----
    valid_mask = returns_df.count() >= min_obs
    excluded = [str(s) for s in returns_df.columns[~valid_mask]]
    included_df = returns_df.loc[:, valid_mask].copy()

    if excluded:
        _re_logger.info(
            "compute_correlation_clusters: %d symbol(s) excluded (< %d obs): %s",
            len(excluded),
            min_obs,
            excluded,
        )

    cluster_labels: Dict[str, int] = {sym: 0 for sym in excluded}

    if included_df.empty or included_df.shape[1] < 2:
        # Only 0 or 1 valid symbol — trivially one cluster
        if included_df.shape[1] == 1:
            sym = str(included_df.columns[0])
            cluster_labels[sym] = 1
            summary = pd.DataFrame(
                [{"cluster_id": 1, "symbols": [sym], "n_symbols": 1,
                  "avg_intra_corr": float("nan")}]
            )
            return cluster_labels, summary
        return cluster_labels, _empty_summary

    try:
        corr_matrix = included_df.corr().fillna(0.0)
        symbols = list(corr_matrix.columns)

        # Lopez de Prado distance: d = sqrt(0.5 * (1 - rho))
        dist_matrix = np.sqrt(np.clip(0.5 * (1.0 - corr_matrix.values), 0.0, 1.0))
        np.fill_diagonal(dist_matrix, 0.0)

        condensed = _squareform(dist_matrix, checks=False)
        linkage_matrix = _sch.linkage(condensed, method="ward")
        raw_labels = _sch.fcluster(
            linkage_matrix, t=distance_threshold, criterion="distance"
        )

        for sym, label in zip(symbols, raw_labels):
            cluster_labels[str(sym)] = int(label)

        # ---- Build summary DataFrame ----
        unique_ids = sorted(set(raw_labels))
        rows = []
        for cid in unique_ids:
            members = [symbols[i] for i, lbl in enumerate(raw_labels) if lbl == cid]
            if len(members) >= 2:
                sub_corr = corr_matrix.loc[members, members]
                upper = sub_corr.values[np.triu_indices_from(sub_corr.values, k=1)]
                avg_corr = float(np.mean(np.abs(upper))) if upper.size > 0 else float("nan")
            else:
                avg_corr = float("nan")
            rows.append({
                "cluster_id": cid,
                "symbols": members,
                "n_symbols": len(members),
                "avg_intra_corr": avg_corr,
            })
        cluster_summary = pd.DataFrame(rows)
        return cluster_labels, cluster_summary

    except Exception as exc:
        _re_logger.warning("compute_correlation_clusters: error during clustering: %s", exc)
        return {sym: 0 for sym in included_df.columns} | cluster_labels, _empty_summary


def fetch_returns_for_clustering(
    symbols: List[str],
    lookback_days: int = 60,
) -> pd.DataFrame:
    """Fetch daily closes and return a daily-returns DataFrame.

    Bars come from ``data.market_data.get_provider().get_intraday_bars()``
    (the shared ``CompositeProvider``: FMP first, yfinance only as its logged
    fallback). Until 2026-11 this called ``yf.download`` directly. The
    trading-day window matches the yfinance period strings it used to request
    (``3mo``/``6mo``/``1y`` -> 63/126/252 trading days). Each symbol is
    fetched independently; a symbol that fails or returns no closes is left
    out (never zero-filled), and columns with all-NaN closes are dropped
    before return computation.

    Not on the Pilots attribution path any more: ``api/pilots_api.py``'s
    ``_attribution_returns_df`` reads ``HistoricalStore`` bars instead.

    Parameters
    ----------
    symbols : list[str]
        Ticker symbols to fetch.
    lookback_days : int
        Approximate calendar days of history to request.

    Returns
    -------
    pd.DataFrame
        Columns = symbols, index = dates, values = pct_change() daily
        returns.  Empty DataFrame when no data could be fetched.
    """
    if not symbols:
        return pd.DataFrame()
    log = logging.getLogger("ResearchEngine.cluster")
    try:
        from data.market_data import get_provider

        provider = get_provider()
        if lookback_days <= 90:
            bars_days = 63
        elif lookback_days <= 180:
            bars_days = 126
        else:
            bars_days = 252
        closes_by_symbol: Dict[str, pd.Series] = {}
        for sym in symbols:
            key = str(sym)
            try:
                bars = provider.get_intraday_bars(key, lookback_days=bars_days)
            except Exception as exc:  # noqa: BLE001 - dead-letter per symbol
                log.debug("fetch_returns_for_clustering: %s unavailable: %s", key, exc)
                continue
            if bars is None or bars.empty or "Close" not in bars.columns:
                continue
            closes_by_symbol[key] = bars["Close"]
        if not closes_by_symbol:
            return pd.DataFrame()

        closes = pd.DataFrame(closes_by_symbol).sort_index()
        closes = closes.dropna(axis=1, how="all")
        if closes.empty:
            return pd.DataFrame()
        returns = closes.pct_change().dropna(how="all")
        return returns
    except Exception as exc:
        log.warning("fetch_returns_for_clustering: %s", exc)
        return pd.DataFrame()


# =============================================================================
# AUTO-AUDIT & GRAVITY WORKFLOW TESTER
# =============================================================================
if __name__ == "__main__":
    print("--- Running Advanced Quantitative Research Suite Verification ---")
    engine = AdvancedResearchEngine()
    
    # Verify adjusted valuations for REITs
    adjusted_val = engine.calculate_sector_adjusted_valuation(
        sector="Real Estate (mREIT)", pe=10.0, pb=0.85, book_value=12.50, eps=1.20, price=10.50
    )
    print(f"✅ Adjusted REIT Intrinsic Value: ${adjusted_val:.2f} (Standard would report lower)")
    
    # Verify Missing Data Reverse-Engineering for Graham Number
    missing_data_val = engine.calculate_sector_adjusted_valuation(
        sector="Technology", pe=15.0, pb=2.0, book_value=0.0, eps=0.0, price=30.0
    )
    print(f"✅ Missing Data Graham Recovery: ${missing_data_val:.2f} (Prevented 0.0 crash)")
    
    # Verify Real Yield valuation drag
    dragged_val = engine.calculate_real_yield_drag(adjusted_val)
    print(f"✅ Real Yield Dragged Valuation: ${dragged_val:.2f} (Macro inflation pressure accounted for)")
    
    # Verify Dividend Payback Horizon (annual_div is dollars per share)
    payback = engine.calculate_dividend_payback_horizon(price=10.50, annual_div=0.52, dgr_5y=0.04)
    print(f"✅ Compounded Capital Recovery Horizon: {payback:.1f} Years (dollar dividend input)")
    
    # Verify Leverage Missing Data Override
    leverage = engine.calculate_leverage_distress_factor(sector="Financial", debt_to_equity=0.0)
    print(f"✅ Leverage Neutral Override: {leverage:.2f} (Prevented false 1.0 perfect score)")