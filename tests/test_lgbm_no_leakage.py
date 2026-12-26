"""
InvestYo Quant Platform - LightGBM No-Lookahead Tests
======================================================
The ranker scores one day's cross-section from features it is handed, and
train() only sees the rows it is handed. What can carry the future into it from
here is the training label, the forward return over the next h trading days:

1. A label whose window has closed by date D does not move when prices after D
   change, and there is no label for a window that has not finished.

Purging of overlapping labels inside train() is covered in
tests/test_train_lgbm.py. The other two tests here check scoring behaviour, not
lookahead.
"""

import numpy as np
import pandas as pd
import pytest

from ml.lgbm_ranker import LGBMCrossSectionalRanker
from ml.feature_engineering import FEATURE_COLUMNS, build_forward_return_ranks, build_forward_returns


def _make_panel(n_dates: int = 40, n_tickers: int = 10, seed: int = 0) -> tuple[pd.DataFrame, pd.Series]:
    """Synthetic (date × ticker) panel of features and forward-return ranks."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2020-01-01", periods=n_dates, freq="B")
    tickers = [f"T{i}" for i in range(n_tickers)]

    rows, y_rows = [], []
    for dt in dates:
        feat = pd.DataFrame(
            rng.normal(0, 1, size=(n_tickers, len(FEATURE_COLUMNS))),
            index=tickers,
            columns=FEATURE_COLUMNS,
        )
        feat.index = pd.MultiIndex.from_tuples([(dt, t) for t in tickers], names=["date", "ticker"])
        rows.append(feat)
        # forward rank: synthetic random ranks ∈ [0, 1]
        ranks = pd.Series(rng.uniform(0, 1, n_tickers), index=feat.index)
        y_rows.append(ranks)

    X = pd.concat(rows)
    y = pd.concat(y_rows)
    return X, y


def test_scores_are_ranks_for_the_same_names_whatever_the_training_window():
    """Models trained on short and long windows both return [0, 1] ranks for the same names.

    Their scores are expected to differ: they learned from different rows."""
    X, y = _make_panel(n_dates=40, n_tickers=10, seed=42)
    dates = X.index.get_level_values("date").unique().sort_values()

    cutoff_idx = 20          # "D-30"  (well within history)
    full_end_idx = len(dates) - 1

    cutoff_date = dates[cutoff_idx]
    full_end_date = dates[full_end_idx]

    # Slice a today's cross-section at cutoff_date.
    # X.loc[date] on a (date, ticker) MultiIndex returns a ticker-indexed DataFrame.
    X_today = X.loc[cutoff_date] if isinstance(X.index, pd.MultiIndex) else X

    # Model A: trained only through cutoff_date
    X_a = X.loc[dates[:cutoff_idx + 1]]
    y_a = y.loc[dates[:cutoff_idx + 1]]
    model_a = LGBMCrossSectionalRanker(purged_kfold_splits=3)
    model_a.train(X_a, y_a)
    scores_a = model_a.predict_score(X_today)

    # Model B: trained through full_end_date (expanding window)
    X_b = X  # full panel
    y_b = y
    model_b = LGBMCrossSectionalRanker(purged_kfold_splits=3)
    model_b.train(X_b, y_b)

    # To test no-leakage: re-score AT THE SAME cutoff cross-section
    scores_b = model_b.predict_score(X_today)

    assert set(scores_a.index) == set(scores_b.index), "Index mismatch"
    assert scores_a.between(0, 1).all(), "model_a scores out of [0,1]"
    assert scores_b.between(0, 1).all(), "model_b scores out of [0,1]"

    # Correlation can be low for small synthetic data, but must be defined (not NaN)
    assert not np.isnan(scores_a.corr(scores_b)), "Correlation between model A and model B scores is NaN"


def test_training_twice_on_the_same_rows_gives_the_same_scores():
    X, y = _make_panel(n_dates=30, n_tickers=8, seed=7)
    dates = X.index.get_level_values("date").unique().sort_values()
    X_train, y_train = X.loc[dates[:16]], y.loc[dates[:16]]
    X_today = X.loc[dates[15]]

    scores = []
    for _ in range(2):
        model = LGBMCrossSectionalRanker(purged_kfold_splits=3)
        model.train(X_train.copy(), y_train.copy())
        scores.append(model.predict_score(X_today).sort_index())

    pd.testing.assert_series_equal(scores[0], scores[1], check_names=False, atol=1e-9)


@pytest.mark.parametrize("build", [build_forward_returns, build_forward_return_ranks])
def test_labels_closed_by_a_date_ignore_later_prices(build):
    n, horizon, cut = 120, 21, 80
    rng = np.random.default_rng(3)
    prices = pd.DataFrame(
        100.0 * np.exp(np.cumsum(rng.normal(0, 0.02, (n, 6)), axis=0)),
        index=pd.date_range("2020-01-01", periods=n, freq="B"),
        columns=[f"T{i}" for i in range(6)],
    )
    later = prices.copy()
    later.iloc[cut + 1:] *= rng.uniform(0.5, 1.5, (n - cut - 1, 6))

    before = build(prices, prices.index, horizon_days=horizon)
    after = build(later, prices.index, horizon_days=horizon)

    closed = prices.index[: cut - horizon + 1]  # window ends on or before the cut
    pd.testing.assert_frame_equal(before.loc[closed], after.loc[closed], check_exact=True)
    assert not before.loc[prices.index[cut - horizon + 1]:].equals(after.loc[prices.index[cut - horizon + 1]:])
    assert before.index.max() == prices.index[n - horizon - 1]  # no label for an unfinished window
