"""The dollar-volume floor a backtest must clear before it holds a name
(validation/liquidity_floor.py, scripts/refresh_validations.py)."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import scripts.refresh_validations as rv
from validation.liquidity_floor import dollar_volume_eligibility
from validation.thresholds import MIN_MEDIAN_DOLLAR_VOLUME

IDX = pd.bdate_range("2025-01-01", periods=60)


def _dv(**columns) -> pd.DataFrame:
    return pd.DataFrame(columns, index=IDX)


def test_floor_is_the_operators_choice() -> None:
    assert MIN_MEDIAN_DOLLAR_VOLUME == 1_000_000.0


def test_liquid_name_is_eligible_once_enough_sessions_are_measured() -> None:
    mask = dollar_volume_eligibility(_dv(BIG=5e6), IDX, ["BIG"])["BIG"]
    assert not mask.iloc[:14].any()
    assert mask.iloc[14:].all()


def test_thin_name_and_missing_name_are_never_eligible() -> None:
    mask = dollar_volume_eligibility(_dv(THIN=9e5), IDX, ["THIN", "ABSENT"])
    assert not mask.to_numpy().any()


def test_one_busy_day_does_not_make_a_thin_name_eligible() -> None:
    """SEZL 2023-08-17: a single large print after days with no shares traded."""
    values = np.zeros(len(IDX))
    values[40] = 25e6
    mask = dollar_volume_eligibility(_dv(SPIKE=values), IDX, ["SPIKE"])["SPIKE"]
    assert not mask.any()


def test_unmeasured_sessions_fail_closed() -> None:
    values = np.full(len(IDX), np.nan)
    values[::2] = 5e6  # 10 measured of any 20
    mask = dollar_volume_eligibility(_dv(GAPPY=values), IDX, ["GAPPY"])["GAPPY"]
    assert not mask.any()


def test_no_lookahead_changing_the_future_leaves_the_past_identical() -> None:
    rng = np.random.RandomState(3)
    original = _dv(A=rng.uniform(0, 3e6, len(IDX)), B=rng.uniform(0, 3e6, len(IDX)))
    cut = IDX[35]
    changed = original.copy()
    changed.loc[changed.index > cut] = 1e12
    before = dollar_volume_eligibility(original, IDX, ["A", "B"]).loc[:cut]
    after = dollar_volume_eligibility(changed, IDX, ["A", "B"]).loc[:cut]
    pd.testing.assert_frame_equal(before, after)


class _UpEngine:
    """Always forecasts +3%, so every name with enough history gets a score."""

    def run_arima_fit(self, history, *a, **k):
        return float(history[-1])

    def forecast_from_arima_fit(self, fitted, days_forward):
        return float(fitted) * 1.03

    def run_holt_winters_fit(self, history, *a, **k):
        return float(history[-1])

    def forecast_from_hw_fit(self, fitted, days_forward, history):
        return float(history[-1]) * 1.03


@pytest.fixture
def up_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    import forecasting_engine

    monkeypatch.setattr(forecasting_engine, "ForecastingEngine", _UpEngine)


def _closes(names, periods: int = 130) -> pd.DataFrame:
    idx = pd.bdate_range("2025-01-01", periods=periods)
    steps = np.linspace(100.0, 130.0, periods)
    return pd.DataFrame({n: steps for n in names}, index=idx)


def _returns(closes: pd.DataFrame, dollar_volume: pd.DataFrame) -> pd.Series:
    _, _, pre = rv._build_forecast_direction_adapter(closes, dollar_volume=dollar_volume)
    return pre["ForecastDirection_ScoreWeighted"]


def test_adapter_earns_nothing_from_a_thin_names_jump(up_engine) -> None:
    liquid = [f"L{i}" for i in range(10)]
    closes = _closes(liquid + ["THIN"])
    volume = pd.DataFrame(5e6, index=closes.index, columns=closes.columns)
    volume["THIN"] = 1_000.0
    jumped = closes.copy()
    jumped.loc[jumped.index[90]:, "THIN"] *= 7.0

    pd.testing.assert_series_equal(_returns(closes, volume), _returns(jumped, volume))
    # Control: with real volume behind it, the same jump is earned.
    volume["THIN"] = 5e6
    assert _returns(jumped, volume).max() > _returns(closes, volume).max() + 0.1


def test_adapter_returns_are_unchanged_when_every_name_is_liquid(up_engine) -> None:
    closes = _closes(["AAA", "BBB"])
    early = pd.bdate_range(end=closes.index[0] - pd.Timedelta(days=1), periods=30)
    volume = pd.DataFrame(5e6, index=early.append(closes.index), columns=closes.columns)
    with_floor = _returns(closes, volume)
    assert with_floor.abs().sum() > 0.0
    assert with_floor.equals(_returns(closes, volume * 1000.0))


def test_adapter_fails_closed_when_volume_is_missing_for_most_names(up_engine) -> None:
    closes = _closes(["AAA", "BBB", "CCC"])
    volume = pd.DataFrame(5e6, index=closes.index, columns=["AAA"])
    with pytest.raises(RuntimeError, match="liquidity floor cannot be applied"):
        rv._build_forecast_direction_adapter(closes, dollar_volume=volume)


_ROSTER_BOOKS = {
    "_build_xsec_momentum_adapter": "XSecMom_TopHalf",
    "_build_relative_strength_adapter": "RS_BeatSPY_Absolute",
    "_build_lowvol_size_adapter": "Multifactor_LowVol_Size",
    "_build_macro_regime_adapter": "MacroRegime_TrendGated",
}


def _roster_closes(periods: int = 420) -> pd.DataFrame:
    idx = pd.bdate_range("2023-01-02", periods=periods)
    rng = np.random.RandomState(11)
    cols = {"SPY": np.linspace(100.0, 180.0, periods)}
    for i in range(12):
        cols[f"N{i}"] = 100.0 * np.cumprod(1.0 + 0.001 * (i % 4) + rng.normal(0.0, 0.01, periods))
    return pd.DataFrame(cols, index=idx)


@pytest.fixture
def risk_on_macro(monkeypatch: pytest.MonkeyPatch) -> None:
    """The macro book needs a known regime on every date to hold anything."""
    monkeypatch.setattr(
        rv, "_reconstruct_macro_regime_series",
        lambda index, *a, **k: pd.DataFrame(
            {"market_regime": "RISK ON", "kill_switch": False}, index=index
        ),
    )


@pytest.mark.parametrize("builder,book", sorted(_ROSTER_BOOKS.items()))
def test_roster_books_ignore_a_thin_names_prices(risk_on_macro, builder, book) -> None:
    """Whatever a thin name's closes do, a book that may not hold it (and may
    not rank against it) earns the same."""
    closes = _roster_closes()
    volume = pd.DataFrame(5e6, index=closes.index, columns=closes.columns.drop("SPY"))
    volume["N0"] = 1_000.0
    shares = {t: 1e9 for t in volume.columns}
    jumped = closes.copy()
    jumped.loc[jumped.index[300]:, "N0"] *= 7.0

    adapter = getattr(rv, builder)
    before = adapter(closes, shares, dollar_volume=volume)[2][book]
    after = adapter(jumped, shares, dollar_volume=volume)[2][book]

    assert before.abs().sum() > 0.0
    pd.testing.assert_series_equal(before, after)
    # Control: once it trades enough to be held, the same jump changes the book.
    volume["N0"] = 5e6
    liquid = adapter(jumped, shares, dollar_volume=volume)[2][book]
    assert not np.allclose(liquid.to_numpy(), before.to_numpy())


def test_loader_reads_as_traded_bars(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = {}

    def _fake(tickers, start, end, variant, *, need_ohlc, spy_rides_along, force=False):
        asked.update(tickers=tickers, start=start, end=end, force=force, variant=variant)
        return {"AAA": pd.DataFrame({"Close": [2.0, 3.0], "Volume": [10.0, np.nan]}, index=IDX[:2])}

    monkeypatch.setattr(rv, "_read_store_bars", _fake)
    # A stand-in for the returns series (as offline re-run packages install) must
    # not be able to answer for the as-traded one.
    monkeypatch.setattr(rv, "_fetch_fmp_ohlcv_batch", lambda *a, **k: pytest.fail("adjusted prices used"))
    index = pd.bdate_range("2005-01-03", "2026-12-18")
    out = rv._load_dollar_volume(
        ["AAA"], *rv._dollar_volume_window("forecast_direction_arima_hw", index), force=True
    )

    assert asked["variant"] == "non-split-adjusted"
    assert asked["force"] is True
    assert "2021-01-01" < asked["start"] < "2021-12-18" and asked["end"] == "2026-12-18"
    assert out["AAA"].iloc[0] == 20.0 and np.isnan(out["AAA"].iloc[1])
