"""Archived with ml/models/sf_garch_lstm.py (2026-12): the SF-GARCH-LSTM smoke and save/load round-trip, moved out of tests/test_phase5_models.py."""

import pytest
import numpy as np
import pandas as pd
import tempfile
import os
from ml.models.sf_garch_lstm import SFGarchLSTMModel
from ml.models.bond_bert import BondBertModel
from ml.models.emoji_sentiment import EmojiSentimentModel
from ml.models.garch_midas import GarchMidasModel


def test_sf_garch_lstm_smoke():
    model = SFGarchLSTMModel()
    df = pd.DataFrame({'returns': np.random.randn(100)})

    model.fit(df, df['returns'])
    preds = model.predict(df)
    assert isinstance(preds, np.ndarray)
    assert len(preds) == len(df)

    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "model")
        model.save(path)
        new_model = SFGarchLSTMModel.load(path)
        assert new_model.is_fitted
        reloaded_preds = new_model.predict(df)
        np.testing.assert_array_equal(reloaded_preds, preds)
