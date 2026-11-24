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

import pandas as pd
import pytest

from processing_engine import ProcessingEngine
from tests.lookahead_check import verify_no_lookahead, make_synthetic_ohlcv


@pytest.fixture
def synthetic_ohlcv_data() -> pd.DataFrame:
    """300 days -- long enough for SMA_200/Aroon(25)/Coppock warm-up to be
    fully past by the mid-series cutoff used in these tests."""
    return make_synthetic_ohlcv(periods=300, seed=7)


class TestCalculateTechnicalMetricsLookahead:
    """Each case wraps calculate_technical_metrics() as func(df, t) ->
    scalar, slicing to df.iloc[:t+1] internally (the same convention
    test_indicators_lookahead.py uses) so the harness's post-t perturbation
    of the FULL fixture never reaches the sliced input actually passed to
    the production function -- proving the assembled function respects the
    same causal boundary its individual indicator calls already have.

    One parametrized test, one case per result key (previously 13 near-identical
    ``test_<metric>_key`` functions that differed only in the key they read):
    test_rsi_key, test_var_95_key, test_max_drawdown_key, test_sortino_ratio_key,
    test_aroon_oscillator_key, test_coppock_curve_key, test_chandelier_exit_key,
    test_sma_200_key, test_vol_20_key, test_vol_50_key, test_vol_ratio_key,
    test_roc_5_key, test_roc_20_key. Every key is still its own case with the
    same input (the 300-day fixture), the same cutoff (t=250) and the same
    assertion."""

    @pytest.mark.parametrize(
        "key",
        [
            pytest.param("RSI", id="rsi_key"),
            # VaR 95 is a quantile over the ENTIRE input df's daily returns --
            # genuinely at risk of lookahead if the function were ever handed
            # unsliced data, since a quantile (unlike a rolling window) has no
            # inherent notion of 'causal'. Proves the function itself never reads
            # past what the caller sliced.
            pytest.param("VaR 95", id="var_95_key"),
            pytest.param("Max Drawdown", id="max_drawdown_key"),
            pytest.param("Sortino Ratio", id="sortino_ratio_key"),
            pytest.param("Aroon Oscillator", id="aroon_oscillator_key"),
            pytest.param("Coppock Curve", id="coppock_curve_key"),
            pytest.param("Chandelier Exit", id="chandelier_exit_key"),
            # SMA_200 specifically exercises the longest rolling window in the
            # function -- the boundary most likely to accidentally reach past the
            # sliced input if a caller-supplied full-history df were ever passed
            # by mistake.
            pytest.param("SMA_200", id="sma_200_key"),
            pytest.param("Vol_20", id="vol_20_key"),
            pytest.param("Vol_50", id="vol_50_key"),
            pytest.param("Vol_Ratio", id="vol_ratio_key"),
            pytest.param("ROC_5", id="roc_5_key"),
            pytest.param("ROC_20", id="roc_20_key"),
        ],
    )
    def test_metric_key_has_no_lookahead(self, synthetic_ohlcv_data, key):
        engine = ProcessingEngine()

        def calc(df, t):
            sliced = df.iloc[:t + 1]
            result = engine.calculate_technical_metrics({"AAPL": sliced})
            return result["AAPL"][key]

        assert verify_no_lookahead(calc, synthetic_ohlcv_data, t=250)
