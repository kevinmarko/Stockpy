"""
InvestYo Quant Platform - Agentic Forecast Backfill & Meta-Labeling Engine
==========================================================================
Executes a multi-horizon forecast backfill (default 10, 30, 60, 90 days) and
meta-labeling pipeline for every ``SignalModule`` registered in
``signals.registry.global_registry`` (dynamic, not hardcoded to any specific
strategy) that (a) has all of its ``required_features`` present in the
technical DataFrame this engine computes and (b) declares a non-empty
``meta_label_features`` class attribute.

Per-strategy feature/horizon schemas: a module opts into meta-labeling by
declaring ``meta_label_features: List[str]`` (which of the engine's computed
technical columns it trains/infers on) and, optionally, ``meta_label_horizons:
List[int]`` (defaults to ``SignalModule``'s base-class default, currently
[10, 30, 60, 90], when a module doesn't override it) on the class itself —
see ``signals/base.py``. This engine reads both dynamically (steps 3-6 below)
instead of special-casing any one strategy's feature list or horizon set, so
a new SignalModule gains meta-labeling support just by declaring these two
attributes, with no change needed here.

Not every registered SignalModule is reachable from this pipeline. Two
notable, deliberate exclusions: pairs-trading (``signals/pairs_trading.py``)
operates on a *pair* of price series and produces its own multi-column
output (spread, z-score, hedge ratio, ...) — it is a plain function, not a
``SignalModule`` subclass, and is not registered in ``global_registry`` at
all (see that module's own docstring: "Advisory analytics only — not wired
into the per-ticker SignalAggregator"). Options-selling directives
(``technical_options_engine.py``) are likewise not a per-ticker
``SignalModule``. Wiring either into this per-ticker-row pipeline would need
its own pair-selection / contract-selection plumbing, not just a features
list — a real follow-up, not something a class-attribute declaration alone
can cover.

Key design features:
- Zero hardcoded numbers: All parameters are sourced from `settings.py` or explicit arguments.
- Sourced via Financial Modeling Prep (FMP) via `data/fmp_client.py` / `FMPProvider` / `CompositeProvider`.
- Vectorized pandas/numpy technical feature engineering and signal calculation.
- Combinatorial Purged Cross-Validation (`validation/purged_cv.py`) for the reported OOS accuracy/AUC.
- Out-of-sample forecast confidence probability backfilling.
- Model persistence to `ml/models/meta_<model>_<horizon>d.pkl`.
"""

from __future__ import annotations

import json
import logging
import pickle
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import classification_report, roc_auc_score

try:  # the library processing_engine computes the live RSI with
    import pandas_ta as ta  # type: ignore
except ImportError:
    import pandas_ta_classic as ta

from path_confinement import is_confined
from settings import settings

#: The windows the live row uses for the features models here train on. Another
#: window trains a different number under the same name, so step 7 refuses it.
LIVE_FEATURE_WINDOWS = {"rsi_window": 14, "vol_short_window": 20, "vol_long_window": 50}

logger = logging.getLogger("ML.ForecastBackfill")

_MODELS_DIR = settings.LOCAL_DATA_ROOT / "ml_models"
_MODELS_DIR.mkdir(parents=True, exist_ok=True)

# Upper bound is arbitrary (10 years of trading days) -- the point is just to
# constrain `h` to a small positive integer before it is ever interpolated
# into a model filename (`f"meta_{model_type}_{h}d.pkl"`) that gets opened
# for writing. `AgenticForecastBackfiller` is reachable from an HTTP request
# body (api/pilots_api.py's POST /pilots/forecast_backfill/run), which
# already validates this at the Pydantic layer -- this is a second,
# independent check (never trust a single validation layer) that also covers
# every other caller (the CLI script, tests, future callers).
_MAX_HORIZON_DAYS = 3650


def _validate_horizons(horizons: List[int]) -> List[int]:
    for h in horizons:
        if isinstance(h, bool) or not isinstance(h, int) or not (0 < h <= _MAX_HORIZON_DAYS):
            raise ValueError(
                f"forecast horizon must be a positive integer (days) <= {_MAX_HORIZON_DAYS}, got {h!r}"
            )
    return list(horizons)


class AgenticForecastBackfiller:
    """Multi-horizon forecast backfilling and meta-labeling pipeline engine."""

    def __init__(
        self,
        tickers: Optional[List[str]] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        horizons: Optional[List[int]] = None,
        momentum_window: Optional[int] = None,
        vol_short_window: Optional[int] = None,
        vol_long_window: Optional[int] = None,
        rsi_window: Optional[int] = None,
        macd_fast: Optional[int] = None,
        macd_slow: Optional[int] = None,
        vol_ratio_window: Optional[int] = None,
        train_split: Optional[float] = None,
        n_estimators: Optional[int] = None,
        max_depth: Optional[int] = None,
        random_state: Optional[int] = None,
        classifier_type: Optional[str] = None,
        use_fmp: bool = True,
        force_fmp_admission: bool = False,
        strategy_ids: Optional[List[str]] = None,
        theta_c: Optional[float] = None,
        on_combo_trained: Optional[Callable[[str, Dict[str, Dict[str, float]]], None]] = None,
    ):
        """Initialize backfill pipeline with parameters sourced from settings.py defaults.

        ``on_combo_trained``, when supplied, is called synchronously as
        ``on_combo_trained(model_key, cumulative_metrics)`` immediately after
        each (model_type, horizon) combo finishes training in step 5 -- after
        its ``.pkl`` is saved and its inference probabilities are already
        populated on ``self.data`` via ``_infer_one`` (see step 5's own
        docstring). ``cumulative_metrics`` is a snapshot (``dict(self.metrics)``,
        never the live mutable reference) of every combo's metrics trained SO
        FAR this run, not just the combo that just finished. This is the sole
        checkpoint-progress seam this engine exposes -- kept as an optional
        constructor kwarg rather than a new required parameter so every
        existing caller (``scripts/run_forecast_backfill.py``, this file's
        own tests) is unaffected: the default (``None``) reproduces today's
        exact behavior, no callback ever invoked. A callback that raises is
        caught and logged, never allowed to abort training (CONSTRAINT #6 --
        checkpoint plumbing must never be the reason a real model fails to
        train)."""
        if tickers:
            self.tickers = tickers
        else:
            from data.portfolio_sync import compute_tracked_universe, load_env_watchlist
            try:
                from data.robinhood_portfolio import fetch_account_snapshot
                snapshot = fetch_account_snapshot(allow_live_fetch=False)
                held = snapshot.positions.keys() if snapshot else ()
            except Exception as e:
                import logging
                logging.getLogger("ML.ForecastBackfill").warning("Failed to fetch account snapshot: %s", e)
                held = ()
            
            self.tickers = compute_tracked_universe(
                held=held,
                watchlist=load_env_watchlist("watchlist.txt"),
                default_tickers=settings.DEFAULT_TICKERS,
            )
        self.end_date = end_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if start_date:
            self.start_date = start_date
        else:
            lookback_years = getattr(settings, "FORECAST_BACKFILL_LOOKBACK_YEARS", 4)
            self.start_date = (
                pd.Timestamp(self.end_date) - pd.DateOffset(years=lookback_years)
            ).strftime("%Y-%m-%d")
        self.horizons = _validate_horizons(
            horizons or getattr(settings, "FORECAST_BACKFILL_HORIZONS", [10, 30, 60, 90])
        )
        self.momentum_window = momentum_window or getattr(settings, "FORECAST_BACKFILL_MOMENTUM_WINDOW", 252)
        self.vol_short_window = vol_short_window or getattr(settings, "FORECAST_BACKFILL_VOL_SHORT_WINDOW", 20)
        self.vol_long_window = vol_long_window or getattr(settings, "FORECAST_BACKFILL_VOL_LONG_WINDOW", 50)
        self.rsi_window = rsi_window or getattr(settings, "FORECAST_BACKFILL_RSI_WINDOW", 14)
        self.macd_fast = macd_fast or getattr(settings, "FORECAST_BACKFILL_MACD_FAST", 12)
        self.macd_slow = macd_slow or getattr(settings, "FORECAST_BACKFILL_MACD_SLOW", 26)
        self.vol_ratio_window = vol_ratio_window or getattr(settings, "FORECAST_BACKFILL_VOL_RATIO_WINDOW", 20)
        self.train_split = train_split if train_split is not None else getattr(settings, "FORECAST_BACKFILL_TRAIN_SPLIT", 0.80)
        self.n_estimators = n_estimators or getattr(settings, "FORECAST_BACKFILL_N_ESTIMATORS", 100)
        self.max_depth = max_depth or getattr(settings, "FORECAST_BACKFILL_MAX_DEPTH", 5)
        self.random_state = random_state or getattr(settings, "FORECAST_BACKFILL_RANDOM_STATE", 42)
        self.classifier_type = (classifier_type or getattr(settings, "FORECAST_BACKFILL_CLASSIFIER_TYPE", "random_forest")).lower()
        self.use_fmp = use_fmp
        # Lifts only the FMP bulk-hours rule (20:00-04:00 ET weekdays), never the budget.
        self.force_fmp_admission = bool(force_fmp_admission)
        self.strategy_ids = strategy_ids
        self.theta_c = theta_c if theta_c is not None else getattr(settings, "META_LABEL_MIN_CONFIDENCE", 0.5)
        self.on_combo_trained = on_combo_trained

        self.prices: pd.DataFrame = pd.DataFrame()
        self.volumes: pd.DataFrame = pd.DataFrame()
        self.data: pd.DataFrame = pd.DataFrame()
        self.models: Dict[str, Any] = {}
        self.metrics: Dict[str, Dict[str, float]] = {}
        self._training_sets: Dict[str, Tuple[pd.DataFrame, pd.Series, pd.Index, List[str]]] = {}
        # Per-signal (not per model_key) honest eligibility bookkeeping --
        # see _mark_eligibility()'s docstring and
        # docs/plans/FORECAST_BACKFILL_PLAN.md's WP2 section. Populated only
        # for signals that declare non-empty meta_label_features (i.e. the
        # BACKFILL_ELIGIBLE_SIGNAL_IDS universe) AND were actually attempted
        # this run (not filtered out by self.strategy_ids). Deliberately kept
        # separate from self.metrics -- a signal that never produced a
        # trained model must never gain a fabricated zero-valued metrics
        # row (CONSTRAINT #4); this dict is where its real reason lives.
        self.eligibility: Dict[str, Dict[str, Any]] = {}
        # Tickers for which no real provider (FMP nor CompositeProvider) returned
        # data. They are dropped from the run and recorded via the 3-strike rule.
        self.dropped_tickers: List[str] = []
        # The symbols this run was ASKED to train on, snapshotted at the top of
        # step 1 before it removes the ones it could not serve (r19-05; the
        # floor in _build_training_set measures survivors against this).
        self._requested_tickers: Optional[List[str]] = None
        # Backfill-only "pseudo-signal" modules -- deliberately never
        # registered in signals.registry.global_registry (so they can never
        # reach live production scoring). None are populated today: the one
        # user, the quarantined VRP premium-selling proxy, was removed with
        # the options desk (2026-09, step 4a).
        # See _get_module()'s docstring for why every other step's module
        # lookup must go through it instead of global_registry.get() directly.
        self._proxy_modules: Dict[str, Any] = {}

    def _get_module(self, name: str) -> Optional[Any]:
        """Look up a module by name across BOTH the real
        signals.registry.global_registry AND this engine's own
        self._proxy_modules -- the single lookup every step (3 onward) must
        use instead of calling global_registry.get() directly.

        global_registry.get() RAISES KeyError for an unregistered name (it
        does not return None) -- every existing `if not module: ...`
        defensive check in this file relies on getting a genuine None back,
        which was previously dead code (self.active_strategies is built
        exclusively from real registry entries in step 3, so every name
        already reaching these checks was guaranteed to exist). Backfill-only
        proxy modules break that guarantee -- their name is never in
        global_registry -- so this helper restores the graceful-None
        contract those checks already assume, for both real and proxy names.
        """
        from signals.registry import global_registry

        try:
            return global_registry.get(name)
        except KeyError:
            return self._proxy_modules.get(name)

    def _mark_eligibility(
        self, name: str, *, trained: Optional[bool] = None, reason: Optional[str] = None,
    ) -> None:
        """Best-effort per-signal eligibility bookkeeping for the Forecast
        Backfill screen's honest "why didn't this signal train" reporting.

        Creates ``self.eligibility[name]`` on first call (a signal is only
        ever marked once it's known to declare non-empty meta_label_features
        -- see the call sites in step 3/step 5/_build_training_set). A
        genuine training success (``trained=True``, called once per
        model_type the moment ANY horizon actually produces a model) always
        wins and clears any earlier failure reason -- a signal that trains
        at one horizon but hits "insufficient samples" at another is
        reported as trained, not blocked. Never raises (CONSTRAINT #6): a
        bookkeeping bug must never abort a real training run.
        """
        try:
            entry = self.eligibility.setdefault(
                name, {"declares_meta_label_features": True, "trained": False, "reason": None},
            )
            if trained is True:
                entry["trained"] = True
                entry["reason"] = None
            elif reason is not None and not entry["trained"]:
                entry["reason"] = reason
        except Exception as exc:
            logger.debug("_mark_eligibility bookkeeping failed for %s: %s", name, exc)

    def step_1_fetch_data(self) -> pd.DataFrame:
        """Step 1: Fetch daily OHLCV price and volume data using FMP or fallback providers.

        With ``use_fmp`` the bars come from the FMP bar store
        (``data/eod_bar_store.py``) through a bulk job admitted by
        ``data/fmp_usage.py``, printed with the remaining budget. A whole-list
        refusal raises ``data.fmp_usage.NotAdmitted`` before any request,
        records no watchlist strike and tries no other provider. A ticker the
        job did not serve (outside the admitted prefix, refused inside the job,
        an outage, not fetched) is dropped from this run with no strike and no
        yfinance fallback: a local budget rule is not evidence the symbol has
        no data."""
        logger.info("[*] Step 1: Fetching historical data for %d tickers...", len(self.tickers))
        self._requested_tickers = list(dict.fromkeys(self.tickers))
        price_dict: Dict[str, pd.Series] = {}
        volume_dict: Dict[str, pd.Series] = {}
        refused: List[str] = []

        # Sourcing via the FMP bar store (PR 2b, plan
        # .claude/fmp_bar_store_implementation_plan.md): one job admitted by
        # data/fmp_usage.py tops the store up (only what it lacks), then each
        # ticker is read offline; no plain historical_eod call (it was silently
        # capped near 5,000 rows). need_ohlc also fills Volume on Close-only
        # seeded rows (step 2 drops a row with no Volume). A whole-list refusal
        # raises NotAdmitted before any request (PR 2a). A ticker the job could
        # not serve (refused inside the job, an outage, not fetched) is not a
        # watchlist strike and gets no CompositeProvider/yfinance fallback: it
        # is dropped from this run only.
        unavailable: Dict[str, str] = {}
        from data import eod_bar_store

        store_on = eod_bar_store.store_enabled()
        if store_on and not self.use_fmp:
            # While the store is on, no EOD history is fetched outside it or
            # without admission (review finding e): a provider-only run is refused.
            raise RuntimeError(
                "forecast backfill: use_fmp=False is refused while EOD_BAR_STORE_ENABLED is on (daily bars "
                "come only from the FMP bar store); run with FMP, or switch the store off for a provider run")
        if self.use_fmp:
            from data.fmp_usage import NotAdmitted

            try:
                res = eod_bar_store.load_frames(
                    "forecast_backfill", list(self.tickers), eod_bar_store.RETURNS_VARIANT,
                    self.start_date, self.end_date, need_ohlc=True,
                    force=bool(getattr(self, "force_fmp_admission", False)),
                    echo=lambda line: print(line, file=sys.stderr),
                )
            except Exception as exc:
                # Our own failure is never the ticker's: no strike, no fallback.
                logger.warning("FMP bar store unavailable (%s); no FMP bars this run.", exc)
                res = None
                unavailable = {t: f"error:{type(exc).__name__}" for t in self.tickers}
            if res is not None:
                if res.job is not None and res.job.refused:
                    raise NotAdmitted(res.job)
                if res.job is not None and not res.job.complete:
                    # Never train on a budget-truncated prefix (plan section 4.3); the
                    # prefix's bars stay in the store for the next run.
                    raise eod_bar_store.PartialAdmission(res.job)
                for ticker, frame in res.frames.items():
                    close = frame["Close"].dropna()
                    if close.empty:
                        continue
                    price_dict[ticker] = close.rename(ticker)
                    volume_dict[ticker] = frame["Volume"].rename(ticker)
                unavailable = dict(res.unavailable)
                if store_on:
                    # A definite empty store answer: dropped with no strike, and no
                    # other provider is asked (review finding e).
                    for t in self.tickers:
                        if t not in price_dict and t not in unavailable:
                            unavailable[t] = "no FMP bars in the window"
            refused = [t for t in self.tickers if t in unavailable]
            if refused:
                logger.warning(
                    "FMP bars unavailable for %d ticker(s) (no strike, no yfinance fallback): %s",
                    len(refused), {t: unavailable[t] for t in refused},
                )

        if refused:
            for t in refused:
                if t in self.tickers:
                    self.tickers.remove(t)
            self.dropped_tickers = list(refused)

        # Fallback to CompositeProvider / HistoricalStore if FMP returned partial/no data
        missing_tickers = [] if store_on else [t for t in self.tickers
                                               if (t not in price_dict or price_dict[t].empty) and t not in refused]
        if missing_tickers:
            try:
                from data.market_data import CompositeProvider, MarketDataError
                provider = CompositeProvider()
                for ticker in missing_tickers:
                    try:
                        bars = provider.get_intraday_bars(ticker, lookback_days=3000, interval="1d")
                        if isinstance(bars, pd.DataFrame) and not bars.empty and "Close" in bars.columns:
                            price_dict[ticker] = bars["Close"].rename(ticker)
                            if "Volume" in bars.columns:
                                volume_dict[ticker] = bars["Volume"].rename(ticker)
                    except MarketDataError as exc:
                        logger.warning("CompositeProvider intraday/daily bars failed for %s: %s", ticker, exc)
            except Exception as exc:
                logger.warning("CompositeProvider fallback failed: %s", exc)

        # Fallback if zero real data returned
        still_missing = [t for t in self.tickers if t not in price_dict or price_dict[t].empty]

        # Record fetch outcomes for the 3-strike permanent-removal rule
        # (pilots.watchlist_writer.record_fetch_failures) unconditionally --
        # not only when this run had a miss -- so a ticker that succeeds
        # resets its strike counter to zero even on a run where every OTHER
        # ticker failed. Without this, "3 consecutive failures" silently
        # degrades into "3 failures ever", since a stale strike from weeks
        # ago would never be cleared by a later success.
        succeeded = [t for t in self.tickers if t not in still_missing]
        try:
            from pilots.watchlist_writer import record_fetch_failures
            permanently_removed = record_fetch_failures(
                [t for t in still_missing if t not in refused], succeeded_symbols=succeeded)
            if permanently_removed:
                logger.warning(
                    "Permanently removed %d ticker(s) from watchlist.txt due to 3 consecutive failures: %s",
                    len(permanently_removed), permanently_removed,
                )
        except Exception as exc:
            logger.warning("Failed to record fetch failures or update watchlist.txt: %s", exc)

        if still_missing:
            self.dropped_tickers = list(refused) + list(still_missing)
            logger.warning(
                "No real data (FMP nor CompositeProvider) for %d ticker(s) — "
                "dropping them from the current run: %s.",
                len(still_missing), still_missing,
            )
            for t in still_missing:
                if t in self.tickers:
                    self.tickers.remove(t)

        self.prices = pd.DataFrame(price_dict).dropna(how="all")
        self.volumes = pd.DataFrame(volume_dict).dropna(how="all")
        logger.info("[+] Step 1 complete. Prices shape: %s", self.prices.shape)
        return self.prices

    def step_2_calculate_technical_features(self) -> pd.DataFrame:
        """Step 2: Vectorized contextual technical feature engineering."""
        logger.info("[*] Step 2: Calculating technical features...")
        features_list: List[pd.DataFrame] = []

        # Sector-Neutral Earnings-Quality (SNEQR) raw inputs -- accrual_ratio/
        # gross_profitability (real SEC EDGAR XBRL, per-ticker) and sector
        # (forecasting/data/ticker_sectors.csv) -- are signals/
        # sector_quality_rank.py's declared required inputs and are OFF by
        # default (see settings.FORECAST_BACKFILL_SNEQR_QUALITY_FACTS_ENABLED's
        # own docstring): no network call, no new columns, byte-identical to
        # pre-2026-09 behavior unless explicitly enabled. ticker_sectors is
        # loaded ONCE here (a single CSV read), not per ticker in the loop
        # below.
        sneqr_enabled = getattr(settings, "FORECAST_BACKFILL_SNEQR_QUALITY_FACTS_ENABLED", False)
        ticker_sectors: Dict[str, str] = {}
        fetch_sneqr_quality_facts = None
        if sneqr_enabled:
            from data.sneqr_quality_facts import fetch_sneqr_quality_facts, load_ticker_sectors
            ticker_sectors = load_ticker_sectors()

        for ticker in self.prices.columns:
            if ticker not in self.volumes.columns:
                continue
            df = pd.DataFrame({
                "Close": self.prices[ticker],
                "Volume": self.volumes[ticker]
            }).dropna()

            if len(df) < max(self.momentum_window, self.vol_long_window):
                continue

            # Daily return
            df["Return"] = df["Close"].pct_change()

            # Volatility (Short & Long rolling standard deviation annualized)
            df["Vol_20"] = df["Return"].rolling(window=self.vol_short_window).std() * np.sqrt(252)
            df["Vol_50"] = df["Return"].rolling(window=self.vol_long_window).std() * np.sqrt(252)

            # RSI: the live Wilder RSI (processing_engine), not a simple mean.
            # Live is fixed at 14 (LIVE_FEATURE_WINDOWS).
            df["RSI_14"] = ta.rsi(df["Close"], length=self.rsi_window)

            # MACD (12, 26 default)
            ema_fast = df["Close"].ewm(span=self.macd_fast, adjust=False).mean()
            ema_slow = df["Close"].ewm(span=self.macd_slow, adjust=False).mean()
            df["MACD"] = ema_fast - ema_slow
            df["MACD_Line"] = df["MACD"]
            df["MACD_Signal"] = df["MACD_Line"].ewm(span=9, adjust=False).mean()

            # Volume Ratio (Current Volume / 20-day MA Volume)
            vol_ma = df["Volume"].rolling(window=self.vol_ratio_window).mean()
            df["Vol_Ratio"] = df["Volume"] / vol_ma.replace(0.0, np.nan)

            # Additional features for various signals
            df["ROC_12M"] = df["Close"].shift(1) / df["Close"].shift(253) - 1.0
            df["ROC_6M"] = df["Close"].shift(1) / df["Close"].shift(127) - 1.0
            # ROC_5 / ROC_20: shorter-window siblings of ROC_12M/ROC_6M above, needed by
            # signals/options_flow_sentiment.py's declared meta_label_features -- were
            # previously never computed here, so _resolve_meta_features() silently
            # dropped both every time a model trained (7 of 9 declared features used,
            # not 9). Same shift(1) no-lookahead convention as ROC_12M/ROC_6M, and must
            # stay IDENTICAL to processing_engine.py::calculate_technical_metrics()'s
            # live ROC_5/ROC_20 formula (a sibling agent is adding it there in this same
            # change) so training and live inference see the same feature definition.
            df["ROC_5"] = df["Close"].shift(1) / df["Close"].shift(6) - 1.0
            df["ROC_20"] = df["Close"].shift(1) / df["Close"].shift(21) - 1.0
            # An EWMA vol, NOT the live GJR-GARCH fit (too slow to refit per
            # row here). It only scales timeseries_momentum's score, whose
            # sign alone is trained on; never declare it in a module's
            # meta_label_features.
            daily_returns = df["Close"].pct_change().shift(1)
            ewma_var = daily_returns.pow(2).ewm(alpha=0.06, adjust=False).mean()
            df["GARCH_Vol"] = np.sqrt(ewma_var * 252.0)
            df["SMA_5"] = df["Close"].rolling(5).mean()
            df["SMA_200"] = df["Close"].rolling(200).mean()
            df["RSI_2"] = ta.rsi(df["Close"], length=2)

            if sneqr_enabled:
                # PIT accrual_ratio/gross_profitability -- same merge_asof
                # forward-fill mechanism scripts/refresh_validations.py::
                # _build_sector_quality_rank_adapter already validated live
                # against SEC EDGAR (~99% coverage on a 100-name S&P slice,
                # see docs/signals/sector_quality_rank.md). A ticker whose
                # EDGAR fetch fails entirely (no CIK, no facts) degrades to
                # all-NaN for both columns here -- excluded from ranking at
                # every date downstream, never fabricated (CONSTRAINT #4),
                # never raises (CONSTRAINT #6, fetch_sneqr_quality_facts's
                # own contract).
                facts_df = fetch_sneqr_quality_facts(ticker)
                if not facts_df.empty:
                    daily = pd.merge_asof(
                        pd.DataFrame(index=df.index),
                        facts_df,
                        left_index=True,
                        right_index=True,
                        direction="backward",
                    )
                    daily.index = df.index
                    df["accrual_ratio"] = pd.to_numeric(daily["accrual_ratio"], errors="coerce")
                    df["gross_profitability"] = pd.to_numeric(daily["gross_profitability"], errors="coerce")
                else:
                    df["accrual_ratio"] = np.nan
                    df["gross_profitability"] = np.nan
                # A CURRENT sector snapshot applied across the full backtest
                # history -- the same accepted approximation
                # scripts/refresh_validations.py::_load_ticker_sectors
                # documents (no PIT sector history exists anywhere in this
                # repo). A ticker absent from the CSV gets "N/A", matching
                # dto_models.py::FundamentalDataDTO.sector's own established
                # "no sector data" default (the same convention the live
                # per-cycle path already uses) -- never a fabricated real
                # sector name.
                df["sector"] = ticker_sectors.get(ticker, "N/A")

            df["Ticker"] = ticker
            features_list.append(df)

        if not features_list:
            raise ValueError("Insufficient history across tickers to compute technical features.")

        concat_df = pd.concat(features_list).reset_index()
        date_col = "index" if "index" in concat_df.columns else "date" if "date" in concat_df.columns else concat_df.columns[0]
        concat_df.rename(columns={date_col: "Date"}, inplace=True)
        concat_df.set_index(["Date", "Ticker"], inplace=True)
        self.data = concat_df
        logger.info("[+] Step 2 complete. Features dataset shape: %s", self.data.shape)
        return self.data

    def _compute_xsec_12_1m_wide(self, skip_days: int = 22, lookback_days: int = 252) -> pd.DataFrame:
        """Cross-sectional 12-1m momentum return, at EVERY historical date.

        Mirrors ``main_orchestrator.py::compute_xsec_momentum_ranks``'s
        formula (``r = price[t-skip_days] / price[t-lookback_days] - 1``,
        default skip=22≈1 month, lookback=252≈12 months) exactly, but
        generalized from a single current-row snapshot to a full,
        vectorized, per-date series via ``shift`` -- lookahead-free by
        construction (every value at row t depends only on rows strictly
        before t), matching this codebase's causal-shift convention.

        Returns
        -------
        pd.DataFrame
            Wide (Date index x Ticker columns), same shape as ``self.prices``.
            NaN wherever either shifted price is unavailable (insufficient
            history for that ticker/date) -- never fabricated.
        """
        return self.prices.shift(skip_days) / self.prices.shift(lookback_days) - 1.0

    def _run_cross_sectional_module(
        self, module, xsec_return_wide: pd.DataFrame, make_context,
    ) -> pd.DataFrame:
        """Run a module whose ``pre_compute`` is overridden across every
        historical date in this backfill window, mirroring the real
        two-phase hook pattern (``signals.registry.SignalRegistry.
        run_pre_compute`` in production): once PER DATE, ``pre_compute()``
        ranks that day's cross-section from a per-date ``Symbol`` +
        ``XSec_12_1M`` universe slice, then ``compute()`` is called once per
        ticker active on that date, exactly as the module itself defines it
        -- this backfiller never bypasses or reimplements the module's own
        ranking logic, only supplies the per-date input its pre_compute
        contract expects.

        A fresh ``SignalContext`` is constructed per date (via
        ``make_context``) so ``context.xsec_percentile_ranks`` from one date
        can never leak into another's rank lookup.

        Vectorized fast path
        ---------------------
        ``ranks_wide`` (a Date x Ticker wide frame of cross-sectional
        percentile ranks) is computed ONCE here via a single vectorized
        ``signals.rank_utils.unit_rank_rows`` call over the entire
        historical panel -- the exact same per-date rank formula
        ``pre_compute()`` computes today (see ``CrossSectionalMomentumSignal
        .pre_compute``), just batched across every date at once instead of
        looped. If ``module.compute_batch_xsec(ranks_wide)`` returns
        something other than ``None`` (see ``SignalModule
        .compute_batch_xsec``'s docstring in signals/base.py), this
        ENTIRELY skips the per-date and per-ticker Python loops below --
        at ~1000 trading days x up to 515 tickers that loop is up to ~500K
        Python-level calls into ``pre_compute()``/``compute()``. Any module
        that doesn't implement the hook (returns ``None``, the base-class
        default) falls through to the existing double loop UNCHANGED --
        that loop remains the correctness fallback for any other
        cross-sectional module.
        """
        # (rank - 1) / (N - 1) per date, NaN for a date with < 2 valid
        # returns -- the same rank CrossSectionalMomentumSignal.pre_compute
        # stores (signals/rank_utils.py::unit_rank).
        from signals.rank_utils import unit_rank_rows
        ranks_wide = unit_rank_rows(xsec_return_wide)
        batch_scores = module.compute_batch_xsec(ranks_wide)
        if batch_scores is not None:
            # future_stack=True keeps NaN entries (old dropna=False
            # behavior, without the deprecation warning) so a (Date,
            # Ticker) combination the module didn't score reindexes to NaN
            # below rather than silently vanishing.
            scores = batch_scores.stack(future_stack=True).reindex(self.data.index)
            # confidence/explanation/meta_label_proba are unused downstream
            # (see compute_batch_xsec's docstring) -- confidence = |score|
            # is a cheap, cheap-to-justify one-line vectorized fill rather
            # than an arbitrary constant; NaN score -> 0.0 confidence,
            # matching the slow path's default-0.0-until-computed initial
            # value for any (date, ticker) it never visits either.
            confidences = scores.abs().fillna(0.0)
            explanations = pd.Series("", index=self.data.index, dtype=object)
            return pd.DataFrame(
                {
                    "score": scores,
                    "confidence": confidences,
                    "explanation": explanations,
                    "meta_label_proba": 1.0,
                },
                index=self.data.index,
            )

        scores = pd.Series(np.nan, index=self.data.index, dtype=float)
        confidences = pd.Series(0.0, index=self.data.index, dtype=float)
        explanations = pd.Series("", index=self.data.index, dtype=object)

        for date, group in self.data.groupby(level="Date"):
            if date not in xsec_return_wide.index:
                continue
            day_returns = xsec_return_wide.loc[date]
            # Ticker-indexed AND carrying an explicit "Symbol" column,
            # matching main_orchestrator.py's dashboard_df convention that
            # every pre_compute override in this codebase is actually
            # written against. This matters beyond style:
            # CrossSectionalMomentumSignal.pre_compute() re-derives its own
            # index from the "Symbol" column (`.set_index(SYMBOL_COL)`), so
            # it would tolerate a default RangeIndex fine. (LGBMRankerSignal
            # re-keys by "Symbol" itself since 2026-11 and leaves
            # `context.lgbm_scores` empty when it measured nothing, so its
            # old RangeIndex trap no longer applies; the explicit index is
            # kept for every other pre_compute written against it.)
            universe_df = pd.DataFrame(
                {
                    "Symbol": day_returns.index,
                    "XSec_12_1M": day_returns.values,
                },
                index=day_returns.index,
            )
            # Widen with sector_quality_rank's raw inputs (sector,
            # accrual_ratio, gross_profitability) when step 2 joined them in
            # -- see settings.FORECAST_BACKFILL_SNEQR_QUALITY_FACTS_ENABLED.
            # REQUIRED, not optional: sector_quality_rank.pre_compute() reads
            # its raw inputs from the universe_df IT IS HANDED, never from
            # self.data directly -- without this widening it would keep
            # seeing only Symbol/XSec_12_1M and degrade to empty ranks
            # regardless of what step 2 computed. A ticker present in
            # day_returns but absent from `group` for this date (e.g.
            # dropped by step 2's own minimum-history requirement) gets NaN
            # accrual_ratio/gross_profitability (never fabricated) and
            # "N/A" sector (matching dto_models.py::FundamentalDataDTO
            # .sector's own "no sector data" convention). No-op for every
            # other cross-sectional module (cross_sectional_momentum,
            # options_flow_sentiment) whose pre_compute never reads these
            # columns.
            if "sector" in group.columns:
                sector_series = group["sector"].droplevel("Date").reindex(day_returns.index)
                universe_df["sector"] = sector_series.fillna("N/A")
            if "accrual_ratio" in group.columns:
                universe_df["accrual_ratio"] = group["accrual_ratio"].droplevel("Date").reindex(day_returns.index)
            if "gross_profitability" in group.columns:
                universe_df["gross_profitability"] = group["gross_profitability"].droplevel("Date").reindex(day_returns.index)
            context = make_context()
            module.pre_compute(universe_df, context)

            # NOTE: kept as a plain iterrows() loop, not a to_dict('records')-based
            # rewrite. That rewrite still allocated a fresh pd.Series per row (the
            # same per-row cost iterrows() already pays), plus the added upfront
            # cost of materializing to_dict('records') for the whole group -- no
            # real speedup -- while introducing a silent-data-loss risk if `group`
            # ever gains two identically-named columns (to_dict('records') keeps
            # only the last value per duplicate key; a Series slice does not). A
            # genuine fix here needs SignalModule.compute()'s pd.Series-typed
            # contract to accept a Mapping instead, not another row-construction
            # swap.
            #
            # options_flow_sentiment momentum-proxy suppression (WP5): this
            # engine's synthetic pre_compute() above never carries real UOA
            # (unusual-options-activity) flow data (load_uoa_records() finds
            # nothing to load in a backfill run), so options_flow_sentiment's
            # own legitimate live-production fallback -- a price-momentum
            # proxy keyed off ROC_5/ROC_20, see
            # signals/options_flow_sentiment.py::compute()'s "Fallback to
            # velocity / momentum proxy" block -- would otherwise fire on
            # every row reaching this loop (options_flow_sentiment overrides
            # pre_compute, so it is dispatched here, through the SCALAR
            # compute() path, not compute_vectorized()), training a
            # meta-labeler on pure price momentum mislabelled as options
            # flow sentiment. compute()'s fallback check is a column-
            # PRESENCE test on the row it's handed ("ROC_5" in row and
            # "ROC_20" in row), so dropping the two trigger columns from the
            # per-date row source fed into THIS loop suppresses the fallback
            # without touching self.data itself (every other module's view
            # of it, AND this signal's own meta_label_features resolution in
            # step 5's _resolve_meta_features, which reads self.data
            # directly) or signals/options_flow_sentiment.py's live
            # per-ticker behavior at all. See
            # docs/plans/FORECAST_BACKFILL_PLAN.md's WP5 section and
            # docs/signals/options_flow_sentiment.md's "Backfill-Screen Live
            # Meta-Labeler Bridge" section for the full writeup.
            row_source = group
            if getattr(module, "name", None) == "options_flow_sentiment":
                row_source = group.drop(columns=["ROC_5", "ROC_20"], errors="ignore")

            for idx, row in row_source.iterrows():
                ticker = idx[1]  # self.data's index is (Date, Ticker)
                row_with_symbol = row.copy()
                row_with_symbol["Symbol"] = ticker
                out = module.compute(row_with_symbol, context)
                scores[idx] = out.score
                confidences[idx] = out.confidence
                explanations[idx] = out.explanation

        return pd.DataFrame(
            {
                "score": scores,
                "confidence": confidences,
                "explanation": explanations,
                "meta_label_proba": 1.0,
            },
            index=self.data.index,
        )

    def step_3_generate_primary_signals(self) -> pd.DataFrame:
        """Step 3: Generate primary signals dynamically from global_registry.

        Cross-sectional modules (those overriding ``pre_compute`` -- e.g.
        ``cross_sectional_momentum``; detected structurally via
        ``type(module).pre_compute is not SignalModule.pre_compute``, never
        by hardcoding a strategy name) go through
        ``_run_cross_sectional_module``, which replays the real two-phase
        hook pattern once per historical date (see that method's docstring
        and ``_compute_xsec_12_1m_wide`` for the lookahead-free per-date
        cross-sectional input). Every other module keeps the original
        single-shot ``compute_vectorized(self.data, context)`` call --
        unchanged, still the fast path for the common (non-cross-sectional)
        case.
        """
        logger.info("[*] Step 3: Generating primary signals from registry...")
        from signals.registry import global_registry
        from signals.base import SignalContext, SignalModule
        from dto_models import MarketBarDTO, FundamentalDataDTO, MacroEconomicDTO
        import numpy as np

        self.active_strategies = []

        # Build dummy context. Two independent construction bugs fixed here:
        # `date` is a required positional arg on MarketBarDTO (no default),
        # and SignalContext's field is `bar`, not `market_bar` -- both were
        # a guaranteed TypeError on every call, not a degraded-but-working
        # path (see signals/base.py's SignalContext dataclass).
        dummy_bar = MarketBarDTO(date=datetime.now(timezone.utc), ticker="DUMMY", open_price=0, high_price=0, low_price=0, close_price=0, volume=0)
        dummy_fundamentals = FundamentalDataDTO(ticker="DUMMY", pe_ratio=0, pb_ratio=0, dividend_yield=0, book_value=0, eps_trailing=0, dividend_growth_rate=0, payout_ratio=0, sector="N/A", company_name="DUMMY", market_cap=0)
        dummy_macro = MacroEconomicDTO(yield_curve_10y_2y=0, high_yield_oas=0, inflation_rate=0, sahm_rule_indicator=0, vix_value=15, hmm_risk_on_probability=None)

        def make_context() -> SignalContext:
            # A fresh SignalContext per call -- xsec_percentile_ranks (and
            # any other per-cycle field) must never be shared/mutated across
            # unrelated calls (different dates, or a cross-sectional module
            # vs. every other module in the same step_3 run).
            return SignalContext(bar=dummy_bar, fundamentals=dummy_fundamentals, macro=dummy_macro)

        context = make_context()
        xsec_return_wide: Optional[pd.DataFrame] = None  # computed lazily, at most once

        for name, module in global_registry.get_all().items():
            if self.strategy_ids and name not in self.strategy_ids:
                continue

            # This engine's sole purpose is meta-label training/export (see
            # module docstring). A module with no (non-empty)
            # meta_label_features can never reach step 5's training gate
            # ("skipping training" branch) or export_results()'s
            # _has_trained_model filter, regardless of what step 3 computes
            # for it here -- so computing anything for it in step 3 (the
            # per-date/per-ticker cross-sectional replay in particular,
            # which is the dominant cost of this whole pipeline) is pure
            # waste. Skipping here, before the cross-sectional pre_compute
            # path is ever reached, is what actually eliminates the
            # ~500K-call replay for every such module (e.g. news_catalyst,
            # multifactor, macro_regime, lgbm_ranker -- NOT sector_quality_rank,
            # which does declare meta_label_features and is skipped here only
            # if it also fails required_features/produces an all-NaN Signal).
            if not getattr(module, "meta_label_features", []):
                logger.debug(f"Skipping {name}: no meta_label_features declared (never trainable).")
                continue

            # This module IS one of the Forecast-Backfill-eligible signals --
            # give it an eligibility entry now so it appears (with an honest
            # reason) even if every check below fails, rather than being
            # invisible to the screen's "eligible signals not trained"
            # reporting.
            self._mark_eligibility(name)

            missing = [f for f in module.required_features if f not in self.data.columns]
            if missing:
                logger.debug(f"Skipping {name} due to missing features: {missing}")
                self._mark_eligibility(name, reason=f"missing_required_features:{missing}")
                continue

            try:
                needs_precompute = type(module).pre_compute is not SignalModule.pre_compute
                if needs_precompute:
                    if xsec_return_wide is None:
                        xsec_return_wide = self._compute_xsec_12_1m_wide()
                    out_df = self._run_cross_sectional_module(module, xsec_return_wide, make_context)
                else:
                    out_df = module.compute_vectorized(self.data, context)

                if "score" in out_df.columns:
                    signal_col = np.sign(out_df["score"]).replace(0, np.nan)
                    self.data[f"{name}_Signal"] = signal_col

                    features_to_use = getattr(module, "meta_label_features", [])
                    for feat in features_to_use:
                        if feat in out_df.columns:
                            self.data[f"{name}_{feat}"] = out_df[feat]

                    self.active_strategies.append(name)
            except Exception as e:
                logger.warning(f"Error computing vectorized signal for {name}: {e}")
                self._mark_eligibility(name, reason=f"compute_error:{type(e).__name__}: {e}")

        logger.info(f"[+] Step 3 complete. Primary signals generated for: {self.active_strategies}")
        return self.data

    def step_4_create_meta_targets(self) -> pd.DataFrame:
        """Step 4: Create binary meta-labels for all configured horizons."""
        logger.info("[*] Step 4: Creating binary meta-labels for horizons...")

        from signals.registry import global_registry
        all_horizons = set(self.horizons)
        for name in self.active_strategies:
            module = self._get_module(name)
            if module and getattr(module, "meta_label_horizons", []):
                all_horizons.update(module.meta_label_horizons)

        for h in all_horizons:
            forward_returns = self.prices.shift(-h) / self.prices - 1.0
            forward_stacked = forward_returns.unstack().swaplevel()

            self.data[f"Fwd_Return_{h}d"] = forward_stacked.reindex(self.data.index)

            for name in self.active_strategies:
                match = np.sign(self.data[f"Fwd_Return_{h}d"]) == np.sign(self.data[f"{name}_Signal"])
                self.data[f"{name}_Target_{h}d"] = match.astype(int)
                
                isna_mask = self.data[f"Fwd_Return_{h}d"].isna() | self.data[f"{name}_Signal"].isna()
                self.data.loc[isna_mask, f"{name}_Target_{h}d"] = np.nan

        logger.info("[+] Step 4 complete. Meta-targets created.")
        return self.data

    def _resolve_meta_features(self, model_type: str, features_raw: List[str]) -> List[str]:
        """Resolve a module's declared ``meta_label_features`` against the
        actual columns of ``self.data``.

        A feature is preferentially resolved to its strategy-namespaced
        column (``f"{model_type}_{feature}"``, written by step 3 for
        module-specific outputs, e.g. a signal's own z-score) and otherwise
        falls back to the shared/global technical column of the same name
        (written by step 2). Any feature that resolves to neither is
        dropped rather than raising -- a module free to declare features
        this engine doesn't (yet) compute, and simply not train/infer on
        the ones it can't resolve.

        Called identically from both step 5 (training) and step 6
        (inference) so the exact same column set/order is used for both --
        a classifier fit on one feature set and queried with a different
        one raises a hard sklearn feature-mismatch error at inference time.
        """
        resolved: List[str] = []
        for f in features_raw:
            namespaced = f"{model_type}_{f}"
            if namespaced in self.data.columns:
                resolved.append(namespaced)
            elif f in self.data.columns:
                resolved.append(f)
        return resolved

    def _requested_universe(self) -> List[str]:
        """The symbols this run was asked to train on (de-duplicated).

        Step 1 snapshots ``self.tickers`` before removing the tickers it could
        not serve; when step 1 never ran (callers that assign
        ``prices``/``volumes`` directly) the current tickers plus the recorded
        drops are the best honest reconstruction.
        """
        if self._requested_tickers is not None:
            return list(self._requested_tickers)
        return list(dict.fromkeys([*self.tickers, *self.dropped_tickers]))

    def _build_training_set(self, model_type: str, h: int) -> Optional[Tuple[pd.DataFrame, pd.Series, pd.Index, List[str]]]:
        from signals.registry import global_registry
        module = self._get_module(model_type)
        if not module:
            return None
            
        features_raw = getattr(module, "meta_label_features", [])
        if not features_raw:
            return None
            
        resolved_features = self._resolve_meta_features(model_type, features_raw)
        if not resolved_features:
            return None

        target_col = f"{model_type}_Target_{h}d"
        if target_col not in self.data.columns:
            return None
            
        clean_df = self.data.dropna(subset=resolved_features + [target_col]).copy()
        clean_df.sort_index(level="Date", inplace=True)

        if len(clean_df) < 30:
            logger.warning("Insufficient samples (%d) for %s_%dd model. Skipping.", len(clean_df), model_type, h)
            self._mark_eligibility(model_type, reason=f"insufficient_samples:{len(clean_df)}_for_{h}d")
            return None

        # r19-05 (operator decision 2026-12-03): the same thin-panel floor
        # scripts/train_meta_labelers.py applies (br004). Survivors are the
        # distinct symbols with a usable row for THIS combo. Refused before any
        # fit, pickle, inference checkpoint or registry write: returning None
        # leaves self.models/_training_sets empty for the combo, so step 7
        # never reaches register_backfill_model, and an existing pickle or
        # registry row is never touched.
        from ml.meta_panel_floor import CROSS_SECTIONAL_SIGNAL_IDS, panel_refusal_reason

        requested = self._requested_universe()
        surviving = clean_df.index.get_level_values("Ticker").unique()
        refusal = panel_refusal_reason(
            model_type, requested, surviving, cross_sectional=model_type in CROSS_SECTIONAL_SIGNAL_IDS,
        )
        if refusal is not None:
            logger.warning(
                "Backfill meta-labeler %s_%dd: %s -- not trained; any existing model "
                "and registry row are left unchanged.", model_type, h, refusal,
            )
            self._mark_eligibility(model_type, reason=f"thin_panel:{refusal}")
            return None

        X = clean_df[resolved_features]
        y = clean_df[target_col].astype(int)
        dates = clean_df.index.get_level_values("Date")
        return X, y, dates, resolved_features

    def step_5_backtrain_meta_labelers(self) -> Dict[str, Any]:
        """Step 5: Train multi-horizon Meta-Labeling models on chronological train/test split.

        Each row's target label (``{model_type}_Target_{h}d``) is derived from a
        forward return that looks ``h`` trading days ahead of that row's date
        (see ``step_4_create_meta_targets``). A naive split at ``split_date``
        therefore leaks test-period price information into training: every
        training row within ``h`` days of the boundary has a label computed
        from data that falls inside the test window. This purges/embargoes the
        last ``h`` dates before the split out of the training set — the same
        overlapping-label leakage class this platform already guards against
        elsewhere (``validation/purged_cv.py``, the archived CNN-LSTM purged train/val
        split in ``legacy/forecasting/cnn_lstm_forecaster.py``) — so the reported OOS accuracy/AUC
        isn't inflated by boundary leakage.

        Checkpointing (interleaved training + inference): immediately after
        each combo's ``clf_final`` is trained and its ``.pkl`` saved, this
        loop now ALSO calls ``_infer_one(model_type, h, clf_final)`` (so that
        combo's ``{model_type}_Meta_Prob_{h}d`` column is populated on
        ``self.data`` right away, rather than only after step 6 runs — which,
        pre-fix, meant NOTHING was inferable until every combo across every
        strategy had finished training), invokes ``self.on_combo_trained``
        if one was supplied, and writes a running partial export via
        ``_write_partial_export()``. This is what lets a deadline-triggered
        SIGKILL (``ml/forecast_backfill_job.py::_enforce_deadline``) still
        leave real, usable partial results on disk instead of "nothing was
        saved" — see ``_write_partial_export``'s own docstring for the exact
        files written.
        """
        logger.info("[*] Step 5: Training meta-labelers across models & horizons...")

        from validation.purged_cv import CombinatorialPurgedCV
        from signals.registry import global_registry
        from ml.forecast_backfill_registry_bridge import BACKFILL_ELIGIBLE_SIGNAL_IDS

        for model_type in self.active_strategies:
            module = self._get_module(model_type)
            if not module:
                continue
                
            features_raw = getattr(module, "meta_label_features", [])
            if not features_raw:
                logger.warning("Strategy %s has no meta_label_features defined, skipping training.", model_type)
                self._mark_eligibility(model_type, reason="no_meta_label_features")
                continue
                
            resolved_features = self._resolve_meta_features(model_type, features_raw)

            if not resolved_features:
                logger.warning("Could not resolve any features for %s", model_type)
                self._mark_eligibility(model_type, reason="unresolvable_features")
                continue
                
            horizons_raw = getattr(module, "meta_label_horizons", None) or self.horizons

            for h in horizons_raw:
                train_set = self._build_training_set(model_type, h)
                if not train_set:
                    continue
                
                X, y, dates_only, resolved_features = train_set
                self._training_sets[f"{model_type}_{h}d"] = train_set

                # We need to drop MultiIndex for CombinatorialPurgedCV since it expects a single DateTimeIndex.
                # CombinatorialPurgedCV groups sequentially. We will pass a daily index for purging.
                X_dates = pd.DataFrame(X.values, index=dates_only, columns=X.columns)

                # 1. Dynamic embargo percentage
                unique_dates = len(np.unique(dates_only))
                # embargo_pct = h / unique_dates ensures the index-based embargo size 
                # (n_samples * pct) roughly equals h days of rows.
                embargo_pct = min(0.10, h / unique_dates) if unique_dates > h else 0.01
                cv = CombinatorialPurgedCV(n_splits=10, n_test_splits=2, embargo_pct=embargo_pct)
                
                # 2. Purge windows (t1): each label is prices.shift(-h), so the
                # event ends h TRADING days later, not h calendar days (which
                # under-purged by ~30% and leaked overlapping labels).
                from ml.forecast_backfill_registry_bridge import trading_day_event_ends
                t1 = trading_day_event_ends(dates_only, h, self.prices.index)

                accuracies = []
                aucs = []
                try:
                    for train_idx, test_idx, _ in cv.split(X_dates, y, t1=t1):
                        if len(train_idx) < 10 or len(test_idx) < 10: continue
                        X_train, y_train = X.iloc[train_idx], y.iloc[train_idx]
                        X_test, y_test = X.iloc[test_idx], y.iloc[test_idx]

                        clf = RandomForestClassifier(
                            n_estimators=self.n_estimators, max_depth=self.max_depth,
                            random_state=self.random_state, n_jobs=-1,
                        )
                        clf.fit(X_train, y_train)
                        try:
                            # A single-class training fold has no column 1.
                            probas = clf.predict_proba(X_test)[:, 1]
                        except Exception:  # noqa: BLE001 - degrade to hard predictions
                            probas = None
                        if probas is not None:
                            # Use theta_c threshold to determine predict success (1) vs block (0)
                            y_pred_custom = (probas >= self.theta_c).astype(int)
                            accuracies.append(float(np.mean(y_pred_custom == y_test)))
                            # AUC is undefined for a single-class test fold
                            # (roc_auc_score raises): that fold contributes no
                            # AUC at all -- never a 0.50 stand-in averaged in
                            # as if it were a measured coin-flip (CONSTRAINT #4).
                            try:
                                aucs.append(float(roc_auc_score(y_test, probas)))
                            except Exception:  # noqa: BLE001
                                pass
                        else:
                            y_pred = clf.predict(X_test)
                            accuracies.append(float(np.mean(y_pred == y_test)))
                except Exception as e:
                    logger.warning(f"CPCV failed for {model_type}_{h}d, skipping CV evaluation. {e}")

                # No measured fold -> NaN (unmeasured), never 0.50.
                accuracy = float(np.mean(accuracies)) if accuracies else float("nan")
                auc = float(np.mean(aucs)) if aucs else float("nan")

                # Train final model on ALL data
                clf_final = RandomForestClassifier(
                    n_estimators=self.n_estimators, max_depth=self.max_depth,
                    random_state=self.random_state, n_jobs=-1,
                )
                clf_final.fit(X, y)

                model_key = f"{model_type}_{h}d"
                self.models[model_key] = clf_final
                self.metrics[model_key] = {
                    # None (JSON null) when unmeasured -- the summary JSON is
                    # served verbatim by GET /pilots/forecast_backfill, and a
                    # bare NaN token is not valid JSON for the webapp.
                    "accuracy": round(accuracy, 4) if np.isfinite(accuracy) else None,
                    "auc": round(auc, 4) if np.isfinite(auc) else None,
                    "n_train": len(X),
                    "n_test": 0,
                    "split_date": "CPCV",
                    # "Active" = model_type is one of the canonical, currently-
                    # supported Forecast-Backfill-eligible signals (the same
                    # BACKFILL_ELIGIBLE_SIGNAL_IDS the registry bridge in step 7
                    # uses) -- derived, not a hardcoded name list, so a newly-
                    # eligible signal is never mislabelled "Diagnostic" just
                    # because it postdates whatever list happened to exist when
                    # this field was first written.
                    "is_active": model_type in BACKFILL_ELIGIBLE_SIGNAL_IDS,
                }
                self._mark_eligibility(model_type, trained=True)

                # Save trained model artifact. model_key is built from
                # model_type (a signals.registry.global_registry strategy
                # name -- a hardcoded string on the SignalModule subclass
                # itself, never user input) and h, which _validate_horizons()
                # (called in __init__) already constrains to a small positive
                # int -- this containment check is a second, independent
                # guard against the resolved path ever escaping _MODELS_DIR
                # (defense in depth, not reliance on a single validation
                # layer).
                #
                # Persist clf_final (fit on ALL data above), not the CV loop's
                # per-fold `clf` local -- that variable holds whichever fold
                # trained last (an evaluation-only model deliberately withheld
                # from part of the data), and would be undefined entirely if
                # every CPCV fold was skipped/failed, since it is never
                # assigned outside the loop body.
                # Deliberately NOT "backfill_meta_" -- that prefix is
                # reserved exclusively for step_7_register_live_meta_labelers'
                # MetaLabeler-wrapped, registry-tracked artifacts. These are
                # raw, untyped RandomForestClassifier diagnostic pickles (one
                # per horizon, unconditional on the bridge flag); sharing the
                # "backfill_meta_" glob with step 7's output would let
                # sorted()[-1] pick the wrong (and wrong-typed) file as
                # "latest" for MetaLabeler.load_latest(signal_id,
                # prefix="backfill_meta") -- see the regression test in
                # tests/test_forecast_backfill.py.
                model_path = (_MODELS_DIR / f"backfill_diag_{model_key}.pkl").resolve()
                if not is_confined(model_path, _MODELS_DIR.resolve()):
                    raise ValueError(f"Refusing to write model artifact outside {_MODELS_DIR}: {model_path}")
                from reporting.atomic_write import atomic_write_bytes
                atomic_write_bytes(model_path, pickle.dumps(clf_final))

                logger.info("   [✓] Trained %s. Accuracy: %.4f, AUC: %.4f", model_key, accuracy, auc)

                # Interleave inference with training (see this method's own
                # docstring): this combo's forecast probabilities exist on
                # self.data as soon as its model is trained, not only after
                # every combo across every strategy finishes in step 6.
                self._infer_one(model_type, h, clf_final)

                if self.on_combo_trained is not None:
                    try:
                        self.on_combo_trained(model_key, dict(self.metrics))
                    except Exception as exc:  # noqa: BLE001 - a caller's callback must never abort training
                        logger.warning("on_combo_trained callback failed for %s: %s", model_key, exc)

                self._write_partial_export()

        logger.info("[+] Step 5 complete. Models trained and saved.")
        return self.metrics

    def _infer_one(self, model_type: str, h: int, clf: Optional[Any]) -> None:
        """Populate ``self.data[f'{model_type}_Meta_Prob_{h}d']`` for exactly
        ONE (model_type, horizon) combo.

        Reuses the exact same ``_resolve_meta_features``/valid-mask logic
        step 6 has always used, just narrowed to a single combo so step 5's
        training loop can call it immediately after a combo's model is
        fit — see step 5's own docstring for why. ``step_6_execute_backfill``
        is now a thin wrapper that calls this once per (active strategy,
        horizon) pair, so it stays safe to call again (idempotent re-run
        over whatever's in ``self.models`` at the time).

        ``clf=None`` (no trained model for this horizon — e.g. insufficient
        samples) or no resolvable features degrades the column to NaN, never
        a fabricated confidence value (CONSTRAINT #4) — matches the
        pre-refactor step 6 behavior exactly.
        """
        from signals.registry import global_registry

        module = self._get_module(model_type)
        features_raw = getattr(module, "meta_label_features", []) if module else []
        resolved_features = self._resolve_meta_features(model_type, features_raw)
        prob_col = f"{model_type}_Meta_Prob_{h}d"

        if not resolved_features:
            self.data[prob_col] = np.nan
            return

        valid_mask = self.data[resolved_features].notna().all(axis=1)
        inference_df = self.data[valid_mask]
        X_infer = inference_df[resolved_features]

        if clf is not None and not X_infer.empty:
            probabilities = clf.predict_proba(X_infer)[:, 1]
            self.data.loc[valid_mask, prob_col] = probabilities
        else:
            # No trained model for this horizon (insufficient samples) —
            # NaN, never a fabricated confidence value (CONSTRAINT #4).
            # export_results()'s dropna() then correctly excludes these
            # rows from the exported CSV rather than reporting a fake
            # 100%-confidence probability.
            self.data[prob_col] = np.nan

    def step_6_execute_backfill(self) -> pd.DataFrame:
        """Step 6: Execute continuous out-of-sample forecast probability backfilling.

        Per-strategy feature set and horizons are resolved exactly the same
        way step_5 resolved them for training (same helper,
        `_resolve_meta_features`, same `meta_label_horizons` attribute) —
        a classifier queried with a different feature set than it was fit
        on raises a hard sklearn feature-name/count mismatch error, so this
        must never drift from step_5's resolution independently.

        Thin wrapper around ``_infer_one`` as of the checkpointing change:
        step 5 already calls ``_infer_one`` right after each combo trains,
        so by the time this method runs, every already-trained combo's
        Meta_Prob column is already populated — calling it again here just
        recomputes the identical values (idempotent). This method's real
        remaining job is to guarantee coverage for every active strategy's
        full horizon set regardless of what already ran (a fresh call on an
        engine that never went through step 5's loop, e.g. a model loaded
        from disk directly) and to honestly NaN-fill any horizon that never
        trained at all.
        """
        logger.info("[*] Step 6: Executing continuous backfill inference...")
        from signals.registry import global_registry

        for model_type in self.active_strategies:
            module = self._get_module(model_type)
            features_raw = getattr(module, "meta_label_features", []) if module else []
            horizons_raw = (getattr(module, "meta_label_horizons", None) or self.horizons) if module else self.horizons
            resolved_features = self._resolve_meta_features(model_type, features_raw)

            if not resolved_features:
                # Nothing to infer on for this strategy -- step_5 skipped
                # training it for the same reason, so every probability
                # column is honestly NaN (CONSTRAINT #4) rather than
                # attempting inference against an empty feature frame.
                for h in horizons_raw:
                    self.data[f"{model_type}_Meta_Prob_{h}d"] = np.nan
                continue

            for h in horizons_raw:
                model_key = f"{model_type}_{h}d"
                clf = self.models.get(model_key)
                self._infer_one(model_type, h, clf)

        logger.info("[+] Step 6 complete. Forecast backfill executed.")
        return self.data

    def step_7_register_live_meta_labelers(self) -> Dict[str, Any]:
        """Step 7: Wire trained models into the live position-sizing registry gate."""
        if not getattr(settings, "META_LABELING_BACKFILL_BRIDGE_ENABLED", False):
            return self.metrics

        from ml.forecast_backfill_registry_bridge import (
            BACKFILL_ELIGIBLE_SIGNAL_IDS,
            resolve_live_horizon,
            compute_backfill_cpcv_metrics,
            fit_selected_backfill_model,
            register_backfill_model
        )

        eligible = getattr(settings, "META_LABELING_BACKFILL_ELIGIBLE_SIGNALS", [])
        active_and_eligible = set(self.active_strategies) & set(BACKFILL_ELIGIBLE_SIGNAL_IDS) & set(eligible)

        other_windows = [f"{k}={getattr(self, k)}" for k, live in LIVE_FEATURE_WINDOWS.items()
                         if getattr(self, k) != live]

        for signal_id in active_and_eligible:
            live_horizon = resolve_live_horizon(signal_id)
            model_key = f"{signal_id}_{live_horizon}d"

            if model_key not in self.models or model_key not in self._training_sets:
                continue
            if other_windows:
                reason = f"feature_windows_differ_from_live:{','.join(other_windows)}"
                logger.warning("Backfill meta-labeler %s not registered: %s", model_key, reason)
                self.metrics.setdefault(model_key, {}).update(registered=False, skip_reason=reason)
                continue

            X, y, dates, features = self._training_sets[model_key]
            
            cpcv_result = compute_backfill_cpcv_metrics(
                X=X,
                signal_sign=self.data[f"{signal_id}_Signal"].reindex(X.index),
                target=y,
                dates=dates,
                horizon_days=live_horizon,
                theta_c=self.theta_c,
                n_estimators=self.n_estimators,
                max_depth=self.max_depth,
                random_state=self.random_state,
                trading_index=self.prices.index,
            )

            # The registered model must be the configuration the DSR/PBO
            # measured (audit w295, 2026-11-30): CPCV evaluates RandomForests
            # with min_samples_leaf 5/10/20 and picks one; step 5's clf_final
            # (min_samples_leaf=1, never evaluated) used to be registered
            # against those metrics. Refit the DSR-selected candidate on all
            # data and record its real constructor arguments.
            selected = cpcv_result.get("selected_params")
            registry_cpcv = cpcv_result
            if selected is not None:
                model, hyperparams = fit_selected_backfill_model(
                    X, y, selected,
                    n_estimators=self.n_estimators,
                    max_depth=self.max_depth,
                    random_state=self.random_state,
                )
            else:
                # No selected candidate (CPCV could not run): the diagnostic
                # model is registered with NO metrics (non-deployable), never
                # with metrics measured on some other configuration.
                model = self.models[model_key]
                hyperparams = {
                    "n_estimators": self.n_estimators,
                    "max_depth": self.max_depth,
                    "random_state": self.random_state,
                    "min_samples_leaf": getattr(model, "min_samples_leaf", None),
                }
                registry_cpcv = {"cpcv_dsr": None, "pbo": None, "mean_oos_sharpe": None}
            hyperparams["theta_c"] = self.theta_c
            
            # ml.registry_io.update_model_metrics does `dict(train_window)`,
            # so this MUST be a dict, not a "start to end" string -- matches
            # the {start, end, n_dates} shape every other registry entry uses
            # (see ml/registry.yaml's lgbm_ranker entry).
            train_window = {
                "start": dates.min().strftime("%Y-%m-%d"),
                "end": dates.max().strftime("%Y-%m-%d"),
                "n_dates": int(pd.Series(dates).nunique()),
            }

            registered, skip_reason = register_backfill_model(
                signal_id=signal_id,
                horizon_days=live_horizon,
                model=model,
                feature_names=features,
                n_train=len(X),
                cpcv_result=registry_cpcv,
                hyperparameters=hyperparams,
                train_window=train_window
            )

            self.metrics[model_key].update({
                "cpcv_dsr": cpcv_result.get("cpcv_dsr"),
                "pbo": cpcv_result.get("pbo"),
                "mean_oos_sharpe": cpcv_result.get("mean_oos_sharpe"),
                "registry_key": f"meta_labeler_backfill_{signal_id}",
                "registered": registered,
                "skip_reason": skip_reason
            })

        return self.metrics

    def _trainable_export_columns(self) -> Tuple[List[str], List[str]]:
        """Shared column-selection logic for ``export_results()`` AND
        ``_write_partial_export()`` -- factored out so a partial (mid-run)
        export and the final completed export can never independently drift
        on which strategies/columns qualify.

        Restricts to strategies that actually produced at least one trained
        model, rather than every module that merely satisfied step 3's
        required_features check or declared meta_label_features. That
        weaker bar is not sufficient on its own: cross_sectional_momentum's
        historical inability to train (its rank lookup missed on every row,
        producing an unconditionally-NaN Signal column) was fixed by routing
        it through _run_cross_sectional_module's real pre_compute/compute
        replay -- but other registered modules can still pass step 3's check
        with an empty required_features list while actually scoring off
        SignalContext fields this backfiller's dummy context never populates
        (real dividend yield, sortino ratio, ...) -- their Signal column is
        likewise unconditionally NaN. Including any such column in the
        mandatory `dropna()` subset downstream would zero out every exported
        row the moment one such module lands in self.active_strategies,
        silently producing an empty CSV/summary regardless of how much real,
        trainable data timeseries_momentum et al. actually have.

        Returns ``(trainable_strategies, export_cols)``.
        """
        from signals.registry import global_registry

        def _has_trained_model(name: str) -> bool:
            module = self._get_module(name)
            horizons_raw = (getattr(module, "meta_label_horizons", None) or self.horizons) if module else self.horizons
            return any(f"{name}_{h}d" in self.models for h in horizons_raw)

        trainable_strategies = [name for name in self.active_strategies if _has_trained_model(name)]

        export_cols = ["Close"] + [f"{m}_Signal" for m in trainable_strategies]
        for model_type in trainable_strategies:
            module = self._get_module(model_type)
            horizons_raw = (getattr(module, "meta_label_horizons", None) or self.horizons) if module else self.horizons
            for h in horizons_raw:
                prob_col = f"{model_type}_Meta_Prob_{h}d"
                if prob_col in self.data.columns:
                    export_cols.append(prob_col)

        return trainable_strategies, export_cols

    def _write_partial_export(self) -> None:
        """Write a RUNNING partial export covering only the (model_type,
        horizon) combos trained so far in step 5, to files SEPARATE from the
        canonical output -- ``agentic_forecast_backfill.partial.csv`` /
        ``agentic_forecast_summary.partial.json`` under ``settings.OUTPUT_DIR``.

        Deliberately NEVER writes to the canonical
        ``agentic_forecast_backfill.csv``/``agentic_forecast_summary.json``
        filenames -- those stay exclusively the product of a genuinely
        COMPLETED run via ``export_results()``, since ``GET
        /pilots/forecast_backfill`` (``api/pilots_api.py``) reads
        ``agentic_forecast_summary.json`` as "the last completed run" and
        must never be confused by in-progress data.

        Mirrors ``export_results()``'s column-selection/dropna logic exactly
        (via the shared ``_trainable_export_columns()`` helper), restricted
        to whatever's trained AT THE MOMENT this is called -- called from
        step 5's loop immediately after each combo's model + inference are
        both ready, so a deadline-triggered SIGKILL landing between two
        combos still leaves the previous combo's real data on disk, and
        ``summary_payload["combos_trained"]`` tells a reader exactly which
        combos that partial file actually covers.

        Writes NOTHING (no partial files at all) when zero combos have
        trained yet -- a run killed before any combo finishes (steps 1-4)
        must stay honestly "nothing was saved," never an empty or
        placeholder file.

        Never raises: a filesystem failure mid-checkpoint must never crash
        the training loop (CONSTRAINT #6) -- logged at WARNING instead.
        """
        try:
            trainable_strategies, export_cols = self._trainable_export_columns()
            if not trainable_strategies:
                return

            output_dir = Path(settings.OUTPUT_DIR)
            output_dir.mkdir(parents=True, exist_ok=True)
            out_csv = output_dir / "agentic_forecast_backfill.partial.csv"
            out_json = output_dir / "agentic_forecast_summary.partial.json"

            output_df = self.data[export_cols].dropna()
            output_df.to_csv(out_csv)

            summary_payload = {
                "status": "partial",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "tickers": self.tickers,
                "horizons": self.horizons,
                "metrics": dict(self.metrics),
                # Separate from `metrics` -- a signal that never trained
                # never gets a fabricated metrics row (CONSTRAINT #4); its
                # real reason lives here instead. See _mark_eligibility().
                "eligibility": dict(self.eligibility),
                "total_rows": len(output_df),
                "csv_path": str(out_csv),
                # Non-empty iff step_1_fetch_data dropped tickers due to missing data.
                "dropped_tickers": list(self.dropped_tickers),
                # Which (model_type, horizon) combos this partial file's
                # columns actually reflect -- distinct from `metrics.keys()`
                # in intent (both currently hold the same keys), kept as its
                # own explicit field so a consumer never has to infer combo
                # coverage from the metrics dict's shape.
                "combos_trained": sorted(self.models.keys()),
            }
            with open(out_json, "w") as f:
                json.dump(summary_payload, f, indent=2)
        except Exception as exc:  # noqa: BLE001 - checkpointing must never crash training (CONSTRAINT #6)
            logger.warning("Failed to write partial forecast-backfill export: %s", exc)

    def export_results(self, filename: str = "agentic_forecast_backfill.csv") -> Tuple[pd.DataFrame, Dict[str, Any]]:
        """Export backfilled forecasts dataset and summary JSON metadata."""
        # settings.OUTPUT_DIR is read live here, not cached at module import
        # time, matching every other output-path reader in this codebase
        # (see pilots/dead_letter.py's docstring) -- so tests that
        # monkeypatch settings.OUTPUT_DIR to an isolated tmp_path (the
        # standard technique used throughout tests/) actually isolate this
        # write path too, instead of silently writing into the real,
        # operator-facing output/ directory that api/pilots_api.py's
        # GET /pilots/forecast_backfill serves from.
        output_dir = Path(settings.OUTPUT_DIR)
        output_dir.mkdir(parents=True, exist_ok=True)
        out_csv = output_dir / filename
        out_json = output_dir / "agentic_forecast_summary.json"

        trainable_strategies, export_cols = self._trainable_export_columns()

        output_df = self.data[export_cols].dropna()
        output_df.to_csv(out_csv)

        summary_payload = {
            "status": "completed",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tickers": self.tickers,
            "horizons": self.horizons,
            "metrics": self.metrics,
            # Separate from `metrics` -- a signal that never trained never
            # gets a fabricated metrics row (CONSTRAINT #4); its real reason
            # lives here instead. See _mark_eligibility().
            "eligibility": dict(self.eligibility),
            "total_rows": len(output_df),
            "csv_path": str(out_csv),
            # Non-empty iff step_1_fetch_data dropped tickers due to missing data.
            "dropped_tickers": list(self.dropped_tickers),
        }
        with open(out_json, "w") as f:
            json.dump(summary_payload, f, indent=2)

        logger.info("[🚀] Backfill results exported to %s and %s.", out_csv, out_json)
        return output_df, summary_payload


# Alias for InvestYo engine naming conventions
ForecastBackfillEngine = AgenticForecastBackfiller
