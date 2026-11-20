# ruff: noqa: F821 -- exec'd with scripts.refresh_validations' globals (see below)
# Verbatim copy (comments and docstring stripped) of
# scripts/refresh_validations.py::_build_signal_replay_adapter as it stood
# before PR C (commit e1f27ca5a), renamed _reference_build_signal_replay_adapter.
#
# NOT importable on its own: tests/test_paper_rules_replay.py execs this file
# with scripts.refresh_validations' module globals, so every helper it calls
# (and every mock.patch on them) resolves exactly as the live adapter's do.
# It pins that the PR C refactor (score panel split into
# _compute_signal_replay_panel) left signal_replay_balanced_blend's output
# byte-identical. Do not edit it to follow later changes to the live adapter;
# delete the byte-identity test instead once that refactor is no longer the
# question.
def _reference_build_signal_replay_adapter(
    closes: pd.DataFrame,
    shares: Optional[Dict[str, float]] = None,
) -> Tuple[pd.DataFrame, pd.Series, Dict[str, pd.Series]]:
    from data.historical_store import HistoricalStore
    from dto_models import MarketBarDTO
    from settings import settings
    from signals.aggregator import SignalAggregator
    from signals.base import SignalContext
    from signals.registry import SignalRegistry, global_registry as _live_global_registry

    if "SPY" not in closes.columns:
        raise RuntimeError(
            "signal_replay_balanced_blend requires SPY as a benchmark for "
            "relative_strength/cross_sectional_momentum; SPY missing from download."
        )

    common_index = closes.dropna(how="all").index
    if len(common_index) < 505:
        return pd.DataFrame(), pd.Series(dtype=float), {}

    tickers = [c for c in closes.columns if c != "SPY"]
    spy_close = closes["SPY"].reindex(common_index)
    spy_ret = spy_close.pct_change()
    spy_ret_63 = spy_close / spy_close.shift(63) - 1.0

    store = HistoricalStore()
    vix = store.get_macro("VIXCLS")
    t10y2y = store.get_macro("T10Y2Y")
    credit_spread = store.get_macro("BAMLH0A0HYM2")
    baa_spread = store.get_macro("BAA10Y")
    unrate = store.get_macro("UNRATE")
    macro_dtos = _build_replay_macro_dtos(
        common_index, vix, t10y2y, credit_spread, unrate, baa_spread=baa_spread
    )

    sectors = _load_ticker_sectors()
    ohlcv = _download_ohlcv(
        tickers, common_index[0].strftime("%Y-%m-%d"),
        (common_index[-1] + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
    )
    pit = _pit_asof_frame(store, tickers, common_index)

    features: Dict[str, pd.DataFrame] = {}
    ret_cols: Dict[str, pd.Series] = {}
    for ticker in tickers:
        close = closes[ticker].reindex(common_index)
        ret = close.pct_change()
        ret_cols[ticker] = ret

        ohlcv_t = ohlcv.get(ticker)
        if ohlcv_t is not None:
            high = ohlcv_t["High"].reindex(common_index).ffill()
            low = ohlcv_t["Low"].reindex(common_index).ffill()
            aroon_up, aroon_down = _aroon_up_down(high, low)
        else:
            aroon_up = pd.Series(np.nan, index=common_index)
            aroon_down = pd.Series(np.nan, index=common_index)
        aroon_osc = aroon_up - aroon_down

        ema_12 = close.ewm(span=12, adjust=False).mean()
        ema_26 = close.ewm(span=26, adjust=False).mean()
        macd_line = ema_12 - ema_26
        macd_signal = macd_line.ewm(span=9, adjust=False).mean()

        window = 504
        avg_return = ret.rolling(window).mean()
        downside_std = rolling_downside_deviation(ret, window, min_periods=60)
        sortino = ((avg_return * 252.0) / (downside_std * np.sqrt(252.0))).where(downside_std >= 1e-12)
        rolling_peak = close.rolling(window, min_periods=1).max()
        drawdown = (close - rolling_peak) / rolling_peak

        vol_60d = ret.shift(1).rolling(60).std() * np.sqrt(252)
        garch_vol = _ewma_vol_annualized(ret)

        daily_fund = pit.get(ticker)
        if daily_fund is not None and not daily_fund.empty:
            pb_ratio = pd.to_numeric(daily_fund.get("pb_ratio"), errors="coerce")
            pe_ratio = pd.to_numeric(daily_fund.get("pe_ratio"), errors="coerce")
            roe = pd.to_numeric(daily_fund.get("roe"), errors="coerce")
            op_margin = pd.to_numeric(daily_fund.get("operating_margin"), errors="coerce")
            market_cap = pd.to_numeric(daily_fund.get("market_cap"), errors="coerce")
            dividend_yield = pd.to_numeric(daily_fund.get("dividend_yield"), errors="coerce")
            eps = pd.to_numeric(daily_fund.get("eps"), errors="coerce")
            raw_json_col = daily_fund.get("raw_json")
        else:
            _nan_series = pd.Series(np.nan, index=common_index)
            pb_ratio = pe_ratio = roe = op_margin = market_cap = dividend_yield = eps = _nan_series
            raw_json_col = pd.Series([None] * len(common_index), index=common_index)

        book_to_market = 1.0 / pb_ratio.replace(0.0, np.nan)
        earnings_yield = 1.0 / pe_ratio.replace(0.0, np.nan)
        quality_factor_score = pd.concat([roe, op_margin], axis=1).mean(axis=1, skipna=True)
        log_market_cap = np.log(market_cap.where(market_cap > 0))

        features[ticker] = pd.DataFrame({
            "Close": close,
            "RSI_2": _wilder_rsi(close, length=2, fill=100.0),
            "SMA_5": close.rolling(5).mean(),
            "SMA_200": close.rolling(200).mean(),
            "rsi": _wilder_rsi(close, length=14, fill=50.0),
            "macd_line": macd_line,
            "macd_signal": macd_signal,
            "aroon_osc": aroon_osc,
            "trend_strength": aroon_up,
            "sortino_ratio": sortino,
            "max_drawdown": drawdown,
            "relative_strength": (close / close.shift(63) - 1.0) - spy_ret_63,
            "ROC_12M": close.shift(1) / close.shift(253) - 1.0,
            "GARCH_Vol": garch_vol,
            "garch_vol": garch_vol,
            "edge_ratio": np.nan,
            "current_price": close,
            "sector": sectors.get(ticker),
            "XSec_12_1M": close.shift(22) / close.shift(252) - 1.0,
            "book_to_market": book_to_market,
            "earnings_yield": earnings_yield,
            "quality_factor_score": quality_factor_score,
            "low_vol_score": -vol_60d,
            "log_market_cap": log_market_cap,
            "Market Cap": market_cap,
            "raw_json": raw_json_col,
        }, index=common_index)

    surviving_names = [
        name for name in _live_global_registry.get_all()
        if name not in _REPLAY_EXCLUDED_MODULES
    ]
    replay_registry = SignalRegistry()
    for name, module in _live_global_registry.get_all().items():
        if name in surviving_names:
            replay_registry.register(module)

    base_weights = dict(settings.SIGNAL_WEIGHTS)
    survivor_weight_sum = sum(base_weights.get(n, 0.0) for n in surviving_names)
    original_total = sum(base_weights.values()) or 1.0
    renorm_factor = (original_total / survivor_weight_sum) if survivor_weight_sum > 0 else 1.0
    replay_weights = {
        n: base_weights.get(n, 0.0) * renorm_factor for n in surviving_names
    }
    aggregator = SignalAggregator(replay_registry, weights=replay_weights)

    from signals.cross_sectional_momentum import CrossSectionalMomentumSignal
    from signals.multifactor import MultifactorSignal

    xsec_module = CrossSectionalMomentumSignal() if "cross_sectional_momentum" in surviving_names else None
    multifactor_module = MultifactorSignal() if "multifactor" in surviving_names else None

    score_series: Dict[str, list] = {t: [] for t in tickers}
    valid_dates: list = []

    warm_index = common_index[504:]

    for dt in warm_index:
        universe_rows = []
        for ticker in tickers:
            f = features[ticker]
            universe_rows.append({
                "Symbol": ticker,
                "Market Cap": f.at[dt, "Market Cap"],
                "book_to_market": f.at[dt, "book_to_market"],
                "earnings_yield": f.at[dt, "earnings_yield"],
                "quality_factor_score": f.at[dt, "quality_factor_score"],
                "low_vol_score": f.at[dt, "low_vol_score"],
                "log_market_cap": f.at[dt, "log_market_cap"],
                "XSec_12_1M": f.at[dt, "XSec_12_1M"],
            })
        universe_df = pd.DataFrame(universe_rows)
        macro_dto = macro_dtos[dt]

        precompute_ctx = SignalContext(
            bar=MarketBarDTO(date=dt, ticker="_UNIVERSE_", open_price=0.0, high_price=0.0,
                              low_price=0.0, close_price=0.0, volume=0),
            fundamentals=_pit_row_to_fundamentals_dto("_UNIVERSE_", "N/A", {}),
            macro=macro_dto,
        )
        if multifactor_module is not None:
            multifactor_module.pre_compute(universe_df, precompute_ctx)
        if xsec_module is not None:
            xsec_module.pre_compute(universe_df, precompute_ctx)

        for ticker in tickers:
            f = features[ticker]
            close_val = f.at[dt, "Close"]
            if pd.isna(close_val):
                score_series[ticker].append(np.nan)
                continue

            row = pd.Series({
                "Symbol": ticker,
                "current_price": close_val,
                "Close": close_val,
                "RSI_2": f.at[dt, "RSI_2"],
                "SMA_5": f.at[dt, "SMA_5"],
                "SMA_200": f.at[dt, "SMA_200"],
                "rsi": f.at[dt, "rsi"],
                "macd_line": f.at[dt, "macd_line"],
                "macd_signal": f.at[dt, "macd_signal"],
                "aroon_osc": f.at[dt, "aroon_osc"],
                "trend_strength": f.at[dt, "trend_strength"],
                "sortino_ratio": f.at[dt, "sortino_ratio"],
                "max_drawdown": f.at[dt, "max_drawdown"],
                "relative_strength": f.at[dt, "relative_strength"],
                "ROC_12M": f.at[dt, "ROC_12M"],
                "GARCH_Vol": f.at[dt, "GARCH_Vol"],
                "garch_vol": f.at[dt, "garch_vol"],
                "edge_ratio": f.at[dt, "edge_ratio"],
                "sector": f.at[dt, "sector"],
            })

            raw_json = f.at[dt, "raw_json"]
            raw_dict = {}
            if isinstance(raw_json, dict):
                raw_dict = raw_json
            elif isinstance(raw_json, str):
                try:
                    parsed = json.loads(raw_json)
                    if isinstance(parsed, dict):
                        raw_dict = parsed
                except (ValueError, TypeError):
                    raw_dict = {}
            fundamentals = _pit_row_to_fundamentals_dto(ticker, f.at[dt, "sector"], raw_dict)

            bar = MarketBarDTO(
                date=dt, ticker=ticker,
                open_price=close_val, high_price=close_val,
                low_price=close_val, close_price=close_val, volume=0,
            )
            ctx = SignalContext(
                bar=bar, fundamentals=fundamentals, macro=macro_dto,
                xsec_percentile_ranks=precompute_ctx.xsec_percentile_ranks,
                multifactor_scores=precompute_ctx.multifactor_scores,
            )
            try:
                final_score, *_rest = aggregator.aggregate(row, ctx)
            except Exception as exc:  # noqa: BLE001 -- per-(ticker,date) dead-letter
                logger.debug("signal_replay: aggregate failed for %s@%s: %s", ticker, dt, exc)
                final_score = 50.0
            score_series[ticker].append((final_score - 50.0) / 50.0)
        valid_dates.append(dt)

    score_df = pd.DataFrame(score_series, index=pd.DatetimeIndex(valid_dates))
    rets_df = pd.DataFrame({t: ret_cols[t].reindex(score_df.index) for t in tickers})

    weights = score_df.rank(axis=1, pct=True).ge(0.5).astype(float)
    weights = weights.div(weights.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0)
    portfolio_returns = (weights.shift(1) * rets_df).sum(axis=1).fillna(0.0)

    spy_sma200 = spy_close.rolling(window=200).mean()
    uptrend = (spy_close > spy_sma200).shift(1, fill_value=False)
    trend_gate = uptrend.reindex(score_df.index, fill_value=False)
    portfolio_returns = portfolio_returns.where(trend_gate, 0.0)

    X = pd.DataFrame(index=score_df.index)
    X["SignalReplay_Composite"] = score_df.mean(axis=1).fillna(0.0)
    y = rets_df.mean(axis=1).fillna(0.0)

    precomputed = {"SignalReplay_TopHalf": portfolio_returns}
    return X, y, precomputed
