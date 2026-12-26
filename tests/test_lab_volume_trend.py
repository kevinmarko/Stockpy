"""L19 declining trading volume: ``validation/lab_volume_trend.py``.
Synthetic frames only."""

import numpy as np
import pandas as pd
import pytest

from validation import lab_volume_trend as lv


def _frames(n_months=60, symbols=("A",), level=1000.0, start="2015-01-01"):
    first = pd.Period(start, freq="M")
    dates = pd.bdate_range(first.start_time, (first + n_months - 1).end_time.normalize())
    volume = pd.DataFrame(level, index=dates, columns=list(symbols))
    close = pd.DataFrame(100.0, index=dates, columns=list(symbols))
    return volume, close, close.copy()


def _month_number(frame):
    months = frame.index.to_period("M")
    return np.array([p.ordinal for p in months]) - months[0].ordinal


def _trend(volume, per_month, base=1000.0, symbol="A"):
    volume[symbol] = base + per_month * _month_number(volume)


def _score(frames, day=None, members=("A",), **kw):
    scorer = lv.VolumeTrendScorer(*frames, **kw)
    return scorer(list(members), frames[0].index[-1] if day is None else day, {})


def _split(frames, at, ratio):
    """A ``ratio``-for-1 split on row ``at``: price over ratio, shares times it."""
    volume, raw, adj = (f.copy() for f in frames)
    raw.iloc[at:] = raw.iloc[at:] / ratio
    volume.iloc[at:] = volume.iloc[at:] * ratio
    return volume, raw, adj


def test_defaults_and_statuses():
    p = lv.L19Params()
    assert (p.window_months, p.min_months, p.max_missing_sessions) == (60, 30, 5)
    assert p.split_threshold == pytest.approx(1.2)
    assert lv.STATUSES[-1] == "ok"


def test_hand_computed_slope_over_mean():
    frames = _frames()
    _trend(frames[0], 10.0)
    row = _score(frames).loc["A"]
    # months 0..59: slope 10, mean 1000 + 10 * 29.5
    assert row["score"] == pytest.approx(-10.0 / 1295.0, rel=1e-12)
    assert (row["status"], row["months"]) == ("ok", 60)


def test_rising_is_negative_falling_is_positive():
    frames = _frames(symbols=("UP", "DOWN"), level=1000.0)
    _trend(frames[0], 5.0, symbol="UP")
    _trend(frames[0], -5.0, symbol="DOWN")
    out = _score(frames, members=("DOWN", "UP"))
    assert list(out.index) == ["DOWN", "UP"]
    assert out.loc["DOWN", "score"] > 0 > out.loc["UP", "score"]


def test_only_the_last_window_months_are_used():
    frames = _frames(n_months=72)
    frames[0].iloc[:, 0] = np.where(_month_number(frames[0]) < 12, 9e6, 1000.0)
    row = _score(frames).loc["A"]
    assert row["score"] == 0.0 and row["months"] == 60


@pytest.mark.parametrize("ratio", [4.0, 0.1, 1.2])
def test_splits_leave_a_flat_trend(ratio):
    frames = _split(_frames(), 600, ratio)
    assert _score(frames).loc["A", "score"] == pytest.approx(0.0, abs=1e-12)
    table = lv.monthly_volume(*frames)
    assert table["A"].max() == pytest.approx(table["A"].min())
    # The other direction (volume / C) would show a trend.
    assert frames[0]["A"].iloc[-1] != pytest.approx(frames[0]["A"].iloc[0])


def test_scale_invariance():
    frames = _frames()
    _trend(frames[0], 7.0)
    scaled = (frames[0] * 123.0, frames[1], frames[2])
    assert _score(scaled).loc["A", "score"] == pytest.approx(_score(frames).loc["A", "score"])


def test_ex_dividend_days_are_not_splits():
    volume, raw, adj = _frames()
    for at in range(100, len(raw), 63):
        raw.iloc[at:] *= 0.98
    pd.testing.assert_frame_equal(
        lv.monthly_volume(volume, raw, adj), lv.monthly_volume(volume, adj, adj))


@pytest.mark.parametrize("bad", [np.nan, 0.0, -5.0, np.inf])
def test_five_missing_sessions_kept_six_dropped(bad):
    volume, raw, adj = _frames(n_months=2, symbols=("A", "B"))
    first = volume.index[volume.index.to_period("M") == volume.index[0].to_period("M")]
    volume.loc[first[:5], "A"] = bad
    volume.loc[first[:6], "B"] = bad
    table = lv.monthly_volume(volume, raw, adj)
    assert table.iloc[0]["A"] == 1000.0  # zero is missing, not averaged in
    assert np.isnan(table.iloc[0]["B"])
    assert table.iloc[1].tolist() == [1000.0, 1000.0]


def test_missing_month_keeps_its_place_in_time():
    frames = _frames()
    _trend(frames[0], 10.0)
    number = _month_number(frames[0])
    frames[0].loc[(number >= 10) & (number < 30), "A"] = np.nan
    row = _score(frames).loc["A"]
    x = np.r_[0:10, 30:60].astype(float)
    assert row["months"] == 40
    assert row["score"] == pytest.approx(-10.0 / (1000.0 + 10.0 * x.mean()), rel=1e-12)


def test_month_absent_from_the_calendar_keeps_its_place():
    volume, raw, adj = _frames()
    _trend(volume, 10.0)
    keep = ~((_month_number(volume) >= 10) & (_month_number(volume) < 30))
    row = _score((volume[keep], raw[keep], adj[keep])).loc["A"]
    x = np.r_[0:10, 30:60].astype(float)
    assert row["score"] == pytest.approx(-10.0 / (1000.0 + 10.0 * x.mean()), rel=1e-12)


@pytest.mark.parametrize("n, status", [(29, "too_few_months"), (30, "ok")])
def test_minimum_months(n, status):
    row = _score(_frames(n_months=n)).loc["A"]
    assert (row["status"], row["months"]) == (status, n)
    assert np.isnan(row["score"]) == (status != "ok")


def test_missing_signal_month_and_no_bars():
    volume, raw, adj = _frames(symbols=("A", "EMPTY", "NOCLOSE"))
    volume.loc[volume.index.to_period("M") == volume.index[-1].to_period("M"), "A"] = 0.0
    volume["EMPTY"] = 0.0
    out = _score((volume, raw, adj.drop(columns="NOCLOSE")),
                 members=("A", "EMPTY", "NOCLOSE", "UNKNOWN"))
    assert out["status"].tolist() == ["missing_signal_month", "no_bars", "no_bars", "no_bars"]
    assert out["months"].tolist() == [59, 0, 0, 0]
    assert out["score"].isna().all()


def test_day_outside_the_data():
    frames = _frames()
    assert _score(frames, day="2001-01-31").loc["A", "status"] == "no_bars"
    assert _score(frames, day="2030-01-31").loc["A", "status"] == "missing_signal_month"


def test_unsorted_index_is_refused():
    volume, raw, adj = _frames(n_months=2)
    with pytest.raises(ValueError):
        lv.VolumeTrendScorer(volume.iloc[::-1], raw, adj)


def _random_panel(seed=7, n_months=75, n=12):
    rng = np.random.default_rng(seed)
    symbols = [f"S{i:02d}" for i in range(n)]
    volume, raw, adj = _frames(n_months, symbols)
    rows = len(volume)
    volume[:] = rng.lognormal(10.0, 0.6, size=(rows, n))
    volume = volume.mask(rng.random((rows, n)) < 0.08)
    for j in range(n):
        for start in rng.integers(0, rows - 120, size=j % 4):
            volume.iloc[start:start + 90, j] = 0.0
    volume.iloc[:int(rows * 0.6), 0] = np.nan  # a late listing
    adj[:] = 50.0 * np.exp(np.cumsum(rng.normal(0, 0.01, size=(rows, n)), axis=0))
    raw = adj.copy()
    for j in range(0, n, 3):
        raw.iloc[: rows // 2, j] *= 4.0
        raw.iloc[: rows - 30, j] *= 1.25
    return volume, raw, adj, symbols


def _naive(volume, factor, symbol, day, params=lv.L19Params()):
    month = day.to_period("M")
    xs, ys = [], []
    for back in range(params.window_months - 1, -1, -1):
        dates = volume.index[(volume.index.to_period("M") == month - back)
                             & (volume.index <= day)]
        v = volume.loc[dates, symbol]
        good = v[v > 0]
        if len(good) == 0 or len(dates) - len(good) > params.max_missing_sessions:
            continue
        xs.append(-back)
        ys.append(float((good * factor.loc[good.index]).mean()))
    if 0 not in xs or len(xs) < params.min_months:
        return np.nan, len(xs)
    return -np.polyfit(xs, ys, 1)[0] / np.mean(ys), len(xs)


def test_matches_a_naive_per_name_reference():
    volume, raw, adj, symbols = _random_panel()
    factor = lv.split_index(raw, adj, lv.SPLIT_THRESHOLD)
    assert factor.iloc[-1, 0] == pytest.approx(0.2, rel=1e-6)
    scorer = lv.VolumeTrendScorer(volume, raw, adj)
    month_ends = volume.index.to_series().groupby(volume.index.to_period("M")).max()
    statuses = set()
    for day in [month_ends.iloc[35], month_ends.iloc[-1], volume.index[-40]]:
        out = scorer(symbols, day, {})
        statuses.update(out["status"])
        for symbol in symbols:
            score, months = _naive(volume, factor[symbol], symbol, day)
            assert out.loc[symbol, "months"] == months, (symbol, day)
            assert out.loc[symbol, "score"] == pytest.approx(score, rel=1e-9, nan_ok=True)
    assert "ok" in statuses and len(statuses) > 1


def _check_no_lookahead(cls):
    """Scores on ``day`` are bit-identical whatever happens after it."""
    volume, raw, adj, symbols = _random_panel()
    month_end = volume.index[volume.index.to_period("M") == volume.index[900].to_period("M")][-1]
    for day in [month_end, volume.index[900], volume.index[1200]]:
        after = volume.index > day
        v2, r2, a2 = volume.copy(), raw.copy(), adj.copy()
        v2.loc[after] = v2.loc[after].fillna(1.0) * 37.0
        r2.loc[after] = r2.loc[after] * 0.1  # a later 10-for-1 "split"
        a2.loc[after] = a2.loc[after] * 1.7
        full = cls(volume, raw, adj)(symbols, day, {})
        for other in [(v2, r2, a2), (volume[~after], raw[~after], adj[~after])]:
            pd.testing.assert_frame_equal(full, cls(*other)(symbols, day, {}),
                                          check_exact=True)


def test_no_lookahead():
    _check_no_lookahead(lv.VolumeTrendScorer)


def test_the_lookahead_check_catches_a_whole_month_average():
    class Leaky(lv.VolumeTrendScorer):
        def _signal_month(self, month, end):
            return self._monthly.loc[self._monthly.index == month]

    with pytest.raises(AssertionError):
        _check_no_lookahead(Leaky)


# --- the volume's units ------------------------------------------------------

@pytest.mark.parametrize("ratio", [4.0, 2.0, 0.1])
@pytest.mark.parametrize("as_traded", [True, False])
def test_the_unit_check_tells_as_traded_volume_from_adjusted(ratio, as_traded):
    from validation.lab_volume_trend import volume_unit_check

    idx = pd.bdate_range("2015-01-01", periods=200)
    rng = np.random.default_rng(3)
    adj = pd.DataFrame({c: 100 + rng.normal(0, 0.5, 200) for c in "ABC"}, index=idx)
    after = np.arange(200)[:, None] >= 100
    raw = adj * np.where(after, 1.0, ratio)
    shares = pd.DataFrame(1e6 * np.exp(rng.normal(0, 0.2, (200, 3))), index=idx, columns=list("ABC"))
    out = volume_unit_check(shares * np.where(after, ratio, 1.0) if as_traded else shares, raw, adj)
    assert out["splits"] == 3
    assert out["median"] == pytest.approx(1.0 if as_traded else 0.0, abs=0.2)


def test_the_unit_check_has_nothing_to_say_without_a_split_or_enough_sessions():
    from validation.lab_volume_trend import volume_unit_check

    idx = pd.bdate_range("2015-01-01", periods=60)
    flat = pd.DataFrame({"A": 100.0}, index=idx)
    vol = pd.DataFrame({"A": 1e6}, index=idx)
    assert volume_unit_check(vol, flat, flat) == {"splits": 0, "median": None}
    raw = flat.where(idx.to_numpy()[:, None] < idx[55].to_datetime64(), 50.0)
    assert volume_unit_check(vol, raw, flat)["splits"] == 0  # five sessions after it
