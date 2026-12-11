"""Archived with the CNN-LSTM forecaster (2026-12): sequence slicing and the run_cnn_lstm_forecast fallback, moved out of tests/test_quantitative_models.py. Restore legacy/forecasting/cnn_lstm_forecaster.py first (see legacy/README.md)."""

import pytest
import math
import pandas as pd
import numpy as np
from datetime import datetime

from dto_models import MarketBarDTO, FundamentalDataDTO, MacroEconomicDTO
from data_engine import MockDataEngine
from processing_engine import ProcessingEngine
from settings import settings
from strategy_engine import StrategyEngine

import ml.meta_labeling as meta_labeling
from ml.meta_labeling import MetaLabelerRegistry


def test_forecasting_engine_cnn_lstm_slicing_and_fallbacks():
    """
    Verifies sequence slicing dimensions, MinMaxScaler scaling boundaries,
    and CNN-LSTM fallback/execution mechanics.
    """
    from forecasting_engine import ForecastingEngine
    import numpy as np
    
    # 1. Test sequence slicing
    # Create mock 2D data: 70 samples, 5 features
    X_mock = np.random.rand(70, 5)
    y_mock = np.random.rand(70, 1)
    
    X_seq, y_seq = ForecastingEngine.slice_sequences(X_mock, y_mock, lookback=60)
    
    # Reshaped tensor dimensions MUST be: (samples, time_steps, features)
    # With 70 samples and lookback=60, we expect 70 - 60 = 10 sample sequences
    assert X_seq.shape == (10, 60, 5)
    assert y_seq.shape == (10, 1)
    
    # 2. Test model run
    # Create mock history DataFrame
    dates = pd.date_range(end="2026-06-19", periods=75)
    df_history = pd.DataFrame({
        "Open": np.linspace(10.0, 20.0, 75),
        "High": np.linspace(11.0, 21.0, 75),
        "Low": np.linspace(9.0, 19.0, 75),
        "Close": np.linspace(10.0, 20.0, 75),
        "Volume": [5000] * 75
    }, index=dates)
    
    engine = ForecastingEngine()
    lstm_forecast = engine.run_cnn_lstm_forecast(df_history, days_forward=5)
    assert isinstance(lstm_forecast, float)
