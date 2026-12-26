"""data/eod_jump_check.py: the pure rule for days where a symbol's adjusted and
as-traded closes disagree (docs/FMP_INTEGRATION.md section 33). Synthetic prices only."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from data import eod_jump_check as jc

N = 120
DAY = 100


def _series(adj_ret=None, raw_ret=None, *, n=N, price=100.0, shares=1_000_000.0, day=DAY, adj_price=None):
    """Flat closes, with one return on bar ``day`` in each series."""
    idx = pd.bdate_range("2024-01-02", periods=n)
    a, w = np.full(n, float(adj_price or price)), np.full(n, float(price))
    a[day:] *= 1 + (adj_ret or 0.0)
    w[day:] *= 1 + (raw_ret or 0.0)
    return pd.Series(a, idx), pd.Series(w, idx), pd.Series(float(shares), idx)


def _flagged(*args, **kw):
    out = jc.find_mismatches(*_series(*args, **kw))
    return list(np.flatnonzero(out["flagged"])), out


def test_a_false_spinoff_jump_is_flagged_on_its_day_only():
    days, out = _flagged(4.21, -0.011)
    assert days == [DAY]
    row = out.iloc[DAY]
    assert row["adj_return"] == pytest.approx(4.21) and row["raw_return"] == pytest.approx(-0.011)
    assert row["liquid"] == 1.0


@pytest.mark.parametrize("adj_ret, raw_ret", [
    (0.12, 1.12 / 2 - 1),       # 2:1 split on a +12% day
    (0.12, 1.12 / 1.5 - 1),     # 3:2 split
    (-0.15, 0.85 * 10 - 1),     # 1:10 reverse split on a -15% day
    (0.002, -0.03),             # an ordinary dividend
    (-0.45, -0.45),             # a real crash: both series agree
    (0.30, 0.27),               # a real jump that differs by a dividend
    (0.09, -0.02),              # the adjusted move is under 10%
])
def test_splits_dividends_and_real_moves_are_not_flagged(adj_ret, raw_ret):
    days, out = _flagged(adj_ret, raw_ret)
    assert days == [] and out["measured"].iloc[1:].all()


def test_a_near_split_beyond_two_percent_is_flagged():
    assert _flagged(1.10 * 1.0, 0.0)[0] == [DAY]       # 2.10 : 1 is not 2:1
    assert _flagged(1.02, 0.0)[0] == []                 # 2.02 : 1 reads as the split (a known miss)


def test_cent_rounding_of_a_penny_adjusted_price_is_not_flagged():
    """$0.05 -> $0.06 adjusted is +20% on paper; rounding alone can make it."""
    idx = pd.bdate_range("2024-01-02", periods=3)
    a = pd.Series([0.05, 0.06, 0.06], idx)
    w = pd.Series([10.0, 10.6, 10.6], idx)
    out = jc.find_mismatches(a, w, pd.Series(1e6, idx))
    assert out["measured"].iloc[1] and not out["flagged"].any()
    # A price that rounding could have taken from zero has no usable return at all.
    assert not jc.find_mismatches(a / 12.5, w, pd.Series(1e6, idx))["measured"].iloc[1]
    # The same moves at normal prices are flagged, so the rounding term is what cleared it.
    assert jc.find_mismatches(a * 1000, w, pd.Series(1e6, idx))["flagged"].iloc[1]


@pytest.mark.parametrize("bad", [np.nan, 0.0, -1.0, np.inf])
@pytest.mark.parametrize("which", ["adj", "raw"])
def test_a_missing_zero_or_non_finite_price_is_not_measured(bad, which):
    adj, raw, vol = _series(4.21, 0.0)
    (adj if which == "adj" else raw).iloc[DAY] = bad
    out = jc.find_mismatches(adj, raw, vol)
    assert not out["measured"].iloc[DAY] and not out["measured"].iloc[DAY + 1]
    assert not out["flagged"].any()


def test_a_bar_in_only_one_series_is_a_gap_never_a_jump():
    adj, raw, vol = _series(4.21, 0.0)
    out = jc.find_mismatches(adj, raw.drop(raw.index[DAY]), vol)
    assert not out["flagged"].any() and not out["measured"].iloc[DAY]


def test_liquidity_edges():
    def liquid(day=DAY, **kw):
        return jc.find_mismatches(*_series(4.21, 0.0, day=day, **kw))["liquid"].iloc[day]

    assert liquid(price=5.0, shares=4_000_000) == 1.0
    assert liquid(price=5.0, shares=3_999_999) == 0.0
    assert liquid(price=4.99, shares=1e9) == 0.0
    assert np.isnan(liquid(n=80, day=49))                # 49 measured sessions before the day
    assert liquid(n=80, day=50) == 1.0


def test_a_missing_volume_and_a_missing_bar_do_not_hide_a_liquid_case():
    adj, raw, vol = _series(4.21, 0.0)
    vol.iloc[DAY - 10] = 0.0
    out = jc.find_mismatches(adj, raw.drop(raw.index[DAY - 20]), vol)
    assert out["flagged"].iloc[DAY] and out["liquid"].iloc[DAY] == 1.0


def test_liquidity_reads_only_sessions_before_the_day():
    adj, raw, vol = _series(4.21, 0.0, shares=100.0)
    vol.iloc[DAY:] = 1e12
    assert jc.find_mismatches(adj, raw, vol)["liquid"].iloc[DAY] == 0.0


def test_future_bars_never_change_an_earlier_day():
    rng = np.random.default_rng(7)
    idx = pd.bdate_range("2023-01-02", periods=300)
    raw = pd.Series(np.round(50 * np.exp(np.cumsum(rng.normal(0, 0.05, 300))), 2), idx)
    adj = pd.Series(np.round(raw * np.exp(np.cumsum(rng.normal(0, 0.06, 300))), 2), idx).clip(lower=0.02)
    vol = pd.Series(rng.integers(100_000, 2_000_000, 300).astype(float), idx)
    base = jc.find_mismatches(adj, raw, vol)
    cut = 200
    assert base["flagged"].iloc[:cut].any() and base["flagged"].iloc[cut:].any()
    a2, r2, v2 = adj.copy(), raw.copy(), vol.copy()
    a2.iloc[cut:] *= 9.0
    r2.iloc[cut:] *= 0.1
    v2.iloc[cut:] = 1.0
    changed = jc.find_mismatches(a2, r2, v2)
    pd.testing.assert_frame_equal(changed.iloc[:cut], base.iloc[:cut], check_exact=True)
    assert not changed.iloc[cut:].equals(base.iloc[cut:])


def test_list_text_is_capped():
    case = {"symbol": "A", "date": "2024-01-02", "adj_return": 1.0, "raw_return": 0.0}
    text = jc.list_text([case] * 13)
    assert text.count("A 2024-01-02") == jc.MAX_NAMES and text.endswith("+3 more")
