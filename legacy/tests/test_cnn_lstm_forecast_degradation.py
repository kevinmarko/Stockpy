"""Archived with the CNN-LSTM forecaster (2026-12): run_cnn_lstm_forecast's graceful degradation when TensorFlow is absent. Moved out of tests/test_forecasting_engine.py. Run it only after restoring legacy/forecasting/cnn_lstm_forecaster.py (see legacy/README.md); it targets the restored ForecastingEngine.run_cnn_lstm_forecast."""

import math
from datetime import datetime, timezone
from unittest import mock

import numpy as np
import pandas as pd
import pytest
import math

import forecasting_engine
from forecasting_engine import ForecastingEngine


# ============================================================================
# Helpers
# ============================================================================


@pytest.fixture
def engine():
    return ForecastingEngine()


class TestRunCnnLstmForecastDegradation:
    def test_returns_nan_dict_when_tensorflow_unavailable(self, engine, monkeypatch):
        monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", False)
        df = pd.DataFrame(
            {"Open": [1] * 100, "High": [1] * 100, "Low": [1] * 100,
             "Close": np.linspace(100, 110, 100), "Volume": [1000] * 100},
            index=pd.date_range("2023-01-01", periods=100, freq="B"),
        )
        result = engine.run_cnn_lstm_forecast(df, horizons=(10, 30, 60, 90))
        assert all(math.isnan(v) for v in result.values())

    def test_returns_nan_float_when_days_forward_specified_and_unavailable(self, engine, monkeypatch):
        monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", False)
        df = pd.DataFrame(
            {"Open": [1] * 100, "High": [1] * 100, "Low": [1] * 100,
             "Close": np.linspace(100, 110, 100), "Volume": [1000] * 100},
            index=pd.date_range("2023-01-01", periods=100, freq="B"),
        )
        result = engine.run_cnn_lstm_forecast(df, days_forward=30)
        assert math.isnan(result)

    def test_insufficient_history_returns_nan_result(self, engine):
        df = pd.DataFrame(
            {"Open": [1] * 10, "High": [1] * 10, "Low": [1] * 10,
             "Close": [100.0] * 10, "Volume": [1000] * 10},
            index=pd.date_range("2023-01-01", periods=10, freq="B"),
        )
        result = engine.run_cnn_lstm_forecast(df, horizons=(10, 30))
        assert all(math.isnan(v) for v in result.values())
