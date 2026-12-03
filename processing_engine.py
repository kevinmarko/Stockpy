"""Vectorized fundamental valuations (Graham Number, Gordon Fair Value) and technical indicators (RSI, MACD, Aroon, ATR, SMA, rolling beta, multifactor raw inputs). All math is expressed as pandas/numpy vector operations (no per-row loops) and is verified lookahead-free; fundamentals are optionally served from the HistoricalStore cache."""

# =============================================================================
# MODULE: COMPUTATIONAL CORE
# File: processing_engine.py
# Description: Handles Technical Analysis, Fundamental Valuations, and Risk.
#              Merges disparate data sources into a unified Schema-compliant DataFrame.
# =============================================================================

import pandas as pd
import numpy as np
try:
    import pandas_ta as ta  # type: ignore
except ImportError:
    import pandas_ta_classic as ta

import logging
import math
import time
from datetime import date, datetime
from typing import Dict, Optional

from dto_models import FundamentalDataDTO, MacroEconomicDTO
from research_engine import AdvancedResearchEngine, rs_series_by_date

# --- CONFIGURATION IMPORT ---
from config import COLUMN_SCHEMA, get_internal_keys
from settings import settings


from numeric_utils import finite_or_none as _finite_or_none  # shared finite-number helper (one implementation; 2026-11-19)


from numeric_utils import finite_or_nan as _finite_or_nan  # shared finite-number helper (one implementation; 2026-11-19)


def _naive_datetime_index(index) -> Optional[pd.DatetimeIndex]:
    """``index`` as tz-naive calendar DATES (wall-clock date kept, time of
    day dropped), or None when it is not a DatetimeIndex. These are daily
    bars: a tz-aware frame, or one stamped with a fetch time of day
    (MockDataEngine), must still match another frame's bar for the same
    trading day."""
    if not isinstance(index, pd.DatetimeIndex):
        return None
    naive = index.tz_localize(None) if index.tz is not None else index
    return naive.normalize()


class PreparedBenchmark:
    """A benchmark close series already put in the form
    ``benchmark_return_over_window`` needs: NaNs dropped, tz-naive
    date-normalized index, sorted, one row per date (last kept). ``series`` is
    None when the input was empty, undated or unpreparable; every window then
    measures NaN, exactly as the unprepared call would.

    Built once per cycle by ``calculate_technical_metrics`` so the per-symbol
    loop stops re-normalizing the same SPY frame for every stock (efficiency
    review 2026-11, E3). Read-only after construction.
    """

    __slots__ = ("series",)

    def __init__(self, benchmark_close: Optional[pd.Series]) -> None:
        self.series: Optional[pd.Series] = None
        try:
            if benchmark_close is None or len(benchmark_close) == 0:
                return
            b = benchmark_close.dropna()
            b_idx = _naive_datetime_index(b.index)
            if b_idx is None or len(b) == 0:
                return
            b = pd.Series(b.to_numpy(dtype=float), index=b_idx).sort_index()
            self.series = b[~b.index.duplicated(keep="last")]
        except Exception:
            self.series = None


def benchmark_return_over_window(stock_index, benchmark_close) -> float:
    """The benchmark's simple return over the STOCK's own date window.

    Start = the benchmark close on or before the stock's first date; end =
    the benchmark close on or before the stock's last date. Relative strength
    must compare the stock and the benchmark over the same dates: a 63-bar
    stock measured against two years of SPY compares a quarter with two
    years.

    ``benchmark_close`` is a close ``pd.Series`` (or None), or a
    ``PreparedBenchmark`` built from one: the result is the same either way,
    the prepared form just skips re-normalizing the benchmark per call.

    NaN (CONSTRAINT #4) when either index is not a DatetimeIndex, the
    benchmark has no close on or before the stock's first date, the two
    share no dates inside the stock's window, or the start close is not a
    positive finite number. Never raises.
    """
    try:
        if len(stock_index) == 0:
            return float("nan")
        prepared = (
            benchmark_close if isinstance(benchmark_close, PreparedBenchmark)
            else PreparedBenchmark(benchmark_close)
        )
        b = prepared.series
        if b is None:
            return float("nan")
        s_idx = _naive_datetime_index(pd.Index(stock_index))
        if s_idx is None:
            return float("nan")
        first, last = s_idx.min(), s_idx.max()
        # Must share at least one date inside the stock's window.
        if not s_idx.isin(b.index).any():
            return float("nan")
        start = b.asof(first)
        end = b.asof(last)
        if not (math.isfinite(start) and math.isfinite(end)) or start <= 0:
            return float("nan")
        return float((end - start) / start)
    except Exception:
        return float("nan")


def downside_deviation(returns: pd.Series) -> float:
    """Downside deviation with target 0 over ALL periods:
    ``sqrt(mean(min(r, 0)^2))`` (Sortino & Price 1994).

    The old ``returns[returns < 0].std()`` measured the spread of the
    negative returns around their own mean, which is not the downside
    deviation and inflated the Sortino ratio (by ~17% on roughly normal
    returns). NaN when there are no valid returns. Delegates to
    ``validation.metrics.downside_deviation``, the one implementation every
    Sortino in the codebase shares.
    """
    from validation.metrics import downside_deviation as _shared_downside_deviation
    return _shared_downside_deviation(returns)


def _log_fundamentals_breakdown(seconds: float, *, n_in: int, n_out: int,
                                refresh_s: float, refresh_calls: int, sneqr_s: float) -> None:
    """Split of ``calculate_fundamental_metrics`` (efficiency review 2026-11, E4).

    ``ProcessingStep``'s ``Processing phases`` line (``pipeline/production_steps.py``)
    times the whole ``fundamental`` phase; this line says where inside it the
    time went: the per-ticker ``HistoricalStore.get_fundamentals`` calls (DB
    read or live refetch) versus the SNEQR live inputs. INFO for a batch (the
    pipeline's call), DEBUG for one symbol. Measurement only; never raises.
    """
    try:
        logging.getLogger(__name__).log(
            logging.INFO if n_in >= 2 else logging.DEBUG,
            "Processing fundamentals breakdown (%d DTOs, %d produced): total=%.2fs "
            "historical_store_refresh=%.2fs over %d calls, sneqr_live_inputs=%.2fs",
            n_in, n_out, seconds, refresh_s, refresh_calls, sneqr_s,
        )
    except Exception:  # noqa: BLE001 - logging only
        pass


class ProcessingEngine:
    
    def __init__(self, data_provider=None):
        """
        Initializes the Processing Engine with default risk models.
        """
        self.data_provider = data_provider
        self.risk_free_rate = settings.RISK_FREE_RATE
        self.market_risk_premium = settings.MARKET_RISK_PREMIUM
        self.required_return_rate = settings.REQUIRED_RETURN_RATE
        self.research_engine = AdvancedResearchEngine(risk_free_rate=self.risk_free_rate)

    def calculate_graham_number(self, eps: float, book_value: float) -> float:
        """
        Calculates the Ben Graham Number.
        Formula: sqrt(15 * 1.5 * EPS * BVPS) = sqrt(22.5 * EPS * BVPS)
        """
        try:
            if eps is None or book_value is None or pd.isna(eps) or pd.isna(book_value):
                return float('nan')
            if eps <= 0 or book_value <= 0:
                return float('nan')
            return round(math.sqrt(22.5 * eps * book_value), 2)
        except Exception as e:
            logging.error(f"Graham Number error: {e}")
            return float('nan')

    def calculate_gordon_fair_value(self, current_price: float, dividend_yield: float, div_growth_rate: float) -> float:
        """
        Calculates the Gordon Growth Model (Dividend Discount Model) Fair Value.
        Formula: D1 / (r - g)  where D1 = D0 * (1 + g) and g is the capped growth rate.
        """
        try:
            if dividend_yield is None or pd.isna(dividend_yield) or dividend_yield <= 0:
                return float('nan')
            if div_growth_rate is None or pd.isna(div_growth_rate):
                # Growth not measured (too little dividend history): no fair
                # value, rather than one priced on an assumed growth rate (a
                # 0% assumption here, a fabricated 2% in dto_models before
                # 2026-11-18). CONSTRAINT #4; display-only column.
                return float('nan')

            # BUG-FIX: Cap the growth rate BEFORE using it anywhere.
            # Previously g was capped for the denominator but div_growth_rate
            # (uncapped) was used for D1 in the numerator — an asymmetry that
            # inflated the Gordon value when g > r-0.01. Both D1 and the
            # denominator must use the same capped g.
            g = min(div_growth_rate, self.required_return_rate - 0.01)

            if self.required_return_rate <= g:
                return float('nan')

            annual_dividend = current_price * dividend_yield
            expected_dividend_next_year = annual_dividend * (1 + g)

            gordon_value = expected_dividend_next_year / (self.required_return_rate - g)
            return round(gordon_value, 2)
        except Exception as e:
            logging.error(f"Gordon Fair Value error: {e}")
            return float('nan')


    # ==========================================================================
    # 1. MACRO LOGIC
    # ==========================================================================
    def process_macro_regime(self, macro_dto):
        try:
            if isinstance(macro_dto, dict):
                from dto_models import MacroEconomicDTO
                from macro_engine import macro_killswitch_data_unavailable
                # CONSTRAINT #4/#6: this defensive branch previously never
                # set vix_value/sahm_rule_indicator at all (silently keeping
                # the DTO class defaults 15.0/0.0), and never flagged missing
                # T10Y2Y/BAMLH0A0HYM2/VIXCLS either -- both are the exact
                # fabricated-benign-default pattern the rest of this fix
                # closes at the live construction sites. data_unavailable
                # forces market_regime/killSwitch to fail closed here too.
                macro_dto = MacroEconomicDTO(
                    yield_curve_10y_2y=macro_dto.get('T10Y2Y', 0.5),
                    high_yield_oas=macro_dto.get('BAMLH0A0HYM2', 3.5),
                    # CPIAUCSL_YoY / DGS10 are never fetched; NaN (unmeasured)
                    # rather than a fabricated 2.0 / 4.0 -> real_yield NaN.
                    inflation_rate=macro_dto.get('CPIAUCSL_YoY', float('nan')),
                    nominal_10y=macro_dto.get('DGS10', float('nan')),
                    vix_value=macro_dto.get('VIXCLS', 15.0),
                    # Missing Sahm is NaN (the DTO then sets
                    # data_unavailable), never a benign 0.0.
                    sahm_rule_indicator=macro_dto.get('SAHMREALTIME', float('nan')),
                    data_unavailable=macro_killswitch_data_unavailable(macro_dto),
                )
            self.research_engine.real_yield = macro_dto.real_yield
            return {
                "Regime": macro_dto.market_regime,
                "Real_Yield": macro_dto.real_yield,
                "Inflation": macro_dto.inflation,
                # HMM second opinion (regime/hmm_regime.py); None when unavailable,
                # never fabricated -- compile_dashboard() below maps None to NaN.
                "HMM_Risk_On_Probability": getattr(macro_dto, "hmm_risk_on_probability", None),
            }
        except Exception as e:
            logging.error(f"Macro Processing Error: {e}")
            # Real yield is unmeasured on this failure path: NaN, never 0.0.
            return {"Regime": "Neutral", "Real_Yield": float("nan"), "HMM_Risk_On_Probability": None}


    # ==========================================================================
    # 2. TECHNICAL ANALYSIS & RISK METRICS (UPDATED)
    # ==========================================================================
    def calculate_technical_metrics(self, raw_tech_data, transactions_df=None):
        """
        Calculates RSI, MACD, ATR, SMA AND Risk Metrics (VaR, Sortino, DD).
        """
        results = {}
        
        # SPY closes for relative strength. The benchmark return is measured
        # PER STOCK over that stock's own date window (see
        # benchmark_return_over_window); measuring it over SPY's whole frame
        # compared a short-history stock's quarter with two years of SPY.
        # No SPY history -> RS is NaN (never a fabricated 0.0).
        spy_df = raw_tech_data.get('SPY')
        spy_close = None
        if spy_df is not None and not spy_df.empty and 'Close' in spy_df.columns:
            spy_close = spy_df.sort_index()['Close']
        # SPY is the same for every ticker below: normalize it ONCE per call,
        # not once per ticker (efficiency review 2026-11, E3). Each helper
        # returns exactly what it would have computed from the raw series.
        spy_benchmark = PreparedBenchmark(spy_close)
        spy_rs_by_date = None
        if spy_df is not None and not spy_df.empty:
            try:
                _spy_series = pd.Series(spy_df['Close'], dtype=float)
                if isinstance(_spy_series.index, pd.DatetimeIndex):
                    spy_rs_by_date = rs_series_by_date(_spy_series)
            except Exception:
                spy_rs_by_date = None  # the per-ticker call then builds (or fails) on its own

        # Calculate realized slippage (Topic 28)
        # EXPLANATION: The research engine returns a float directly for the slippage metric now.
        avg_slippage = self.research_engine.calculate_realized_slippage(
            transactions_df if transactions_df is not None else pd.DataFrame()
        )

        # Calculate portfolio tail-dependency covariance risk (Topic 30)
        returns_dict = {}
        for t, d in raw_tech_data.items():
            if not d.empty and len(d) >= 2:
                returns_dict[t] = d['Close'].pct_change(fill_method=None)
        returns_df = pd.DataFrame(returns_dict)
        # EXPLANATION: The research engine returns a float directly for tail dependency now.
        max_corr = self.research_engine.calculate_portfolio_covar_dependency(returns_df)
            
        for ticker, df in raw_tech_data.items():
            try:
                if df.empty or len(df) < 30: continue
                    
                df = df.sort_index()
                
                # --- A. STANDARD INDICATORS ---
                df['RSI'] = ta.rsi(df['Close'], length=14)
                # Connors RSI(2): short-lookback RSI used for mean-reversion entries
                # (signals/rsi2_mean_reversion.py). Causal — ta.rsi(length=2) at row t
                # only consumes Close[<=t].
                df['RSI_2'] = ta.rsi(df['Close'], length=2)
                macd = ta.macd(df['Close'], fast=12, slow=26, signal=9)
                if macd is not None:
                    df['MACD_Line'] = macd['MACD_12_26_9']
                    df['MACD_Signal'] = macd['MACDs_12_26_9']

                df['ATR'] = ta.atr(df['High'], df['Low'], df['Close'], length=14)
                df['SMA_5'] = ta.sma(df['Close'], length=5)
                df['SMA_50'] = ta.sma(df['Close'], length=50)
                df['SMA_200'] = ta.sma(df['Close'], length=200)
                
                # --- B. RISK METRICS (NEW) ---
                # Calculate Returns
                df['Pct_Change'] = df['Close'].pct_change(fill_method=None)

                # Vol_20 / Vol_50: rolling realized vol of daily returns, annualized.
                # UNSHIFTED (uses df['Pct_Change'] which already includes today's return) --
                # this matches the existing unshifted convention for "current state"
                # indicators in this same function (RSI/MACD/ATR/SMA all read df.iloc[-1]
                # with no shift), and matches ml/forecast_backfill.py's own Vol_20/Vol_50
                # training-time formula exactly (Return.rolling(window).std()*sqrt(252)) --
                # do not add a shift here, it would create a live/training feature mismatch.
                df['Vol_20'] = df['Pct_Change'].rolling(window=20).std() * np.sqrt(252)
                df['Vol_50'] = df['Pct_Change'].rolling(window=50).std() * np.sqrt(252)

                # Vol_Ratio: current volume vs its own 20-day moving average. Matches
                # ml/forecast_backfill.py's vol_ratio_window default (20) exactly.
                df['Vol_Ratio'] = df['Volume'] / df['Volume'].rolling(window=20).mean().replace(0.0, np.nan)

                # ROC_5 / ROC_20: shorter-window siblings of the existing ROC_12M/ROC_6M
                # momentum features (computed elsewhere in calculate_momentum_metrics) --
                # deliberately shift(1)'d to match that established no-lookahead convention
                # exactly (these feed signals/options_flow_sentiment.py's own PRIMARY score
                # as a momentum-proxy fallback, not just a meta-label diagnostic input, so
                # they must meet the same lookahead-perturbation-test bar as ROC_12M/ROC_6M).
                df['ROC_5'] = df['Close'].shift(1) / df['Close'].shift(6) - 1.0
                df['ROC_20'] = df['Close'].shift(1) / df['Close'].shift(21) - 1.0

                # 1. VaR 95 (Historical Method, 5th percentile of daily returns)
                # We assume 1-day VaR. For annual, multiply by sqrt(252)
                var_95 = df['Pct_Change'].quantile(0.05)
                
                # 2. Max Drawdown (Rolling Peak)
                rolling_max = df['Close'].cummax()
                drawdown = (df['Close'] - rolling_max) / rolling_max
                max_drawdown = drawdown.min()
                
                # 3. Sortino Ratio (Annualized)
                # Mean Return / Downside Deviation, where the downside
                # deviation is sqrt(mean(min(r, 0)^2)) over ALL periods with
                # target 0 (downside_deviation above) -- not the std of the
                # negative returns alone, which overstated Sortino by ~17%.
                avg_return = df['Pct_Change'].mean()
                downside_std = downside_deviation(df['Pct_Change'])

                # NaN (never a fabricated 0.0) when downside deviation is zero or
                # undefined (no negative return at all) -- an honest
                # "insufficient/zero downside" reading.
                # signals/sortino_drawdown.py treats NaN as "abstain". 1e-12
                # (not an exact `> 0`) is the codebase's degenerate-std guard
                # (validation/metrics.py::_DEGENERATE_STD).
                sortino = float('nan')
                if downside_std >= 1e-12:
                    sortino = (avg_return * 252) / (downside_std * np.sqrt(252))

                # --- C. AROON INDICATOR & OSCILLATOR ---
                # NaN (never a fabricated 50/0 "neutral") when pandas_ta cannot
                # produce the 25-bar Aroon: Aroon Up is the aroon_trend
                # signal's documented fallback when the 14-bar oscillator is
                # missing, and a fabricated 50.0 there scores "+10 Bullish"
                # (plan .claude/scoring_parity_and_input_defaults_implementation_plan.md
                # Phase 2).
                aroon = ta.aroon(df['High'], df['Low'], length=25)
                if aroon is not None and not aroon.empty:
                    df['Aroon_Up'] = aroon.get('AROONU_25', np.nan)
                    df['Aroon_Down'] = aroon.get('AROOND_25', np.nan)
                    df['Aroon_Oscillator'] = aroon.get('AROONOSC_25', np.nan)
                else:
                    df['Aroon_Up'] = np.nan
                    df['Aroon_Down'] = np.nan
                    df['Aroon_Oscillator'] = np.nan

                # --- NEW: COPPOCK CURVE ---
                coppock = ta.coppock(df['Close'])
                # NaN, never 0.0, when unmeasurable (CONSTRAINT #4): a 0.0
                # Coppock reads as a real "momentum turning" crossover.
                if coppock is not None and not coppock.dropna().empty:
                    df['Coppock_Curve'] = coppock
                else:
                    df['Coppock_Curve'] = np.nan

                # --- NEW: CHANDELIER EXIT ---
                if 'ATR' in df.columns and not df['ATR'].isna().all():
                    rolling_max_high = df['High'].rolling(window=22).max()
                    df['Chandelier_Exit'] = rolling_max_high - 3.0 * df['ATR']
                else:
                    # NaN, not the close: a stop AT the current price is a
                    # zero-distance stop that looks like a real level.
                    # strategy_engine treats a non-positive/NaN chandelier as
                    # absent and falls back to its ATR-based stop.
                    df['Chandelier_Exit'] = np.nan

                # --- D. RELATIVE STRENGTH vs SPY (NEW) ---
                # Stock return minus SPY's return over the SAME dates (the
                # stock's first..last bar). NaN when unmeasurable.
                rs_vs_spy = float('nan')
                if len(df) >= 2:
                    stock_return = (df['Close'].iloc[-1] - df['Close'].iloc[0]) / df['Close'].iloc[0]
                    spy_return = benchmark_return_over_window(df.index, spy_benchmark)
                    rs_vs_spy = float(stock_return - spy_return)

                # --- E. RS MOMENTUM SLOPE & OPTIONS IV EDGE (NEW) ---
                spy_df = raw_tech_data.get('SPY')
                if spy_df is not None and not spy_df.empty:
                    rs_slope = self.research_engine.calculate_relative_strength_momentum_slope(
                        df['Close'], spy_df['Close'], spy_by_date=spy_rs_by_date,
                    )
                else:
                    rs_slope = float('nan')  # no SPY: unmeasured, never a flat 0.0

                # Compute time-series momentum metrics
                df = self.calculate_momentum_metrics(df)

                # Reuse the already-computed df['Pct_Change'] (== df['Close'].pct_change()
                # from the RISK METRICS block above) instead of recomputing it.
                # NaN (never a fabricated 0% vol) when no valid returns exist.
                hv = df['Pct_Change'].std() * np.sqrt(252) if not df['Pct_Change'].isna().all() else float('nan')
                
                # Extract Latest
                last_row = df.iloc[-1]
                atr = last_row.get('ATR', 0.0)
                price = last_row['Close']
                iv_edge = self.research_engine.calculate_options_volatility_edge(hv, atr, price)
                
                results[ticker] = {
                    'Price_Tech': last_row['Close'],
                    'Volume': last_row.get('Volume', 0),
                    'RSI': last_row.get('RSI', 50),
                    'RSI_2': float(last_row.get('RSI_2', 50.0)) if pd.notna(last_row.get('RSI_2')) else 50.0,
                    'MACD_Line': last_row.get('MACD_Line', 0),
                    'MACD_Signal': last_row.get('MACD_Signal', 0),
                    'Vol_20': float(last_row['Vol_20']) if pd.notna(last_row.get('Vol_20')) else float('nan'),
                    'Vol_50': float(last_row['Vol_50']) if pd.notna(last_row.get('Vol_50')) else float('nan'),
                    'Vol_Ratio': float(last_row['Vol_Ratio']) if pd.notna(last_row.get('Vol_Ratio')) else float('nan'),
                    # RSI_14 / MACD / MACD_Signal are aliases of already-computed values under
                    # their exact `meta_label_features`-declared names (signals/timeseries_momentum.py
                    # etc. declare "RSI_14"/"MACD"/"MACD_Signal" verbatim) -- no new computation,
                    # just additional dict keys pointing at the same already-computed numbers.
                    'RSI_14': last_row.get('RSI', 50),
                    'MACD': last_row.get('MACD_Line', 0),
                    'ROC_5': float(last_row['ROC_5']) if pd.notna(last_row.get('ROC_5')) else float('nan'),
                    'ROC_20': float(last_row['ROC_20']) if pd.notna(last_row.get('ROC_20')) else float('nan'),
                    'ATR': last_row.get('ATR', 0),
                    'SMA_5': float(last_row.get('SMA_5', 0.0)) if pd.notna(last_row.get('SMA_5')) else last_row['Close'],
                    'SMA_50': last_row.get('SMA_50', 0),
                    # Short history (< 200 / 253 / 127 bars): NaN, never 0.0.
                    # SMA_200 = 0 made `Close > SMA_200` always True, a
                    # fabricated uptrend that let the RSI(2) long fire on new
                    # listings; ROC 0.0 read as a measured flat year and
                    # entered the LightGBM ranker's cross-sectional ranks as a
                    # real value. calculate_momentum_metrics already returns
                    # NaN for these (see its docstring); this keeps it. Plan
                    # .claude/scoring_parity_and_input_defaults_implementation_plan.md
                    # Phase 2.
                    'SMA_200': _finite_or_nan(last_row.get('SMA_200')),
                    'ROC_12M': _finite_or_nan(last_row.get('ROC_12M')),
                    'ROC_6M': _finite_or_nan(last_row.get('ROC_6M')),
                    'Momentum_Vol_Scaled': _finite_or_nan(last_row.get('Momentum_Vol_Scaled')),
                    # NaN (not 0.0) when <60 valid daily returns are available -- this
                    # feeds signals/multifactor.py's low-volatility factor input and
                    # must never be fabricated as a fake "low vol" reading.
                    'Realized_Vol_60D': float(last_row['Realized_Vol_60D']) if pd.notna(last_row.get('Realized_Vol_60D')) else float('nan'),
                    
                    # Risk Keys mapped to Schema
                    'VaR 95': var_95,
                    'Max Drawdown': max_drawdown,
                    'Sortino Ratio': sortino,

                    # Aroon & Relative Strength Keys mapped to Schema
                    'Aroon Up': _finite_or_nan(last_row.get('Aroon_Up')),
                    'Aroon Down': _finite_or_nan(last_row.get('Aroon_Down')),
                    'Aroon Oscillator': _finite_or_nan(last_row.get('Aroon_Oscillator')),
                    'Coppock Curve': float(last_row['Coppock_Curve']) if pd.notna(last_row.get('Coppock_Curve')) else float('nan'),
                    'Chandelier Exit': float(last_row['Chandelier_Exit']) if pd.notna(last_row.get('Chandelier_Exit')) else float('nan'),
                    'RS vs SPY': rs_vs_spy,

                    # Advanced Research Keys mapped to Schema
                    'RS-MACD': rs_slope,
                    'Realized Slippage': avg_slippage,
                    'Options IV Edge': iv_edge,
                    'CoVaR Proxy': max_corr,
                }
                
            except Exception as e:
                logging.warning(f"Technical Calc Failed for {ticker}: {e}")
                continue

        return results

    def calculate_technicals_vectorized(self, raw_tech_data, transactions_df=None):
        # EXPLANATION: Implements Step 3 of instructions.
        # Calculates MACD aligned variables and computes the Options IV Edge from historical vol and ATR.
        res = self.calculate_technical_metrics(raw_tech_data, transactions_df)
        for ticker, metrics in res.items():
            # 'MACD' is now set directly inside calculate_technical_metrics() itself
            # (as an alias of 'MACD_Line'), so both the vectorized and non-vectorized
            # paths get it from the same single place -- no post-hoc patch needed here.
            df = raw_tech_data.get(ticker)
            if df is not None and not df.empty and len(df) >= 14:
                try:
                    returns = df['Close'].pct_change().dropna()
                    atr_series = df['ATR'] if 'ATR' in df.columns else ta.atr(df['High'], df['Low'], df['Close'], length=14)
                    close_arr = df['Close'].to_numpy()
                    
                    options_edge = self.research_engine.calculate_options_volatility_edge(
                        historical_vol=float(returns.std() * math.sqrt(252)), 
                        atr=float(atr_series.iloc[-1]), 
                        price=float(close_arr[-1])
                    )
                    metrics['Options IV Edge'] = options_edge
                except Exception as e:
                    logging.warning(f"Vectorized Options IV Edge calculation failed for {ticker}: {e}")
        return res

    # ==========================================================================
    # ==========================================================================
    # 3. FUNDAMENTAL ANALYSIS
    # ==========================================================================
    def calculate_fundamental_metrics(
        self,
        fund_dtos,
        realized_vol_60d_map: Optional[Dict[str, float]] = None,
        as_of: Optional[date] = None,
    ):
        """
        Parameters
        ----------
        fund_dtos : dict[str, FundamentalDataDTO]
        as_of : datetime.date, optional
            The cycle's as-of date for the opt-in live SNEQR inputs (see
            ``_attach_live_sneqr_quality_inputs``); defaults to today's
            America/New_York date. Unused while
            ``settings.SNEQR_LIVE_QUALITY_FACTS_ENABLED`` is False.
        realized_vol_60d_map : dict[str, float], optional
            Per-ticker 60-day annualized realized volatility, sourced from
            calculate_technical_metrics()'s 'Realized_Vol_60D' (itself from
            calculate_momentum_metrics() -- lookahead-free, shift(1)-based).
            Required to compute the low-volatility factor input
            (low_vol_score); absent/missing tickers get NaN, never a
            fabricated default.

        Notes (Tier 2.3 Phase 3)
        -------------------------
        When ``settings.HISTORICAL_STORE_ENABLED`` is True, this method routes
        each ticker's raw fundamentals dict through
        ``HistoricalStore.get_fundamentals(ticker)``, which caches the result
        in ``fundamentals_history`` (daily refresh) and provides it from the DB
        on subsequent calls without hitting the live provider.

        The HistoricalStore lookup uses the SAME raw dict keys that
        ``FundamentalDataDTO.from_raw_dict`` already consumes, so no downstream
        key-mapping changes are required.  The ``provider`` argument is seeded
        from the DTO's original provider so the fallback path is identical to
        pre-Phase-3 behavior.
        """
        realized_vol_60d_map = realized_vol_60d_map or {}
        _t0 = time.perf_counter()
        _refresh_seconds = 0.0  # time inside HistoricalStore.get_fundamentals (DB read or live refetch)
        _refresh_calls = 0

        # ── Phase 3: HistoricalStore fundamentals routing ────────────────────
        # When enabled, persist each ticker's raw fundamentals dict and serve
        # subsequent requests from the DB cache (daily TTL).  The typed dict
        # returned by get_fundamentals uses the same yfinance-style keys as the
        # existing FundamentalDataDTO pipeline, so nothing below changes.
        _hist_store = None
        if settings.HISTORICAL_STORE_ENABLED:
            try:
                from data.historical_store import HistoricalStore
                _hist_store = HistoricalStore()
            except Exception as _exc:
                logging.warning(
                    "ProcessingEngine: could not initialise HistoricalStore — "
                    "falling back to direct DTO path. Error: %s", _exc,
                )

        _fund_deadline = time.monotonic() + float(settings.PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE)
        _fund_budget_logged = False

        results = {}
        for ticker, dto in fund_dtos.items():
            if not dto:
                continue
            try:
                # EXPLANATION: Safe extraction of raw yfinance info fields stored on the DTO.
                info = getattr(dto, 'raw_info', {}) or {}

                # ── Phase 3: merge typed fundamentals from DB cache ───────────
                # If HistoricalStore is active, write today's raw info dict to the
                # DB (or read from cache if fresh) and overlay any non-None typed
                # values onto the existing DTO attributes.  The DTO remains the
                # authoritative object; we only supplement missing or stale fields.
                if _hist_store is not None and info:
                    if time.monotonic() >= _fund_deadline:
                        if not _fund_budget_logged:
                            logging.warning(
                                "ProcessingEngine.calculate_fundamental_metrics: "
                                "PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE (%.0fs) exceeded "
                                "at ticker %s -- skipping live HistoricalStore refresh for this "
                                "and any remaining tickers this cycle (DTO-only fundamentals "
                                "used instead).",
                                settings.PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE, ticker,
                            )
                            _fund_budget_logged = True
                    else:
                        try:
                            # Pass the provider extracted from data.market_data so the
                            # inner fallback in get_fundamentals can reach the network.
                            from data.market_data import get_provider as _get_provider
                            _provider = _get_provider()
                            _tr = time.perf_counter()
                            try:
                                _typed = _hist_store.get_fundamentals(
                                    ticker,
                                    max_age_days=settings.FUNDAMENTALS_REFRESH_DAYS,
                                    provider=_provider,
                                )
                            finally:
                                _refresh_seconds += time.perf_counter() - _tr
                                _refresh_calls += 1
                            # Overlay typed values onto the raw info dict so that
                            # downstream processing_engine code (which reads from `info`
                            # and `dto.*`) still works unchanged.
                            if _typed:
                                _key_remap = {
                                    "pe_ratio":         "trailingPE",
                                    "pb_ratio":         "priceToBook",
                                    "roe":              "returnOnEquity",
                                    "dividend_yield":   "dividendYield",
                                    "market_cap":       "marketCap",
                                    "eps":              "trailingEps",
                                    "operating_margin": "operatingMargins",
                                    # debt_to_equity: stored as decimal; info uses percent
                                }
                                for typed_col, raw_key in _key_remap.items():
                                    typed_val = _typed.get(typed_col)
                                    if typed_val is not None and not (
                                        isinstance(typed_val, float) and math.isnan(typed_val)
                                    ):
                                        info.setdefault(raw_key, typed_val)
                        except Exception as _exc:
                            logging.debug(
                                "ProcessingEngine[%s]: HistoricalStore fundamentals "
                                "overlay failed: %s (continuing with DTO).", ticker, _exc,
                            )
                # First candidate that is MEASURED (finite) and positive.
                # `a or b or c` treats NaN as truthy (FMP sets missing price
                # fields to NaN) and a trailing `or 0.0` fabricated a $0 price;
                # none usable -> NaN (CONSTRAINT #4), which every downstream
                # use below degrades to NaN/False rather than raising.
                price = next(
                    (
                        f for f in (
                            _finite_or_none(info.get('regularMarketPrice')),
                            _finite_or_none(info.get('previousClose')),
                            _finite_or_none(dto.price),
                        )
                        if f is not None and f > 0
                    ),
                    float('nan'),
                )
                # A non-positive price is not a price (CONSTRAINT #4): $0 made
                # `yield_dragged_val > price` award a fabricated +10
                # "undervalued" Quality Score bump and showed Price_Fund $0.
                # NaN -> the merge falls back to the technical price.
                if not price > 0:
                    price = float('nan')

                # F-01 FIX: Dead inline Gordon block removed.
                # The inline block incorrectly assigned dto.dividend_growth_rate (e.g. 0.04)
                # as a dollar dividend amount, producing nonsensical sub-$1 valuations.
                # calculate_gordon_fair_value() is the single authoritative source.
                gordon_val = self.calculate_gordon_fair_value(
                    price, dto.dividend_yield, dto.dividend_growth_rate
                )

                # Finite check, not truthiness: NaN is truthy (NaN/100 = NaN
                # leaked on) and a MEASURED 0 (debt-free) is falsy (was read as
                # "missing" -> None). Not reported -> None.
                debt_to_equity_raw = _finite_or_none(info.get('debtToEquity'))
                debt_to_equity = (debt_to_equity_raw / 100.0
                                  if debt_to_equity_raw is not None else None)

                inst_own = info.get('heldPercentInstitutions')
                # First MEASURED candidate. `a or b` skipped a real 0.0
                # reading (falsy) and kept a NaN (truthy) over a measured
                # fallback; a non-finite value is "not reported" -> None.
                inst_change = next(
                    (
                        f for f in (
                            _finite_or_none(info.get('netPercentInsiderShares')),
                            _finite_or_none(info.get('netPercentInstitutionsSharesOut')),
                        )
                        if f is not None
                    ),
                    None,
                )
                if inst_change is None:
                    # EXPLANATION: Fallback to monthly change in short interest as a proxy
                    # for institutional velocity, since Yahoo Finance has removed direct
                    # institutional transaction keys from the info dictionary.
                    # A genuine 0.0 reading (field present, no net change) must be
                    # preserved as-is -- only a truly absent field (None) triggers
                    # the proxy fallback (CONSTRAINT #4: don't overwrite real data).
                    # All three fields must be measured: a missing short
                    # interest used to read as 0 shares (a fabricated "no
                    # change" or a full-position swing) and a missing share
                    # count as ONE share, scaling the proxy by ~1e9. Not
                    # measurable -> None, which calculate_institutional_velocity
                    # reports as NaN (CONSTRAINT #4; display-only column).
                    short_prior = _finite_or_none(info.get('sharesShortPriorMonth'))
                    short_curr  = _finite_or_none(info.get('sharesShort'))
                    shares_out  = _finite_or_none(info.get('sharesOutstanding'))
                    inst_change = (
                        (short_prior - short_curr) / shares_out
                        if short_prior is not None and short_curr is not None
                        and shares_out is not None and shares_out > 0
                        else None
                    )

                # 1. Calculate Sector-Adjusted Graham
                # pe/pb: a non-finite or missing multiple is passed through as
                # NaN ("not reported"); the research engine treats it as
                # unavailable (no reverse-engineering from it, never a 0
                # multiple that reads as a free valuation). `x or 0` turned
                # None into a fabricated 0.0 and let NaN through (truthy).
                adj_graham = self.research_engine.calculate_sector_adjusted_valuation(
                    sector=dto.sector,
                    pe=_finite_or_nan(dto.pe_ratio), pb=_finite_or_nan(dto.pb_ratio),
                    book_value=dto.book_value, eps=dto.eps_trailing, price=price
                )

                # 2. Apply Real Yield Drag to the sector-adjusted Graham value
                yield_dragged_val = self.research_engine.calculate_real_yield_drag(adj_graham)

                # 3-6. Calculate the remaining fundamental metrics
                dps         = self.research_engine.calculate_dividend_premium_spread(dto.dividend_yield)
                inst_vel    = self.research_engine.calculate_institutional_velocity(inst_own, inst_change)
                # DPH takes the annual dividend in DOLLARS; dividend_yield is a
                # FRACTION (0.03 = 3%). Passing the fraction as dollars (before
                # 2026-11-18) made every payer's horizon the 40-year cap
                # (3 cents a year never recovers a $100 share). NaN yield or
                # price -> NaN dollars -> DPH NaN ("not computable").
                annual_div_dollars = price * dto.dividend_yield
                dph         = self.research_engine.calculate_dividend_payback_horizon(
                                  price, annual_div_dollars, dto.dividend_growth_rate
                              )
                lev_distress = self.research_engine.calculate_leverage_distress_factor(
                                  dto.sector, debt_to_equity
                               )

                # Quality Score (heuristic dividend/valuation score -- distinct
                # from the 'quality_factor_score' multifactor input below).
                score = 50
                if yield_dragged_val > price:  score += 10
                if dto.dividend_yield > 0.03:  score += 10
                if dto.beta < 1.0:             score += 5

                # ==========================================================
                # MULTIFACTOR FACTOR INPUTS (signals/multifactor.py)
                # Reference: Hou-Xue-Zhang (2020) -- only factors with strong
                # economic priors (value, quality, low-vol, size; momentum is
                # signals/cross_sectional_momentum.py). The quality factor is the
                # mean of the available profitability metrics among
                # {returnOnEquity, operatingMargins, grossMargins}. NaN (never
                # fabricated) when the underlying yfinance field is unavailable.
                # ==========================================================
                _pb = _finite_or_none(dto.pb_ratio)
                _pe = _finite_or_none(dto.pe_ratio)
                book_to_market = 1.0 / _pb if _pb is not None and _pb > 0 else float('nan')
                earnings_yield = 1.0 / _pe if _pe is not None and _pe > 0 else float('nan')

                # Quality = MEAN of the available profitability metrics among
                # {returnOnEquity, operatingMargins, grossMargins} (all FRACTIONS,
                # same units). A mean (not a sum) keeps 1/2/3-metric tickers on one
                # scale for the downstream cross-sectional z-score in
                # signals/multifactor.py, so a ticker isn't advantaged merely by
                # having more metrics present. grossMargins (emitted by
                # data/yahoo_fundamentals.py) is now consumed here. Missing metrics
                # are skipped, never treated as 0.0 (CONSTRAINT #4).
                _quality_inputs = []
                for _q in (info.get('returnOnEquity'),
                           info.get('operatingMargins'),
                           info.get('grossMargins')):
                    _qf = _finite_or_none(_q)
                    if _qf is not None:
                        _quality_inputs.append(_qf)
                # NaN when none of the three is available. There is no
                # -debt_to_equity fallback: a leverage ratio (e.g. -1.5) is in
                # different units from margin fractions (0.15-0.35), and
                # signals/multifactor.py z-scores this column across tickers,
                # so mixing the two put a fallback ticker at an arbitrary
                # extreme. multifactor drops a NaN Quality factor for that
                # ticker and averages the factors it does have.
                quality_factor_score = (
                    sum(_quality_inputs) / len(_quality_inputs)
                    if _quality_inputs else float('nan')
                )

                vol_60d = realized_vol_60d_map.get(ticker)
                low_vol_score = (
                    -float(vol_60d) if vol_60d is not None and not math.isnan(vol_60d) else float('nan')
                )

                _mc = _finite_or_none(dto.market_cap)
                log_market_cap = math.log(_mc) if _mc is not None and _mc > 0 else float('nan')

                results[ticker] = {
                    'Symbol':                   ticker,
                    'shortName':                dto.company_name,
                    'Market Cap':               dto.market_cap,
                    'sector':                   dto.sector,
                    'Price_Fund':               price,
                    'Graham Num':               yield_dragged_val,
                    'Gordon Fair Value':         gordon_val,   # single authoritative source
                    'Quality Score':            score,
                    'Div Yield':                dto.dividend_yield,
                    # Not reported -> NaN (null in the DB), never a measured-looking 0.0.
                    'P/E':                      _finite_or_nan(dto.pe_ratio),
                    'Book Value':               dto.book_value,
                    'Beta':                     dto.beta,
                    'book_to_market':           book_to_market,
                    'earnings_yield':           earnings_yield,
                    'quality_factor_score':     quality_factor_score,
                    'low_vol_score':            low_vol_score,
                    'log_market_cap':           log_market_cap,
                    'DPS':                      dps,
                    'Institutional Velocity':   inst_vel,
                    'DPH':                      dph,
                    'Leverage Distress Factor': lev_distress,
                }
            except Exception as e:
                logging.error(f"Error calculating fundamentals for {ticker}: {e}")
                continue

        # Opt-in (default off): SNEQR's raw inputs from SEC EDGAR. With the
        # flag off no key is added, so the output is byte-identical to before.
        _sneqr_seconds = 0.0
        if settings.SNEQR_LIVE_QUALITY_FACTS_ENABLED and results:
            _ts = time.perf_counter()
            self._attach_live_sneqr_quality_inputs(results, as_of)
            _sneqr_seconds = time.perf_counter() - _ts
        _log_fundamentals_breakdown(
            time.perf_counter() - _t0, n_in=len(fund_dtos), n_out=len(results),
            refresh_s=_refresh_seconds, refresh_calls=_refresh_calls, sneqr_s=_sneqr_seconds,
        )
        return results

    @staticmethod
    def _attach_live_sneqr_quality_inputs(results: Dict[str, dict], as_of: Optional[date]) -> None:
        """Add ``accrual_ratio`` / ``gross_profitability`` to every row of
        ``results`` (signals/sector_quality_rank.py's raw inputs).

        Lives here, not in a separate pipeline step, because this method is
        the one place both live callers (``ProcessingStep`` and
        ``pipeline/advisory_inputs.py``) build the per-ticker fundamentals
        that feed ``global_registry.run_pre_compute()``, and where the
        sibling multifactor inputs (``book_to_market``, ...) are written.

        Point-in-time by SEC ``filed`` date <= ``as_of``; NaN where EDGAR has
        no usable facts; per-ticker failures are contained in
        ``data/sneqr_live_quality_facts.py``. Cache misses are fetched within
        ``PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE`` (its own clock, not
        the HistoricalStore loop's). Any failure of the whole call leaves
        every row NaN, never a fabricated value, and never raises.
        """
        nan = float('nan')
        inputs: Dict[str, Dict[str, float]] = {}
        try:
            from data.sneqr_live_quality_facts import live_as_of_date, live_sneqr_quality_inputs
            cycle_as_of = as_of or live_as_of_date()
            deadline = time.monotonic() + float(settings.PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE)
            inputs = live_sneqr_quality_inputs(list(results), cycle_as_of, deadline=deadline)
        except Exception as exc:
            logging.warning(
                "ProcessingEngine: live SNEQR inputs unavailable this cycle (%s); "
                "accrual_ratio/gross_profitability left NaN.", exc,
            )
        for ticker, row in results.items():
            vals = inputs.get(ticker) or {}
            row['accrual_ratio'] = _finite_or_nan(vals.get('accrual_ratio'))
            row['gross_profitability'] = _finite_or_nan(vals.get('gross_profitability'))


    # ==========================================================================
    # 4. DASHBOARD COMPILATION
    # ==========================================================================
    def compile_dashboard(self, tech_data, fund_data, regime_data):
        final_rows = []
        all_tickers = set(tech_data.keys()) | set(fund_data.keys())
        
        for ticker in all_tickers:
            flat_data = {'Symbol': ticker}
            flat_data.update(tech_data.get(ticker, {}))
            flat_data.update(fund_data.get(ticker, {}))
            
            # sw003 (2026-11): the first POSITIVE FINITE of the fundamental
            # and technical prices, else NaN. It used to default both to 0
            # and fall through to Price_Tech, so a symbol with no price got
            # Price=0 (and a NaN Price_Fund was also passed over this way):
            # a fabricated price downstream readers took as real (CONSTRAINT #4).
            pf = _finite_or_nan(flat_data.get('Price_Fund'))
            pt = _finite_or_nan(flat_data.get('Price_Tech'))
            flat_data['Price'] = pf if pf > 0 else (pt if pt > 0 else float('nan'))
            
            flat_data['Macro Status'] = regime_data.get('Regime', 'Neutral')
            hmm_p = regime_data.get('HMM_Risk_On_Probability')
            flat_data['HMM_Risk_On_Probability'] = float(hmm_p) if hmm_p is not None else float('nan')
            final_rows.append(flat_data)
            
        return pd.DataFrame(final_rows)

    def calculate_momentum_metrics(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Computes ROC_12M and ROC_6M (the trailing-return momentum metrics with
        real downstream consumers). All use .shift(1) to guarantee no lookahead.
        Also computes realized 60-day volatility and Momentum_Vol_Scaled.
        """
        if df.empty or len(df) < 253:
            # BUG-FIX: was 0.0 — but 0% momentum is a FABRICATED value for
            # securities with insufficient history. Downstream signal modules
            # (CrossSectionalMomentum, TimeSeriesMomentum) must see NaN and
            # treat these as "no opinion", not "flat". Constraint #4.
            _nan = float('nan')
            df['ROC_12M'] = _nan
            df['ROC_6M'] = _nan
            df['Realized_Vol_60D'] = _nan
            df['Momentum_Vol_Scaled'] = _nan
            return df

        df = df.sort_index()

        # 1. Trailing returns (without skip) shifted by 1 to guarantee no lookahead
        # Close[t-1] / Close[t-253] - 1.0 (252 trading days)
        df['ROC_12M'] = df['Close'].shift(1) / df['Close'].shift(253) - 1.0
        df['ROC_6M'] = df['Close'].shift(1) / df['Close'].shift(127) - 1.0

        # 2. Volatility scaling: 60-day realized vol of daily returns (annualized)
        # Use daily returns shifted by 1 to prevent lookahead
        daily_returns = df['Close'].pct_change().shift(1)
        realized_vol_60d = daily_returns.rolling(window=60).std() * np.sqrt(252)
        # Exposed as a standalone column (in addition to feeding Momentum_Vol_Scaled
        # below) so calculate_technical_metrics can surface it for the low-volatility
        # factor input consumed by signals/multifactor.py.
        df['Realized_Vol_60D'] = realized_vol_60d

        # Momentum Vol Scaled = ROC_12M * (0.10 / realized_vol_60d)
        # Handle zero or NaN volatility safely -- NaN (never a fabricated 0.0)
        # when the scaled value cannot genuinely be computed (CONSTRAINT #4):
        # a ticker with <60 days of history should read as "no opinion", not
        # "flat momentum".
        df['Momentum_Vol_Scaled'] = np.where(
            (realized_vol_60d > 0) & (df['ROC_12M'].notna()) & (realized_vol_60d.notna()),
            df['ROC_12M'] * (0.10 / realized_vol_60d),
            np.nan
        )

        return df


def calculate_rolling_beta(
    price_df: pd.DataFrame,
    spy_df: pd.DataFrame,
    window: int = 60,
) -> pd.Series:
    """Rolling window beta of a ticker vs SPY: Cov(returns, spy_returns) / Var(spy_returns).

    Distinct from the existing STATIC single-window beta (data/yahoo_fundamentals.py,
    surfaced as config.COLUMN_SCHEMA's ``Beta`` column) -- this exposes how beta
    DRIFTS over time rather than a single point-in-time snapshot.

    Args:
        price_df: Must have a 'Close' column and a DatetimeIndex (same shape
            contract as DataEngine.fetch_technical_raw() / HistoricalStore.get_bars()).
        spy_df: Same shape, SPY's own OHLCV history, aligned to price_df by
            date (inner join -- dates missing from either side are dropped,
            never fabricated/forward-filled -- CONSTRAINT #4).
        window: Rolling window size in trading days (default 60).

    Returns:
        pd.Series indexed like the aligned data. Each value uses ONLY data up
        to and including that date (``.rolling(window)`` at row i sees only
        rows [i-window+1, i], so this is lookahead-free by construction --
        verified by tests/test_indicators_lookahead.py's perturbation test).
        The first `window` rows are NaN (insufficient history), never a
        fabricated 0.0 or forward-filled value. Returns an empty Series if
        either input is empty/missing 'Close', or if the aligned overlap has
        fewer than `window` rows (CONSTRAINT #6 -- never raises).
    """
    try:
        if (
            price_df is None or price_df.empty or "Close" not in price_df.columns
            or spy_df is None or spy_df.empty or "Close" not in spy_df.columns
        ):
            return pd.Series(dtype=float)

        aligned = pd.concat(
            [price_df["Close"].rename("ticker"), spy_df["Close"].rename("spy")],
            axis=1,
            join="inner",
        ).sort_index()

        if len(aligned) < window:
            return pd.Series(dtype=float, index=aligned.index)

        returns = aligned["ticker"].pct_change()
        spy_returns = aligned["spy"].pct_change()

        rolling_cov = returns.rolling(window).cov(spy_returns)
        rolling_var = spy_returns.rolling(window).var()
        beta = rolling_cov / rolling_var
        # Degenerate-std guard (repo convention): a near-constant SPY window
        # produces a rolling_var that is near-zero but not exactly 0.0 due to
        # floating-point noise, which would otherwise explode beta. Mirrors
        # legacy/risk/etf_transmission.py's `_DEGENERATE_STD` (1e-12) threshold.
        beta = beta.mask(rolling_var < 1e-12, np.nan)
        beta.name = "Rolling_Beta"
        return beta

    except Exception as exc:
        logging.warning("calculate_rolling_beta failed: %s", exc)
        return pd.Series(dtype=float)
