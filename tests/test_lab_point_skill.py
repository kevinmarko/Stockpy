"""The F4 point-forecast skill rules (``validation/lab_point_skill.py``): no
lookahead, parity with the live forecast code, the registered constants and
hand-checked answers. Synthetic data only."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from validation import lab_point_skill as ps


def _series(n: int = 500, seed: int = 3):
    rng = np.random.default_rng(seed)
    closes = 50.0 * np.exp(np.cumsum(rng.standard_t(5, n) * 0.01 + 0.0015))
    return closes, pd.bdate_range("2014-01-01", periods=n)


@pytest.fixture(scope="module")
def real_engine():
    from forecasting_engine import PROPHET_AVAILABLE, ForecastingEngine

    if not PROPHET_AVAILABLE:
        pytest.skip("Prophet is not installed")
    return ForecastingEngine()


class Stub:
    """An engine whose model outputs are multiples of the last price (None = failed)."""

    def __init__(self, arima=1.02, hw=1.04, prophet=1.06, mu=0.001):
        self.arima, self.hw, self.prophet, self.mu = arima, hw, prophet, mu

    def shrink_drift(self, mu, sigma, n):
        return self.mu

    def run_arima_fit(self, c):
        return c

    def forecast_from_arima_fit(self, fit, h):
        return float("nan") if self.arima is None else float(fit[-1]) * self.arima

    def run_holt_winters_fit(self, c):
        return c

    def forecast_from_hw_fit(self, fit, h, c):
        return float("nan") if self.hw is None else float(c[-1]) * self.hw

    def run_prophet_forecast(self, series, days_forward, ticker=None, persist=True):
        v = float("nan") if self.prophet is None else float(series.iloc[-1]) * self.prophet
        return v, v, v


# ---------------------------------------------------------------------------
# Lookahead and live parity (real engine)
# ---------------------------------------------------------------------------

def test_changing_every_later_bar_leaves_the_origin_bit_identical(real_engine):
    closes, dates = _series()
    pos = 420
    before = ps.forecast_origin(closes, dates, pos, real_engine, last_price=33.0)
    later = closes.copy()
    later[pos + 1:] = later[pos + 1:][::-1] * 7.0 + 5.0
    after = ps.forecast_origin(later, dates, pos, real_engine, last_price=33.0)
    assert before.keys() == after.keys()
    for key, value in before.items():
        if isinstance(value, str):
            assert after[key] == value, key
        else:
            assert np.float64(after[key]).tobytes() == np.float64(value).tobytes(), key
    assert all(math.isfinite(before[f"{m}_30"]) for m in ps.BASE_MODELS)


def test_point_forecasts_equal_the_live_engine_on_the_same_window(real_engine):
    closes, dates = _series()
    pos = 450
    last_price = float(closes[pos]) * 1.7  # the as-traded close differs from the adjusted one
    row = ps.forecast_origin(closes, dates, pos, real_engine, last_price=last_price)
    window = ps.window_slice(dates, pos)
    # The replay rounds to 8 decimals (see the repeatability test); on the same
    # rounded prices the live engine gives the same forecasts.
    history = pd.Series(np.round(closes[window] * (last_price / closes[pos]), 8), index=dates[window])
    price = float(history.iloc[-1])
    live = real_engine.generate_forecast({"Symbol": "UNKNOWN", "sector": "Energy"}, price, history, persist=False)
    assert live["Target_Days"] == 30

    def mine(model):
        return price * math.exp(row[f"{model}_30"])

    assert live["ARIMA"] == pytest.approx(mine(ps.ARIMA), rel=1e-9)
    assert live["MC_Target"] == pytest.approx(mine(ps.MONTE_CARLO), rel=1e-9)
    assert live["Forecast_30_Prophet"] == pytest.approx(mine(ps.PROPHET), rel=1e-9)
    c = history.to_numpy()
    hw = real_engine.forecast_from_hw_fit(real_engine.run_holt_winters_fit(c), 30, c)
    assert mine(ps.HOLT_WINTERS) == pytest.approx(hw, rel=1e-9)


def test_a_later_dividend_does_not_change_an_old_forecast(real_engine):
    """A dividend paid later multiplies the whole adjusted history. Without the
    rounding, that alone moves Prophet's forecast."""
    closes, dates = _series()
    a = ps.forecast_origin(closes, dates, 420, real_engine, last_price=33.0)
    b = ps.forecast_origin(closes * 0.97, dates, 420, real_engine, last_price=33.0)
    for m in ps.MODELS:
        assert a[f"{m}_30"] == b[f"{m}_30"], m


@pytest.mark.parametrize("last_price", [float("nan"), 0.0, -1.0])
def test_no_as_traded_close_means_no_forecast(last_price):
    closes, dates = _series()
    assert ps.forecast_origin(closes, dates, 420, Stub(), last_price=last_price) is None
    assert ps.forecast_origin(closes, dates, 420, Stub(), last_price=None) is not None


# ---------------------------------------------------------------------------
# Registered constants
# ---------------------------------------------------------------------------

def test_registered_constants():
    assert (ps.HORIZON, ps.STEP, ps.WINDOW_CALENDAR_DAYS, ps.CLAMP_K, ps.INPUT_TOLERANCE) == (30, 10, 504, 4.0, 0.05)
    assert (ps.ALPHA, ps.MIN_GAIN, ps.SIZE_DRAWS, ps.SIZE_SEED) == (0.05, 0.005, 2000, 20270104)
    assert (ps.SIZE_BAR_05, ps.SIZE_BAR_01) == (0.075, 0.02)
    assert (ps.MIN_NAMES_PER_DATE, ps.MIN_WINDOW_BARS, ps.SPLIT_YEAR, ps.POWER_TARGET) == (20, 252, 2021, 0.80)
    assert ps.MODELS == ("arima", "holt_winters", "monte_carlo_median", "prophet", "equal_blend")


def test_constants_equal_the_live_settings_defaults():
    from settings import Settings

    default = {k: Settings.model_fields[k].default for k in (
        "FORECAST_CLAMP_SIGMA_K", "FORECAST_INPUT_PRICE_TOLERANCE",
        "FORECAST_NAIVE_GATE_MIN_IMPROVEMENT", "BARS_BACKFILL_DAYS")}
    assert ps.CLAMP_K == default["FORECAST_CLAMP_SIGMA_K"]
    assert ps.INPUT_TOLERANCE == default["FORECAST_INPUT_PRICE_TOLERANCE"]
    assert ps.MIN_GAIN == default["FORECAST_NAIVE_GATE_MIN_IMPROVEMENT"]
    assert ps.WINDOW_CALENDAR_DAYS == default["BARS_BACKFILL_DAYS"]


def test_window_is_the_last_504_calendar_days_including_the_origin():
    _, dates = _series(800)
    w = ps.window_slice(dates, 700)
    assert w.stop == 701
    assert dates[w.start] >= dates[700] - pd.Timedelta(days=504) > dates[w.start - 1]


# ---------------------------------------------------------------------------
# Guards, the blend and scoring
# ---------------------------------------------------------------------------

def test_a_clamped_or_failed_model_is_nan_with_its_reason_and_the_blend_uses_survivors():
    closes, dates = _series()
    row = ps.forecast_origin(closes, dates, 450, Stub(arima=10.0, hw=None, prophet=1.06, mu=0.001))
    assert math.isnan(row["arima_30"]) and row["arima_30_reason"] == "clamp"
    assert math.isnan(row["holt_winters_30"]) and row["holt_winters_30_reason"] == ps.REASON_NO_OUTPUT
    assert row["prophet_30"] == pytest.approx(math.log(1.06))
    assert row["monte_carlo_median_30"] == pytest.approx(0.03)
    # The blend averages PRICES of the two survivors only.
    assert row["equal_blend_30"] == pytest.approx(math.log((math.exp(0.03) + 1.06) / 2.0))
    assert row["equal_blend_30_reason"] == ps.REASON_OK
    assert "prophet_10" not in row and "prophet" not in ps.models_at(10)


def test_when_nothing_survives_the_blend_is_missing_with_a_reason():
    closes, dates = _series()
    clamped = ps.forecast_origin(closes, dates, 450, Stub(10.0, 10.0, 10.0, mu=1.0))
    assert math.isnan(clamped["equal_blend_30"]) and clamped["equal_blend_30_reason"] == "clamp"
    silent = ps.forecast_origin(closes, dates, 450, Stub(None, None, None, mu=float("nan")))
    assert math.isnan(silent["equal_blend_30"]) and silent["equal_blend_30_reason"] == ps.REASON_NO_OUTPUT


def test_a_short_or_broken_window_gives_nothing():
    closes, dates = _series()
    assert ps.forecast_origin(closes, dates, ps.MIN_WINDOW_BARS - 2, Stub()) is None
    bad = closes.copy()
    bad[400] = np.nan
    assert ps.forecast_origin(bad, dates, 450, Stub()) is None
    assert ps.forecast_origin(np.full(500, 10.0), dates, 450, Stub()) is None  # unmeasurable volatility


def _rows(n_dates=4, n_names=25, start="2015-01-05", **columns):
    """A rows table; every column is a scalar or a (dates, names) array."""
    dates = pd.bdate_range(start, periods=n_dates * 10)[::10]
    frame = {"date": np.repeat(dates, n_names),
             "symbol": np.tile([f"S{i:02d}" for i in range(n_names)], n_dates)}
    defaults = {"sigma": 0.02, "drift": 0.0, "price_30": 0.05, "total_30": 0.05, "group": "payer"}
    defaults.update({f"{m}_30": 0.0 for m in ps.MODELS})
    defaults.update({f"{m}_30_reason": ps.REASON_OK for m in ps.MODELS})
    defaults.update(columns)
    for key, value in defaults.items():
        a = np.asarray(value)
        frame[key] = np.broadcast_to(a, (n_dates, n_names)).ravel() if a.ndim else value
    return pd.DataFrame(frame)


def test_dropped_forecasts_score_as_naive_and_an_exact_price_forecast_has_no_difference():
    rows = _rows(arima_30=np.nan, holt_winters_30=0.0, prophet_30=0.05)
    losses = ps.loss_table(rows)
    scale = 0.02 * math.sqrt(30)
    assert losses["naive"].to_numpy() == pytest.approx(0.05 / scale)
    assert (losses["arima"] - losses["naive"]).abs().max() == 0.0
    assert (losses["holt_winters"] - losses["naive"]).abs().max() == 0.0
    assert losses["prophet"].abs().max() == pytest.approx(0.0, abs=1e-12)


def test_rows_without_an_outcome_are_not_scored_and_thin_days_are_skipped():
    real = np.full((3, 25), 0.05)
    real[0, :3] = np.nan    # 22 names left: scored
    real[1, :6] = np.nan    # 19 names left: the whole day is skipped
    rows = _rows(n_dates=3, price_30=real)
    losses = ps.loss_table(rows)
    days = sorted(rows["date"].unique())
    assert dict(losses["date"].value_counts()) == {days[0]: 22, days[2]: 25}
    # A missing outcome never turns into a zero move (which would score 0 loss).
    assert (losses["naive"] > 0).all()
    zero_sigma = _rows(sigma=0.0)
    assert ps.loss_table(zero_sigma).empty
    assert ps.horizon_result(zero_sigma)["n_rows"] == 0


def test_missing_values_stay_missing_elsewhere():
    rows = _rows(arima_30=np.nan, arima_30_reason=ps.REASON_NO_OUTPUT)
    census = ps.census(rows)["arima"]
    assert census["missing"] == census["n"] == len(rows)
    assert census["missing_by_reason"] == {ps.REASON_NO_OUTPUT: len(rows)}
    assert census["mean_move"] is None and census["share_flat"] is None
    closes, dates = _series()
    ratios = np.zeros(closes.size)
    ratios[440] = np.nan  # a dividend that could not be sized
    assert math.isnan(ps.trailing_price_drift(closes, ratios, dates, 450))
    assert math.isfinite(ps.trailing_price_drift(closes, ratios, dates, 439))


def test_trailing_price_drift_takes_the_dividend_out():
    closes, dates = _series()
    ratios = np.zeros(closes.size)
    ratios[440] = 0.02
    w = ps.window_slice(dates, 450)
    n = w.stop - w.start
    expected = (math.log(closes[450] / closes[w.start]) + math.log(0.98)) / (n - 1)
    assert ps.trailing_price_drift(closes, ratios, dates, 450) == pytest.approx(expected, abs=1e-12)


def test_the_constant_drift_control_does_not_see_later_rows():
    rng = np.random.default_rng(1)
    rows = _rows(n_dates=8, drift=rng.normal(0, 0.002, (8, 25)), price_30=rng.normal(0, 0.1, (8, 25)))
    cut = sorted(rows["date"].unique())[4]
    changed = rows.copy()
    changed.loc[changed["date"] > cut, ["drift", "price_30"]] = 9.0
    a, b = ps.market_drift(rows), ps.market_drift(changed)
    pd.testing.assert_series_equal(a.loc[:cut], b.loc[:cut], check_exact=True)
    assert not a.equals(b)
    first, second = ps.loss_table(rows), ps.loss_table(changed)
    np.testing.assert_array_equal(first.loc[first["date"] <= cut, ps.DRIFT],
                                  second.loc[second["date"] <= cut, ps.DRIFT])
    # By hand: the mean of the per-date means up to and including the date.
    assert a.iloc[2] == pytest.approx(rows.groupby("date")["drift"].mean().iloc[:3].mean(), abs=1e-15)


# ---------------------------------------------------------------------------
# The verdict
# ---------------------------------------------------------------------------

def test_holm_counts_an_untestable_model_as_one():
    assert ps.holm({"a": 0.01, "b": None, "c": 0.02}) == {"a": pytest.approx(0.03), "c": pytest.approx(0.04),
                                                          "b": pytest.approx(1.0)}
    assert ps.holm({"a": 0.04, "b": None})["a"] == pytest.approx(0.08)


N_DATES, N_NAMES = 290, 30
SCALE = 0.02 * math.sqrt(30)


def _panel_rows(real, dev, drift=0.0):
    """``real`` and ``dev`` in units of sigma*sqrt(30); every model says ``dev``."""
    return _rows(N_DATES, N_NAMES, price_30=real * SCALE, total_30=real * SCALE, drift=drift,
                 **{f"{m}_30": dev * SCALE for m in ps.MODELS})


def _shocks(seed):
    rng = np.random.default_rng(seed)
    return rng.standard_normal((N_DATES, N_NAMES)), rng.standard_normal((N_DATES, N_NAMES))


def _years():
    return pd.DatetimeIndex(sorted(_rows(N_DATES, 1)["date"])).year


def test_a_planted_skilled_model_passes():
    signal, noise = _shocks(1)
    out = ps.verdict(ps.horizon_result(_panel_rows(noise + 0.3 * signal, 0.3 * signal)))
    assert out["verdict"] == "pass" and out["passed"] == list(ps.MODELS)
    assert all(out["models"]["arima"]["checks"].values())
    assert _years()[0] < ps.SPLIT_YEAR <= _years()[-1]


def test_leaning_up_with_the_market_beats_naive_but_fails_the_controls():
    wobble, noise = _shocks(2)
    lean = 0.4
    rows = _panel_rows(noise + lean, lean + 0.05 * wobble, drift=lean * SCALE / 30)
    result = ps.horizon_result(rows)
    assert result["models"]["arima"]["gain"] > ps.MIN_GAIN and result["constant_drift_gain"] > ps.MIN_GAIN
    out = ps.verdict(result)
    checks = out["models"]["arima"]["checks"]
    assert checks["significant"] and checks["gain_large_enough"] and checks["both_halves_positive"]
    assert not checks["beats_constant_drift"] and not checks["beats_naive_without_its_lean"]
    assert out["verdict"] != "pass"


def test_skill_in_only_one_half_does_not_pass():
    signal, noise = _shocks(3)
    early = (_years() < ps.SPLIT_YEAR)[:, None]
    real = noise + np.where(early, 0.5 * signal, 0.0)
    dev = np.where(early, 0.5, 0.1) * signal  # later the forecasts are unrelated noise
    result = ps.horizon_result(_panel_rows(real, dev))
    assert result["models"]["arima"]["gain_second_half"] < 0 < result["models"]["arima"]["gain_first_half"]
    out = ps.verdict(result)
    checks = out["models"]["arima"]["checks"]
    assert checks["significant"] and checks["gain_large_enough"]
    assert not checks["both_halves_positive"] and out["verdict"] != "pass"


def test_no_skill_does_not_pass():
    signal, noise = _shocks(4)
    out = ps.verdict(ps.horizon_result(_panel_rows(noise, 0.3 * signal)))
    assert out["verdict"] != "pass" and out["passed"] == []


def test_tiny_deviations_are_a_bounded_no():
    signal, noise = _shocks(5)
    out = ps.verdict(ps.horizon_result(_panel_rows(noise, 0.002 * signal)))
    assert out["verdict"] == "bounded_no"
    assert all(v["bounded_below_min_gain"] for v in out["models"].values())


def test_a_verdict_needs_every_model():
    signal, noise = _shocks(6)
    result = ps.horizon_result(_panel_rows(noise, signal))
    del result["models"]["prophet"]
    assert ps.verdict(result)["verdict"] == "inconclusive"


def test_cannot_tell_is_only_said_of_a_model_without_an_answer():
    signal, noise = _shocks(1)
    skilled = ps.verdict(ps.horizon_result(_panel_rows(noise + 0.3 * signal, 0.3 * signal)), ["arima"])
    assert skilled["models"]["arima"]["cannot_tell"] is False
    result = ps.horizon_result(_panel_rows(noise, 0.3 * signal))
    for r in result["models"].values():
        r["gain_upper_99"] = 0.02  # neither passed nor bounded
    unskilled = ps.verdict(result, ["arima"])
    assert unskilled["verdict"] == "inconclusive"
    assert unskilled["models"]["arima"]["cannot_tell"] is True
    assert unskilled["models"]["prophet"]["cannot_tell"] is False


def test_a_bounded_model_is_an_answer_not_cannot_tell():
    """A model that hardly leaves the price can never gain 0.5%. That is a "no"."""
    signal, noise = _shocks(1)
    rows = _panel_rows(noise, 1e-4 * signal)
    out = ps.verdict(ps.horizon_result(rows), list(ps.MODELS))
    assert out["verdict"] == "bounded_no"
    assert not any(out["models"][m]["cannot_tell"] for m in ps.MODELS)


def test_a_dropped_forecast_stays_naive_when_the_lean_is_removed():
    dev = np.full((3, 25), 0.03)
    dev[:, 10:] = np.nan
    table = ps.loss_table(_rows(3, arima_30=dev))
    # Ten names all say +3%: without that lean they say nothing, like the dropped ones.
    np.testing.assert_allclose(table["arima_demeaned"], table["naive"])


def test_gain_upper_bound_exceeds_the_gain_and_tightens_with_less_noise():
    rng = np.random.default_rng(8)
    z = rng.standard_normal(300)
    naive = np.full(300, 1.0)
    bounds = {}
    for sd in (0.05, 0.005):
        diff = -0.02 + sd * (z - z.mean())
        bounds[sd] = ps.gain_upper_bound(diff, naive, 30, 0.01)
        assert bounds[sd] > 0.02
    assert bounds[0.005] < bounds[0.05]
    assert ps.gain_upper_bound(np.zeros(300), naive, 30, 0.01) == 0.0  # always naive: it gains exactly nothing


# ---------------------------------------------------------------------------
# Side results and the size check
# ---------------------------------------------------------------------------

def test_a_date_on_which_a_model_says_one_thing_has_no_ranking():
    rng = np.random.default_rng(9)
    dev = rng.standard_normal((4, 25)) * 0.01
    dev[1] = 0.02
    out = ps.rank_result(_rows(prophet_30=dev, price_30=dev + 0.001))["prophet"]
    assert (out["n_dates"], out["dates_without_a_ranking"]) == (3, 1)
    assert out["mean_ic"] == pytest.approx(1.0)


def test_group_gains_leave_out_rows_without_a_group():
    group = np.array(["payer"] * 25 + [None] * 25, dtype=object)
    rows = _rows(n_dates=2, n_names=50, group=np.tile(group, (2, 1)))
    out = ps.group_gains(rows)
    assert list(out) == ["payer"] and out["payer"]["n_rows"] == 50


def test_boundary_draw_at_one_half_is_exactly_no_skill():
    rng = np.random.default_rng(10)
    noise, dev = rng.standard_normal((2000, 40)), 0.8 * rng.standard_normal((2000, 40)) + 0.3
    diff, naive = ps.boundary_draw(noise, dev, 0.5)
    assert abs(diff.mean()) < 0.01 and naive.mean() > 0.5
    assert ps.boundary_draw(noise, dev, 1.0)[0].mean() < -0.05


def test_made_up_outcomes_have_the_panel_shape():
    rng = np.random.default_rng(11)
    assert ps.simulated_outcomes(rng, 40, 7).shape == (40, 7)
    flipped = ps.flipped_outcomes(rng, np.ones((42, 5)))
    assert flipped.shape == (40, 5)
    assert set(np.unique(np.abs(flipped))) <= {1.0, 3.0}
    assert (flipped == flipped[:, :1]).all()  # the whole market flips together


def _size_inputs():
    rng = np.random.default_rng(12)
    rows = _rows(40, 22, **{f"{m}_30": rng.normal(0, 0.03, (40, 22)) for m in ps.MODELS})
    grid = pd.DatetimeIndex(sorted(rows["date"].unique()))
    return ps.Panel(rows, grid), rng.standard_normal((40, 22)) * 0.06


def test_the_panel_keeps_missing_rows_apart_from_missing_forecasts():
    rows = _rows(2, 21, arima_30=np.nan).iloc[1:]
    panel = ps.Panel(rows, pd.DatetimeIndex(sorted(rows["date"].unique())))
    assert math.isnan(panel.dev["arima"][0, 0]) and panel.dev["arima"][0, 1] == 0.0


def test_size_check_is_deterministic_and_refuses_a_grid_mismatch(monkeypatch):
    monkeypatch.setattr(ps, "CALIBRATION_DRAWS", 3)
    panel, blocks = _size_inputs()
    first = ps.size_check(panel, blocks, draws=5, seed=7)
    assert ps.size_check(panel, blocks, draws=5, seed=7) == first
    assert set(first["models"]) == set(ps.MODELS) and first["draws"] == 5
    with pytest.raises(ValueError):
        ps.size_check(panel, blocks[:-1], draws=5)


def test_an_impossible_target_has_no_strength():
    rng = np.random.default_rng(13)
    noises = [rng.standard_normal((100, 30))]
    dev = 0.3 * rng.standard_normal((100, 30))
    out, peak = ps.strength_for_gain(noises, dev, (0.001, 2.0))
    assert 0.001 < peak < 2.0
    assert out[2.0] is None
    diff, naive = ps.boundary_draw(noises[0], dev, out[0.001])
    assert -diff.mean() / naive.mean() == pytest.approx(0.001, rel=0.25)


def test_detectable_gain_interpolates():
    assert ps.detectable_gain([(0.01, 0.5), (0.02, 0.9)]) == pytest.approx(0.0175)
    assert ps.detectable_gain([(0.01, 0.9)]) == pytest.approx(0.01 * 0.8 / 0.9)
    assert ps.detectable_gain([(0.01, 0.1), (0.02, 0.79)]) is None
    assert ps.detectable_gain([]) is None


def test_the_calibration_gives_no_skill_exactly_no_gain(monkeypatch):
    """Each made-up history is used with its mirror image: at strength 1/2 the
    average gain is 0 whatever the seed."""
    seen = []
    real = ps.strength_for_gain
    monkeypatch.setattr(ps, "strength_for_gain", lambda noises, dev, targets: seen.append((noises, dev))
                        or real(noises, dev, targets))
    monkeypatch.setattr(ps, "CALIBRATION_DRAWS", 4)
    ps.size_check(*_size_inputs(), draws=2, seed=5)
    assert len(seen) == len(ps.NOISES) * len(ps.MODELS)
    for noises, dev in seen:
        pairs = [ps.boundary_draw(noise, dev, 0.5) for noise in noises]
        assert len(pairs) == 4
        assert sum(d.sum() for d, _ in pairs) == pytest.approx(0.0, abs=1e-9)


def test_a_model_that_always_equals_naive_does_not_block_the_size_check(monkeypatch):
    monkeypatch.setattr(ps, "CALIBRATION_DRAWS", 2)
    panel, blocks = _size_inputs()
    panel.dev["arima"] = np.where(np.isfinite(panel.dev["arima"]), 0.0, np.nan)
    out = ps.size_check(panel, blocks, draws=4, seed=5)
    arima = out["models"]["arima"]
    assert out["untestable_draws"]["arima"] == 0 and arima["within_bar"]
    assert arima["no_skill"]["simulated"] == {"passes_at_5pct": 0.0, "passes_at_1pct": 0.0, "called_bounded": 1.0}
    assert arima["detectable_gain"] is None and arima["cannot_tell"]


def test_a_name_that_stops_trading_later_still_counts_in_the_days_lean():
    """What was known that day must not depend on who survived it."""
    dev = np.full((3, 30), 0.01)
    dev[:, 25:] = 0.07
    price = np.full((3, 30), 0.0)
    price[:, 25:] = np.nan  # five names have no outcome
    rows = _rows(3, 30, arima_30=dev, price_30=price)
    table = ps.loss_table(rows)
    lean = [c for c in table.columns if c.startswith("arima") and c != "arima"]
    assert len(lean) == 1
    np.testing.assert_allclose(table[lean[0]], abs(0.01 - 0.02) / (0.02 * math.sqrt(30)))


def test_the_size_check_reports_what_a_small_real_gain_looks_like(monkeypatch):
    monkeypatch.setattr(ps, "CALIBRATION_DRAWS", 10)
    panel, blocks = _size_inputs()
    panel.dev["arima"] = panel.dev["arima"] * 1e-3  # hardly ever leaves the price
    models = ps.size_check(panel, blocks, draws=6, seed=5)["models"]
    for src in ps.NOISES:
        tiny, loud = models["arima"]["at_min_gain"][src], models["prophet"]["at_min_gain"][src]
        assert tiny["peak_gain"] < ps.MIN_GAIN and tiny["strength"] is None and tiny["power"] is None
        assert loud["peak_gain"] > ps.MIN_GAIN and loud["strength"] > 0.5
        assert math.isfinite(loud["gain"]) and 0.0 <= loud["power"] <= 1.0
    assert set(models["prophet"]["long_runs_not_a_bar"]) == {"passes_at_5pct", "passes_at_1pct"}


# ---------------------------------------------------------------------------
# Each rule on its own: break one, and exactly that test fails
# ---------------------------------------------------------------------------

GOOD = {"gain": 0.02, "p": 0.001, "gain_upper_99": 0.04, "p_vs_constant_drift": 0.01, "p_demeaned": 0.01,
        "gain_first_half": 0.02, "gain_second_half": 0.02}
WEAK = {**GOOD, "gain": 0.0, "p": 0.6, "gain_upper_99": 0.002}


def _decide(**changed):
    models = {m: dict(WEAK) for m in ps.MODELS}
    models.update(changed)
    return ps.verdict({"models": models})


def test_a_model_that_meets_every_rule_passes():
    assert _decide(arima=GOOD)["passed"] == ["arima"]


@pytest.mark.parametrize("change", [
    {"gain": 0.003}, {"p_vs_constant_drift": 0.06}, {"p_demeaned": 0.06}, {"p": 0.02},
    {"gain_first_half": -0.001}, {"gain_second_half": -0.001}, {"gain_second_half": None}, {"p": None}])
def test_missing_any_one_rule_is_not_a_pass(change):
    """``p = 0.02`` would do alone; with five models tested it does not (Holm)."""
    out = _decide(arima={**GOOD, **change})
    assert out["passed"] == [] and out["verdict"] == "inconclusive"
    assert list(out["models"]["arima"]["checks"].values()).count(False) == 1


def test_a_bounded_no_needs_all_five_under_half_a_percent():
    assert _decide()["verdict"] == "bounded_no"
    assert _decide(prophet={**WEAK, "gain_upper_99": 0.006})["verdict"] == "inconclusive"
    assert _decide(prophet={**WEAK, "gain_upper_99": None})["verdict"] == "inconclusive"


def test_dependence_is_at_least_sixty_sessions():
    assert [ps.dependence_steps(h) for h in (10, 30, 60, 90)] == [6, 6, 6, 9]


def test_the_upper_bound_is_the_99_percent_one():
    signal, noise = _shocks(1)
    rows = _panel_rows(noise, 0.1 * signal)
    table = ps._by_date(ps.loss_table(rows))
    diff, naive = (table["arima"] - table["naive"]).to_numpy(), table["naive"].to_numpy()
    bound = ps.horizon_result(rows)["models"]["arima"]["gain_upper_99"]
    assert bound == ps.gain_upper_bound(diff, naive, 30, 0.01) != ps.gain_upper_bound(diff, naive, 30, 0.05)


def test_the_total_return_outcome_is_scored_on_total_return():
    rows = _rows(3, prophet_30=0.05, price_30=0.05, total_30=0.08)
    scale = 0.02 * math.sqrt(30)
    assert ps.loss_table(rows)["prophet"].to_numpy() == pytest.approx(0.0, abs=1e-12)
    assert ps.loss_table(rows, outcome="total")["prophet"].to_numpy() == pytest.approx(0.03 / scale)


def test_the_same_forecast_for_every_name_is_no_ranking_whatever_the_volatility():
    rng = np.random.default_rng(3)
    rows = _rows(2, prophet_30=0.02, sigma=rng.uniform(0.01, 0.04, (2, 25)), price_30=rng.normal(0, 0.05, (2, 25)))
    out = ps.rank_result(rows)["prophet"]
    assert (out["n_dates"], out["dates_without_a_ranking"]) == (0, 2)


@pytest.mark.parametrize("days, run", [(60, 6), (120, 12)])
def test_signs_flip_in_stretches_of_the_stated_length(days, run, monkeypatch):
    monkeypatch.setattr(ps, "_window_sums", lambda blocks: blocks)
    flips = ps.flipped_outcomes(np.random.default_rng(4), np.ones((600, 2)), days)[:, 0]
    changes = np.flatnonzero(np.diff(flips)) + 1
    assert set(np.diff(changes) % run) == {0} and np.diff(changes).min() == run


def _check(monkeypatch, tail=None, bounded=None, curve=None, blocks=None):
    """A size check with one ingredient replaced."""
    monkeypatch.setattr(ps, "CALIBRATION_DRAWS", 4)
    if tail is not None:
        monkeypatch.setattr(ps, "tail_p", lambda series, h, side: tail(side))
    if bounded is not None:
        monkeypatch.setattr(ps, "_bounded", lambda *a: bounded)
    if curve is not None:
        monkeypatch.setattr(ps, "detectable_gain", lambda points: curve)
    panel, real = _size_inputs()
    return ps.size_check(panel, real if blocks is None else blocks, draws=4, seed=5)


def test_the_size_check_passes_only_when_every_bar_holds(monkeypatch):
    fine = _check(monkeypatch, tail=lambda side: 0.9, bounded=False)
    assert fine["passed"] is True
    assert _check(monkeypatch, tail=lambda side: 0.001, bounded=False)["passed"] is False  # no skill, yet it passes
    assert _check(monkeypatch, tail=lambda side: 0.9, bounded=True)["passed"] is False     # a real gain called bounded
    broken = _check(monkeypatch, tail=lambda side: None, bounded=False)
    assert broken["passed"] is False and min(broken["untestable_draws"].values()) > 0


def test_power_is_counted_at_the_strictest_holm_step(monkeypatch):
    out = _check(monkeypatch, tail=lambda side: 0.03, bounded=False)["models"]["prophet"]
    assert out["no_skill"]["simulated"]["passes_at_5pct"] == 1.0 and out["no_skill"]["simulated"]["passes_at_1pct"] == 0.0
    assert all(point["power"] == 0.0 for point in out["power_curve"]) and out["at_min_gain"]["simulated"]["power"] == 0.0


@pytest.mark.parametrize("gain, cannot", [(0.004, False), (0.01, True)])
def test_cannot_tell_means_half_a_percent_is_not_detectable(monkeypatch, gain, cannot):
    assert _check(monkeypatch, curve=gain)["models"]["prophet"]["cannot_tell"] is cannot


def test_the_harder_noise_flips_every_120_sessions(monkeypatch):
    seen = []
    real = ps.flipped_outcomes
    monkeypatch.setattr(ps, "flipped_outcomes",
                        lambda rng, blocks, days=ps.VOL_CLUSTER_DAYS: seen.append(days) or real(rng, blocks, days))
    _check(monkeypatch)
    assert set(seen) == {60, 120}


def test_simulated_outcomes_exist_only_where_the_read_can_score(monkeypatch):
    seen = []
    real = ps.boundary_draw
    monkeypatch.setattr(ps, "boundary_draw", lambda noise, dev, k: seen.append(np.isnan(noise)) or real(noise, dev, k))
    _, blocks = _size_inputs()
    blocks[10, 1] = np.nan
    _check(monkeypatch, blocks=blocks)
    expected = np.zeros((38, 22), dtype=bool)
    expected[8:11, 1] = True  # the three windows that contain that block
    assert seen and all((mask == expected).all() for mask in seen)
