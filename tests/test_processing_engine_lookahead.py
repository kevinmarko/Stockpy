"""
tests/test_processing_engine_lookahead.py
===========================================
Lookahead perturbation coverage for ``processing_engine.ProcessingEngine
.calculate_technical_metrics`` — the actual production function, not a
reimplementation of its underlying ``pandas_ta`` calls.

``tests/test_indicators_lookahead.py`` already proves RSI/MACD/ATR/Aroon/
Chandelier/RS-momentum-slope are individually causal by calling ``pandas_ta``
directly — it never calls ``ProcessingEngine.calculate_technical_metrics()``
itself. That leaves a real gap: the *production* function additionally
computes VaR 95 (``Pct_Change.quantile(0.05)``), Max Drawdown
(``Close.cummax()``-based), a Sortino ratio, and a Coppock Curve, and wires
all of the above together — none of which had a single perturbation test
proving the assembled function, as actually called by the orchestrators,
never lets a later row influence an earlier row's output.

``ProcessingEngine.calculate_momentum_metrics`` (ROC_12M / ROC_6M /
Realized_Vol_60D) already has dedicated perturbation tests in
``tests/test_processing_engine.py`` (added in an earlier item of this same
coverage pass) — not duplicated here.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from processing_engine import ProcessingEngine
from tests.lookahead_check import engine_indicator_frame, make_synthetic_ohlcv, verify_no_lookahead


@pytest.fixture
def synthetic_ohlcv_data() -> pd.DataFrame:
    """300 days -- long enough for SMA_200/Aroon(25)/Coppock warm-up to be
    fully past by the mid-series cutoff used in these tests."""
    return make_synthetic_ohlcv(periods=300, seed=7)


class TestCalculateTechnicalMetricsLookahead:
    """The engine returns one row, "as of the last bar", which cannot show a lookahead by itself.

    Two kinds of value, two checks. An indicator that exists for every day is read at day t from
    the engine's full table with ALL the data passed in, and the value the engine reports when it
    is given data only up to t must match it. A statistic of the whole window has no per-day value:
    there the check is that SPY's bars after the stock's last one change nothing."""

    @pytest.mark.parametrize(
        "key, column",
        [
            pytest.param("RSI", "RSI", id="rsi_key"),
            pytest.param("Aroon Oscillator", "Aroon_Oscillator", id="aroon_oscillator_key"),
            pytest.param("Coppock Curve", "Coppock_Curve", id="coppock_curve_key"),
            pytest.param("Chandelier Exit", "Chandelier_Exit", id="chandelier_exit_key"),
            # SMA_200 has the longest rolling window in the function.
            pytest.param("SMA_200", "SMA_200", id="sma_200_key"),
            pytest.param("Vol_20", "Vol_20", id="vol_20_key"),
            pytest.param("Vol_50", "Vol_50", id="vol_50_key"),
            pytest.param("Vol_Ratio", "Vol_Ratio", id="vol_ratio_key"),
            pytest.param("ROC_5", "ROC_5", id="roc_5_key"),
            pytest.param("ROC_20", "ROC_20", id="roc_20_key"),
        ],
    )
    def test_metric_key_has_no_lookahead(self, synthetic_ohlcv_data, key, column):
        engine = ProcessingEngine()
        t = 250

        def value_at(bars, day):
            return engine_indicator_frame(engine, bars)[column].iloc[day]

        assert verify_no_lookahead(value_at, synthetic_ohlcv_data, t=t)
        known_then = engine.calculate_technical_metrics(
            {"AAPL": synthetic_ohlcv_data.iloc[: t + 1]}
        )["AAPL"][key]
        assert np.isclose(known_then, value_at(synthetic_ohlcv_data, t))

    @pytest.mark.parametrize(
        "key",
        [
            pytest.param("VaR 95", id="var_95_key"),
            pytest.param("Max Drawdown", id="max_drawdown_key"),
            pytest.param("Sortino Ratio", id="sortino_ratio_key"),
            pytest.param("RS vs SPY", id="rs_vs_spy_key"),
            pytest.param("RS-MACD", id="rs_macd_key"),
        ],
    )
    def test_latest_value_ignores_the_benchmarks_later_bars(self, synthetic_ohlcv_data, key):
        engine = ProcessingEngine()
        t = 250
        stock = synthetic_ohlcv_data.iloc[: t + 1]
        spy = make_synthetic_ohlcv(periods=300, seed=8)

        def value_as_of(spy_bars, _day):
            return engine.calculate_technical_metrics({"AAPL": stock, "SPY": spy_bars})["AAPL"][key]

        assert verify_no_lookahead(value_as_of, spy, t=t)
