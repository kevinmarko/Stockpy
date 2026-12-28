"""Backtests are charged the turnover of their own book, not a registered guess."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import scripts.refresh_validations as rv


@pytest.fixture(autouse=True)
def _liquid_dollar_volume(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every name trades $100M a day, so synthetic-price tests never open the bar
    store (the liquidity floor is tested in test_validation_liquidity_floor.py)."""
    if request.node.get_closest_marker("network"):
        return
    import scripts.refresh_validations as rv

    def _liquid(tickers, first_date, last_date, *, force=False):
        return pd.DataFrame(100e6, index=pd.bdate_range("1998-01-01", "2030-12-31"), columns=list(tickers))

    monkeypatch.setattr(rv, "_load_dollar_volume", _liquid)


@pytest.fixture(scope="module")
def closes():
    rng = np.random.default_rng(3)
    idx = pd.bdate_range("2012-01-02", periods=1400)
    market = rng.normal(0.0004, 0.01, len(idx))
    names = ["SPY"] + [f"T{i:02d}" for i in range(12)]
    data = {n: 100 * np.exp(np.cumsum(market + (0 if n == "SPY" else 1) * rng.normal(0, 0.012, len(idx)))) for n in names}
    return pd.DataFrame(data, index=idx)


def _tag(series):
    return series.attrs[rv._TURNOVER_ATTR]


def test_with_turnover_counts_every_buy_and_sell():
    idx = pd.bdate_range("2024-01-01", periods=5)
    held = pd.DataFrame({"A": [0.5, 0.5, 0.0, 0.0, 0.0], "B": [0.5, 0.5, 1.0, 1.0, 0.0]}, index=idx)
    returns = pd.Series(0.01, index=idx)
    # Buy 1.0, hold, swap 0.5 for 0.5, hold, sell 1.0: 3.0 over 5 days.
    out = rv._with_turnover(returns, held)
    assert _tag(out) == pytest.approx(3.0 / 5)
    pd.testing.assert_series_equal(out, returns)
    assert rv._TURNOVER_ATTR not in returns.attrs


def test_with_turnover_on_a_short_position():
    idx = pd.bdate_range("2024-01-01", periods=4)
    flip = pd.Series([1.0, 1.0, -1.0, -1.0], index=idx)
    assert _tag(rv._with_turnover(pd.Series(0.0, index=idx), flip)) == pytest.approx(3.0 / 4)


@pytest.mark.parametrize("adapter", [
    rv._build_rsi2_adapter, rv._build_tsmom_adapter, rv._build_macd_adapter, rv._build_coppock_adapter,
    rv._build_rsi14_extremes_adapter, rv._build_sortino_drawdown_adapter, rv._build_aroon_trend_adapter,
])
def test_single_name_adapters_are_charged_their_own_trades(closes, adapter):
    _, _, books = adapter(closes["SPY"])
    positions = adapter(closes["SPY"], return_positions=True)
    assert set(books) == set(positions)
    for name, returns in books.items():
        trades = positions[name].shift(1).fillna(0.0).diff().abs().iloc[1:].sum()
        # The first held day can differ: a position carried in from the warm-up.
        assert _tag(returns) == pytest.approx(trades / len(returns), abs=2.0 / len(returns)), name


@pytest.mark.parametrize("adapter", [
    rv._build_lowvol_size_adapter, rv._build_xsec_momentum_adapter, rv._build_relative_strength_adapter,
])
def test_roster_adapters_pay_for_the_trend_gate(closes, adapter):
    shares = {t: 1e9 for t in closes.columns if t != "SPY"}
    _, _, books = adapter(closes, shares)
    for name, returns in books.items():
        in_market = returns.ne(0.0)
        switches = int(in_market.astype(int).diff().abs().sum())
        assert switches > 0, "fixture must switch the gate"
        # Every switch sells or buys the whole book.
        assert _tag(returns) >= switches / len(returns) * 0.99, name


def test_strategy_fn_prefers_the_measured_number():
    idx = pd.bdate_range("2024-01-01", periods=4)
    y = pd.Series(0.0, index=idx)
    tagged = rv._with_turnover(y, pd.Series([0.0, 1.0, 1.0, 1.0], index=idx))
    fn = rv._make_strategy_fn({"tagged": tagged, "plain": y}, turnover=0.07)
    got = {t["params"]: t["turnover"] for t in fn(None, y.iloc[:2], None, y.iloc[2:])}
    assert got == {"tagged": pytest.approx(0.25), "plain": 0.07}


class _Ranker:
    def predict(self, X):
        return X["f"].to_numpy()


def _panel(rows):
    idx = pd.bdate_range("2024-01-01", periods=len(rows))
    frame = pd.DataFrame(rows, index=idx, columns=list("ABCD"))
    return frame.stack().rename("f").to_frame()


def test_ranker_books_and_cohort_turnover():
    up, down = [1.0, 2.0, 3.0, 4.0], [4.0, 3.0, 2.0, 1.0]
    weights = rv._long_short_weights(_Ranker(), _panel([up, up, down, down]), ["f"])
    assert weights.iloc[0].tolist() == [-0.5, -0.5, 0.5, 0.5]
    # Held 2 rows of 5 days, then reversed: 4.0 traded per 10 days.
    assert rv._cohort_turnover(weights, 10, 5) == pytest.approx(0.4)
    # Same picks when it expires: nothing to trade.
    same = rv._long_short_weights(_Ranker(), _panel([up] * 4), ["f"])
    assert rv._cohort_turnover(same, 10, 5) == 0.0
    # Too short to see a replacement: a full sale and rebuy.
    assert rv._cohort_turnover(same.iloc[:1], 10, 5) == pytest.approx(0.4)


def test_joined_test_blocks_are_not_a_trade():
    up, down = [1.0, 2.0, 3.0, 4.0], [4.0, 3.0, 2.0, 1.0]
    weights = rv._long_short_weights(_Ranker(), _panel([up] * 4 + [down] * 4), ["f"])
    # The second block starts a year later: the picks never flipped while held.
    weights.index = weights.index[:4].append(weights.index[4:] + pd.Timedelta(days=364))
    assert rv._cohort_turnover(weights, 10, 5) == 0.0


def test_ranker_book_matches_the_returns_it_is_charged_for():
    from scripts.train_lgbm import _long_short_returns

    rng = np.random.default_rng(0)
    panel = _panel(rng.normal(size=(6, 4)))
    forward = pd.Series(rng.normal(size=len(panel)), index=panel.index)
    flat = panel.set_axis(panel.index.get_level_values(0))
    expected = _long_short_returns(_Ranker(), flat, pd.Series(0.0, index=flat.index), ["f"], fwd_returns=forward.to_numpy())
    weights = rv._long_short_weights(_Ranker(), panel, ["f"])
    got = (weights * forward.unstack()).sum(axis=1)
    np.testing.assert_allclose(got.to_numpy(), expected.to_numpy(), atol=1e-12)
