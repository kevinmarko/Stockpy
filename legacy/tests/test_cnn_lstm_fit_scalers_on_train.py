"""Archived with the CNN-LSTM forecaster (2026-12): ForecastingEngine.fit_scalers_on_train's lookahead-safe scaler behavior and its lazy sklearn import, moved out of tests/test_lazy_heavy_imports.py. The helper now lives in legacy/forecasting/cnn_lstm_forecaster.py."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------------------
# data_engine: yfinance
# --------------------------------------------------------------------------------------


# --------------------------------------------------------------------------------------
# forecasting_engine: MinMaxScaler
# --------------------------------------------------------------------------------------
class TestFitScalersOnTrainLazySklearn:
    def test_scalers_are_fit_on_the_training_span_only(self):
        from forecasting_engine import ForecastingEngine

        n, reserve = 12, 4
        frame = pd.DataFrame(
            {"Close": np.arange(1.0, n + 1.0), "feat": np.arange(10.0, 10.0 + n)}
        )
        # A huge value in the RESERVED tail: a scaler that saw it would have a huge max.
        frame.loc[frame.index[-reserve:], ["Close", "feat"]] = 1e9

        scaler_x, scaler_y, train_df = ForecastingEngine.fit_scalers_on_train(
            frame, ["feat"], reserve
        )

        assert len(train_df) == n - reserve
        assert scaler_x.data_max_[0] == pytest.approx(10.0 + (n - reserve) - 1)
        assert scaler_y.data_max_[0] == pytest.approx(float(n - reserve))
        assert scaler_x.data_min_[0] == pytest.approx(10.0)

    def test_degenerate_reserve_is_rejected_before_any_import_or_fit(self):
        from forecasting_engine import ForecastingEngine

        frame = pd.DataFrame({"Close": [1.0, 2.0, 3.0], "feat": [1.0, 2.0, 3.0]})
        with pytest.raises(ValueError):
            ForecastingEngine.fit_scalers_on_train(frame, ["feat"], 0)
        with pytest.raises(ValueError):
            ForecastingEngine.fit_scalers_on_train(frame, ["feat"], 3)
