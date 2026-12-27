"""The F1/F2 replay rules (``validation/lab_forecast.py``): parity with the live
forecast code, no lookahead, and hand-checked answers. Synthetic data only."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from validation import lab_forecast as lf


def _series(n: int = 1100, seed: int = 7):
    rng = np.random.default_rng(seed)
    closes = 100.0 * np.exp(np.cumsum(rng.standard_t(6, size=n) * 0.012))
    return closes, pd.bdate_range("2012-01-02", periods=n)


def _live_window(closes, dates, t: int) -> pd.Series:
    """The bars a cycle on ``dates[t]`` reads: 504 CALENDAR days, spelled out here
    rather than taken from the module under test."""
    s = pd.Series(closes[:t + 1], index=dates[:t + 1])
    return s[s.index >= dates[t] - pd.Timedelta(days=504)]


# ---------------------------------------------------------------------------
# Parity with the live code
# ---------------------------------------------------------------------------

def test_the_window_is_the_one_the_bar_store_serves(monkeypatch):
    """Amendment of 2026-12-27: 504 calendar days, not 504 sessions. Compared with
    the store's own trim on days either side of weekends."""
    from data import historical_store as hs
    from data.bars_window import serving_lookback_days

    assert lf.GARCH_WINDOW_DAYS == serving_lookback_days(504) == 504
    closes, dates = _series(700)
    for t in range(600, 607):
        now = (dates[t] + pd.Timedelta(hours=17)).tz_localize("America/New_York")
        monkeypatch.setattr(hs, "_now_et", lambda now=now: now)
        served = hs._trim_to_lookback(pd.DataFrame({"Close": closes[:t + 1]}, index=dates[:t + 1]), 504)
        assert dates[lf.window_start(dates, t)] == served.index[0]
        assert 355 <= len(served) == t + 1 - lf.window_start(dates, t) <= 362  # weekdays, no holidays
    assert lf.window_start(dates, 100) == 0  # a short history is used whole


def test_a_name_back_from_a_long_halt_is_not_fitted_until_live_would_fit_it():
    closes, _ = _series(330)
    before = pd.bdate_range("2012-01-02", periods=300)
    dates = before.append(pd.bdate_range(before[-1] + pd.Timedelta(days=600), periods=30))
    stats: dict = {}
    path = lf.gjr_origin_path(closes, dates, [320, 321], stats)  # the 21st and the 22nd close back
    assert math.isnan(path.next_var[320]) and np.isfinite(path.next_var[321])
    assert stats["fits"] == 1


def test_a_close_older_than_the_window_changes_neither_the_fit_nor_the_drift():
    closes, dates = _series(700)
    t = 650
    start = lf.window_start(dates, t)
    yields = np.zeros(closes.size)
    older, first = closes.copy(), closes.copy()
    older[start - 1] *= 1.3
    first[start] *= 1.3  # the window's oldest close is read
    for fn in (lambda c: lf.gjr_origin_path(c, dates, [t]).next_var[t],
               lambda c: lf.monte_carlo_drift(c * np.exp(0.003 * np.arange(c.size)), dates, yields, t)[t]):
        assert fn(older) == fn(closes)
        assert fn(first) != fn(closes)

def test_gjr_matches_the_live_estimator_on_a_refit_day():
    from volatility.garch import GarchVolatilityEstimator

    closes, dates = _series()
    path = lf.gjr_path(closes, dates)
    t = lf.month_start_positions(dates)[30]
    window = _live_window(closes, dates, t)
    frame = pd.DataFrame({"Open": window, "High": window, "Low": window, "Close": window, "Volume": 1.0})
    live = GarchVolatilityEstimator().estimate_gjr_garch_fit(frame, horizons=[1, 5, 10, 30])
    assert live["fitted"] is True and bool(path.fitted[t])
    for h, annual in live["term_structure"].items():
        assert path.horizon_variance(h)[t] == pytest.approx(h * annual ** 2 / 252.0, rel=1e-8)


def test_a_failed_fit_uses_the_live_20_day_fallback(monkeypatch):
    closes, dates = _series(400)
    monkeypatch.setattr(lf, "fit_gjr", lambda x: None)
    path = lf.gjr_path(closes, dates)
    t = 300
    simple = closes[1:] / closes[:-1] - 1.0
    daily = np.std(simple[t - 20:t], ddof=1)
    annual = min(3.0, max(0.02, daily * math.sqrt(252)))
    assert not path.fitted[t]
    assert path.horizon_variance(10)[t] == pytest.approx(10 * annual ** 2 / 252.0)


def test_the_replayed_band_is_the_live_monte_carlo_band():
    from forecasting_engine import ForecastingEngine, clean_log_returns

    closes, dates = _series(700)
    yields = np.full(closes.size, 0.07)
    t, h = 650, 10
    drift = lf.monte_carlo_drift(closes, dates, yields, t)
    r = clean_log_returns(_live_window(closes, dates, t))
    mu = ForecastingEngine.shrink_drift(float(r.mean()), float(r.std()), len(r))
    sigma, scale = 0.013, 1.4
    _, lo, hi = ForecastingEngine.run_monte_carlo(
        ForecastingEngine.__new__(ForecastingEngine), closes[t], mu, sigma, days_forward=h,
        band_scale=scale, band_log_shift=-ForecastingEngine.dividend_daily_log_drift(0.07) * h)
    half = lf.Z90 * scale * sigma * math.sqrt(h)
    assert math.log(lo / closes[t]) == pytest.approx(drift[t] * h - half, abs=1e-12)
    assert math.log(hi / closes[t]) == pytest.approx(drift[t] * h + half, abs=1e-12)


def test_the_replayed_widening_factor_is_the_live_one():
    from forecasting import forecast_tracker as ft

    rng = np.random.default_rng(3)
    dates = pd.bdate_range("2015-01-01", periods=400)
    h, t = 10, 390
    err = np.abs(rng.standard_normal(400)) * 2.0
    days = dates.normalize()
    lookback = ft.band_calibration_lookback_days(180, h, 40, 3)
    rows = [(math.exp(err[i]), math.exp(-lf.Z90), math.exp(lf.Z90), 1.0) for i in range(t)
            if days[i] >= days[t] - pd.Timedelta(days=lookback) and i + h < t
            and days[i] + pd.offsets.BDay(h) < days[t]]
    expected, _ = ft.compute_band_scale(rows)
    assert expected > 1.0
    assert lf.published_scales(err, dates, h)[t] == pytest.approx(expected)


# ---------------------------------------------------------------------------
# No lookahead
# ---------------------------------------------------------------------------

def _perturbed(closes: np.ndarray, after: int) -> np.ndarray:
    out = closes.copy()
    rng = np.random.default_rng(99)
    # A strong trend as well as noise: the Monte Carlo drift shrinks to zero
    # unless the trailing mean is clearly non-zero.
    out[after + 1:] = out[after + 1:] * np.exp(np.cumsum(rng.normal(0.05, 0.2, size=out.size - after - 1)))
    return out


def test_perturbing_the_future_leaves_every_earlier_forecast_bit_identical():
    closes, dates = _series()
    cut = 800
    other = _perturbed(closes, cut)
    ratios = np.zeros(closes.size)
    ratios[::63] = 0.008

    def everything(c):
        path = lf.gjr_path(c, dates, 500)
        r = lf.log_returns(c)
        yields = lf.trailing_yield(ratios, dates)
        drift = lf.monte_carlo_drift(c, dates, yields, 500)
        h = 10
        sd = np.sqrt(path.horizon_variance(h))
        err = np.abs(lf.price_log_return(c, ratios, h) - drift * h) / sd
        return {"gjr": path.horizon_variance(5), "har": lf.har_forecast(r, dates, 5, 500),
                "ewma": lf.ewma_next_var(r), "drift": drift, "yield": yields,
                "scale": lf.published_scales(err, dates, h, 500),
                "aci": lf.aci_half_widths(err, h, 500)[1]}

    a, b = everything(closes), everything(other)
    for name in a:
        np.testing.assert_array_equal(a[name][:cut + 1], b[name][:cut + 1], err_msg=name)
    # The perturbation is big enough to be seen afterwards, so the test can fail.
    for name in ("gjr", "har", "ewma", "drift", "scale", "aci"):
        assert not np.array_equal(a[name][cut + 1:], b[name][cut + 1:]), name
    # Mutation check: a forecaster that reads one day ahead is caught.
    leaky = [lf.ewma_next_var(np.roll(lf.log_returns(c), -1))[:cut + 1] for c in (closes, other)]
    assert not np.array_equal(*leaky)


def test_perturbing_the_future_leaves_earlier_origin_rows_identical():
    closes, dates = _series()
    cut = 800
    origins = list(range(300, 1000, 5))
    a = lf.f1_symbol(closes, dates, origins, 5, lf.gjr_path(closes, dates, 300))
    other = _perturbed(closes, cut)
    b = lf.f1_symbol(other, dates, origins, 5, lf.gjr_path(other, dates, 300))
    done = a["date"] <= dates[cut - 5]  # windows that ended before the cut
    pd.testing.assert_frame_equal(a[done].reset_index(drop=True), b[done].reset_index(drop=True))
    known = a["date"] <= dates[cut]
    columns = ["date", "rv22", *lf.F1_MODELS]
    pd.testing.assert_frame_equal(a.loc[known, columns].reset_index(drop=True),
                                  b.loc[known, columns].reset_index(drop=True))


def test_an_outcome_is_used_only_after_it_has_fallen_due():
    dates = pd.bdate_range("2015-01-01", periods=300)
    h, t = 10, 250
    base = np.full(300, 0.5)
    changed = base.copy()
    changed[t - h] = 50.0  # this outcome is only known at the close of day t
    a, b = lf.aci_half_widths(base, h)[0], lf.aci_half_widths(changed, h)[0]
    assert a[t] == b[t] and a[t + 1] != b[t + 1]
    many = base.copy()
    many[t - h - 59:t - h + 1] = 5.0
    fewer = many.copy()
    fewer[t - h] = 0.5
    assert lf.published_scales(many, dates, h)[t] == lf.published_scales(fewer, dates, h)[t]


# ---------------------------------------------------------------------------
# Hand-checked answers
# ---------------------------------------------------------------------------

def test_qlike_is_zero_for_a_perfect_forecast_and_nan_for_no_variance():
    out = lf.qlike(np.array([0.01, 0.02, 0.0]), np.array([0.01, 0.01, 0.01]))
    assert out[0] == 0.0
    assert out[1] == pytest.approx(2.0 - math.log(2.0) - 1.0)
    assert math.isnan(out[2])


def test_forward_rv_and_ewma_by_hand():
    r = np.array([np.nan] + [0.01] * 20 + [0.03, 0.02])
    assert lf.forward_rv(r, 2)[20] == pytest.approx(0.03 ** 2 + 0.02 ** 2)
    assert math.isnan(lf.forward_rv(r, 2)[21])
    e = lf.ewma_next_var(r)
    assert e[20] == pytest.approx(0.0001)
    assert e[21] == pytest.approx(0.94 * 0.0001 + 0.06 * 0.0009)


def test_blend_weights_the_better_forecaster_more_and_starts_equal():
    positions = np.arange(0, 100, 5)
    rv = np.full(positions.size, 0.001)
    har = np.full(positions.size, 0.001)  # perfect
    gjr = np.full(positions.size, 0.004)
    out = lf.blend_forecast(positions, har, gjr, rv, 5)
    assert out[0] == pytest.approx(0.0025)  # nothing matured yet
    assert out[-1] == pytest.approx(0.001)


def test_dm_test_uses_the_newey_west_lag_and_is_one_sided():
    rng = np.random.default_rng(1)
    d = rng.normal(0.2, 1.0, size=575)
    out = lf.dm_test(d)
    assert out["lag"] == 5 and out["p"] < 0.001
    assert lf.dm_test(-d)["p"] > 0.999
    assert lf.dm_test([1.0] * 50)["p"] is None  # no variance: no test
    assert lf.dm_test(d[:10])["p"] is None


def test_f1_recommends_only_a_significant_winner():
    dates = pd.bdate_range("2015-03-02", periods=120, freq="5B")
    rng = np.random.default_rng(5)
    rows = []
    for d in dates:
        for _ in range(12):
            rv = float(rng.gamma(2.0, 0.0005))
            rows.append({"date": d, "rv": rv, "rv22": rv, "gjr": 0.003, "har": rv * 1.05,
                         "ewma": 0.003, "blend": 0.0032})
    out = lf.f1_result(pd.DataFrame(rows))
    assert out["recommend"] == "har"
    assert out["candidates"]["har"]["passes"] is True
    assert out["candidates"]["ewma"]["passes"] is False  # identical to the baseline
    assert set(out["candidates"]["har"]["mean_delta_by_vol_tercile"]) == {"low", "middle", "high"}


def test_dividend_drop_is_taken_out_of_the_price_move():
    dates = pd.bdate_range("2015-01-01", periods=400)
    raw = np.full(400, 100.0)
    total = np.full(400, 50.0)  # total return flat
    ratios, skipped = lf.dividend_ratios(
        [{"date": str(dates[100].date()), "dividend": 2.0}, {"date": "bad"}], dates, raw)
    assert skipped == 1 and ratios[100] == pytest.approx(0.02)
    move = lf.price_log_return(total, ratios, 10)
    assert move[95] == pytest.approx(math.log(0.98))
    assert move[100] == pytest.approx(0.0)  # ex that day: already in the start price
    y = lf.trailing_yield(ratios, dates)
    assert y[99] == 0.0 and y[100] == pytest.approx(0.02)
    assert y[-1] == 0.0  # more than 365 days later


def test_a_dividend_that_cannot_be_sized_is_unknown_not_zero():
    dates = pd.bdate_range("2015-01-01", periods=60)
    raw = np.full(60, 10.0)
    ratios, _ = lf.dividend_ratios([{"date": str(dates[30].date()), "dividend": 12.0}], dates, raw)
    assert math.isnan(ratios[30])
    assert math.isnan(lf.price_log_return(raw, ratios, 5)[27])
    assert math.isnan(lf.trailing_yield(ratios, dates)[40])


def test_yield_groups():
    assert [lf.yield_group(y) for y in (0.0, 0.01, 0.06, 0.2)] == ["non_payer", "payer", "high_yield", "high_yield"]


def _bands(n_dates: int, cover_mc: float, cover_aci: float, width_aci: float = 1.1) -> pd.DataFrame:
    rng = np.random.default_rng(11)
    dates = pd.bdate_range("2015-01-01", periods=n_dates, freq="10B")
    rows = []
    for d in dates:
        for group in ("payer", "non_payer"):
            for _ in range(20):
                u = rng.random()
                rows.append({"date": d, "group": group, "cover_raw": int(u < cover_mc),
                             "cover_mc": int(u < cover_mc), "cover_aci": int(u < cover_aci),
                             "width_raw": 1.0, "width_mc": 1.0, "width_aci": width_aci,
                             "winkler_mc": 1.0, "winkler_aci": 1.0})
    return pd.DataFrame(rows)


def test_f2_recommends_aci_only_with_closer_coverage_and_a_passing_width_guard():
    good = lf.f2_result(_bands(120, 0.80, 0.90), n_draws=500)
    assert good["recommend"] is True
    assert good["D"] == pytest.approx(0.10, abs=0.02)
    assert good["groups"]["high_yield"] == {"n": 0, "underpowered": True}
    wide = lf.f2_result(_bands(120, 0.80, 0.90, width_aci=1.3), n_draws=500)
    assert wide["width_guard"] is False and wide["recommend"] is False
    worse = lf.f2_result(_bands(120, 0.90, 0.80), n_draws=500)
    assert worse["recommend"] is False and worse["D"] < 0


def test_f2_with_no_powered_group_gives_no_verdict():
    out = lf.f2_result(_bands(3, 0.8, 0.9), n_draws=100)
    assert out["D"] is None and out["recommend"] is False and out["reason"]


def test_the_f1_baseline_is_a_fresh_live_fit_at_every_origin_and_sees_no_future():
    from volatility.garch import GarchVolatilityEstimator

    closes, dates = _series()
    at = [700, 707, 800]
    path = lf.gjr_origin_path(closes, dates, at)
    for t in at:  # the live estimator on the bars the store would serve that day
        window = _live_window(closes, dates, t)
        frame = pd.DataFrame({"Open": window, "High": window, "Low": window, "Close": window, "Volume": 1.0})
        live = GarchVolatilityEstimator().estimate_gjr_garch_fit(frame, horizons=[5])["term_structure"][5]
        assert path.horizon_variance(5)[t] == pytest.approx(5 * live ** 2 / 252.0, rel=1e-8)
    assert np.isfinite(path.next_var).sum() == len(at)
    moved = closes.copy()
    moved[801:] *= 1.5
    np.testing.assert_array_equal(path.next_var, lf.gjr_origin_path(moved, dates, at).next_var)


def test_f2_does_not_reject_when_both_bands_are_equally_far_from_90_percent():
    """Regression: with both coverages just above 90% the old centred p-value
    always sat at its minimum, so an ACI band no closer to 90% was recommended."""
    rng = np.random.default_rng(0)
    rejected = 0
    n = np.full((303, 1), 150.0)
    for _ in range(200):
        mc = np.round(np.where(rng.random(303) < 0.1, 80, 141.55) + rng.random(303) - 0.5)
        rejected += lf._block_bootstrap_d(n, mc[:, None], mc[:, None] - 1.0, [0], 300, 1)["p"] < lf.F2_ALPHA
    assert rejected / 200 <= 0.05
