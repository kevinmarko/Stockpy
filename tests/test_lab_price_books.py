"""Tests for validation/lab_price_books.py: the shared equal-weight control,
L5 (short-term reversal) and L6 (low volatility). Synthetic bars only."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from execution.cost_model import TieredCostModel
from validation import lab_books as lb
from validation import lab_price_books as pb


class FlatCost:
    def __init__(self, bps: float):
        self.bps = bps

    def calculate_cost(self, side, shares, price, **_):
        return {"total_bps": self.bps}


def _panel(n_days=700, n_names=60, seed=0, start="2006-01-02"):
    rng = np.random.default_rng(seed)
    cal = pd.bdate_range(start, periods=n_days)
    names = [f"N{i:02d}" for i in range(n_names)]
    vol = np.linspace(0.005, 0.03, n_names)
    r = rng.normal(0.0002, vol, (n_days, n_names))
    close = pd.DataFrame(30 * np.exp(np.cumsum(r, axis=0)), index=cal, columns=names)
    return cal, close


def _monthly_universe(cal, close, first=260):
    signals = lb.month_end_signal_days(cal, start=cal[first])
    return {s: tuple(close.columns) for s in signals}


# --- calendar and universe --------------------------------------------------

def test_week_end_signal_days_uses_the_last_real_session_and_skips_the_open_week():
    # Fri 2020-07-03 is a holiday: that week's signal is Thursday.
    cal = pd.bdate_range("2020-06-29", "2020-07-14").drop(pd.Timestamp("2020-07-03"))
    days = pb.week_end_signal_days(cal)
    assert days == [pd.Timestamp("2020-07-02"), pd.Timestamp("2020-07-10")]  # 07-14's week is open
    assert pb.week_end_signal_days(cal, start=pd.Timestamp("2020-07-06")) == [pd.Timestamp("2020-07-10")]
    assert pb.week_end_signal_days(pd.DatetimeIndex([])) == []


def test_universe_asof_takes_the_latest_built_on_or_before_the_day():
    u = {pd.Timestamp("2020-01-31"): ("A",), pd.Timestamp("2020-02-28"): ("B",)}
    assert pb.universe_asof(u, pd.Timestamp("2020-01-30")) is None
    assert pb.universe_asof(u, pd.Timestamp("2020-02-27")) == ("A",)
    assert pb.universe_asof(u, pd.Timestamp("2020-02-28")) == ("B",)


# --- scores -----------------------------------------------------------------

def test_short_term_return_needs_the_full_window():
    cal = pd.bdate_range("2020-01-01", periods=10)
    c = pd.DataFrame({"A": np.arange(10, 20, dtype=float), "B": np.arange(10, 20, dtype=float)}, index=cal)
    c.iloc[4, 1] = np.nan  # a gap inside B's window
    r = pb.short_term_return(c, 5)
    assert np.isnan(r["A"].iloc[4]) and r["A"].iloc[5] == pytest.approx(15 / 10 - 1)
    assert r["A"].iloc[9] == pytest.approx(19 / 14 - 1)
    assert r["B"].iloc[5:10].isna().all()  # every window that contains the gap
    with pytest.raises(ValueError):
        pb.short_term_return(c, 0)


def test_trailing_vol_matches_numpy_and_needs_min_returns():
    cal, close = _panel(300, 3, seed=1)
    v = pb.trailing_vol(close, 252, 200)
    lr = np.log(close["N01"] / close["N01"].shift(1))
    expect = lr.iloc[-252:].std(ddof=1)
    assert v["N01"].iloc[-1] == pytest.approx(expect)
    assert np.isnan(v["N01"].iloc[199]) and np.isfinite(v["N01"].iloc[200])  # 200 returns at t=200
    flat = pd.DataFrame({"F": 10.0}, index=cal)
    assert pb.trailing_vol(flat, 252, 200)["F"].isna().all()  # degenerate, not a score
    with pytest.raises(ValueError):
        pb.trailing_vol(close, 10, 20)


def test_losers_count_floor_and_cap():
    assert pb.losers_count(500) == 50
    assert pb.losers_count(800) == 80
    assert pb.losers_count(450) == 50  # the 50-name floor
    assert pb.losers_count(30) == 30   # never more than were ranked
    assert pb.losers_count(0) == 0
    assert pb.losers_count(30, 0.1, 1) == 3


# --- schedules --------------------------------------------------------------

def test_l5_holds_last_weeks_biggest_losers_from_the_latest_universe():
    cal = pd.bdate_range("2020-01-01", "2020-03-20")
    names = [f"N{i}" for i in range(10)]
    close = pd.DataFrame(100.0, index=cal, columns=names)
    s = pd.Timestamp("2020-02-07")  # a Friday
    i = cal.get_loc(s)
    for k, n in enumerate(names):  # N0 fell most, N9 rose most over the 5 sessions to s
        close.loc[cal[i - 4]:s, n] = 100.0 * (1 + (k - 5) / 100.0)
    universe = {pd.Timestamp("2020-01-31"): tuple(names[:8])}  # N8, N9 not members
    out = pb.l5_schedules(close, universe, pb.L5Params(frac=0.25, min_names=1))
    f = cal[i + 1]
    assert sorted(out["losers"][f]) == ["N0", "N1"]  # 25% of 8 members
    assert out["losers"][f]["N0"] == pytest.approx(0.5)
    row = next(r for r in out["log"] if r["signal_day"] == "2020-02-07")
    assert row == {"signal_day": "2020-02-07", "universe": 8, "ranked": 8, "held": 2}


def test_l6_enters_the_lowest_fifth_and_keeps_names_inside_the_band():
    cal, close = _panel(400, 20, seed=2)  # volatility rises with the column number
    signals = lb.month_end_signal_days(cal, start=cal[260])
    universe = {s: tuple(close.columns) for s in signals}
    out = pb.l6_schedules(close, universe)
    fills = sorted(out["low_vol"])
    first = set(out["low_vol"][fills[0]])
    assert first == {"N00", "N01", "N02", "N03"}  # lowest 20% of 20
    # Band: a held name ranked 5th-8th stays; one ranked 9th or worse goes.
    ranked = [f"N{i:02d}" for i in range(20)]
    sixth = ranked[1:6] + ["N00"] + ranked[6:]
    ninth = ranked[1:9] + ["N00"] + ranked[9:]
    assert lb.banded_selection(sixth, ["N00"], 0.2, 0.4) == ["N01", "N02", "N03", "N04", "N00"]
    assert "N00" not in lb.banded_selection(ninth, ["N00"], 0.2, 0.4)


def test_equal_weight_schedule_holds_every_member_monthly():
    cal, close = _panel(400, 10)
    universe = _monthly_universe(cal, close)
    sched = pb.equal_weight_schedule(cal, universe)
    assert len(sched) == len(universe)
    for w in sched.values():
        assert set(w) == set(close.columns) and sum(w.values()) == pytest.approx(1.0)


def test_name_turnover_counts_replaced_names_without_prices():
    f = [pd.Timestamp(d) for d in ("2020-01-02", "2020-01-09", "2020-01-16")]
    sched = {f[0]: {"A": .5, "B": .5}, f[1]: {"A": .5, "C": .5}, f[2]: {"A": .5, "C": .5}}
    out = pb.name_turnover(sched)
    assert out == {"fills": 3, "mean_names_held": 2.0, "min_names_held": 2, "mean_name_turnover_per_fill": 0.25}
    assert pb.name_turnover({})["mean_name_turnover_per_fill"] is None


def test_beta_alpha_recovers_a_known_line_and_refuses_a_flat_control():
    idx = pd.bdate_range("2020-01-01", periods=300)
    c = pd.Series(np.random.default_rng(0).normal(0, 0.01, 300), index=idx)
    t = 0.5 * c + 0.0001
    out = pb.beta_alpha(t, c)
    assert out["beta"] == pytest.approx(0.5) and out["alpha_annualized"] == pytest.approx(0.0252)
    assert pb.beta_alpha(t, pd.Series(0.0, index=idx))["beta"] is None
    assert pb.beta_alpha(t.iloc[:1], c.iloc[:1])["beta"] is None


# --- books ------------------------------------------------------------------

def test_l5_books_are_net_of_costs_and_compare_from_the_later_start():
    cal, close = _panel(600, 60, seed=5)
    universe = _monthly_universe(cal, close)
    built = pb.build_l5_books(close, universe, FlatCost(10.0), params=pb.L5Params(min_names=6))
    books = built["books"]
    assert set(books) == {"losers", "equal_weight", "control"}
    lo, ew = books["losers"], books["equal_weight"]
    later = max(lo.start, ew.start)
    assert built["comparison_start"] == lo.returns.index[lo.returns.index > later][0]
    assert (lo.costs.loc[lo.turnover.index] > 0).all()
    r = lo.returns.dropna()
    g = lo.gross_returns.loc[r.index]
    assert (r <= g + 1e-15).all() and (r < g).any()
    assert np.mean([len(v) for v in lo.holdings.values()]) == pytest.approx(6.0)
    # Weekly whole-book replacement: far more fills than the monthly control.
    assert len(lo.turnover) > 3 * len(ew.turnover)


def test_l6_books_start_after_the_volatility_warm_up():
    cal, close = _panel(700, 40, seed=6)
    universe = _monthly_universe(cal, close, first=100)  # universe before 200 returns exist
    built = pb.build_l6_books(close, universe, TieredCostModel())
    low = built["books"]["low_vol"]
    assert low.start is not None and low.start > cal[200]
    assert built["comparison_start"] == low.returns.index[low.returns.index > low.start][0]
    assert all(low.holdings.values())  # never "started" holding nothing


# --- lookahead --------------------------------------------------------------

def _decisions_ignore_prices_from(close, universe, f, build, **kw):
    """True when shocking every price from fill day ``f`` on leaves every
    arm's holdings for fills up to ``f`` unchanged, and every return before f."""
    rng = np.random.default_rng(11)
    shocked = close.copy()
    mask = shocked.index >= f
    shocked.loc[mask] *= rng.uniform(0.3, 3.0, size=shocked.loc[mask].shape)
    a = build(close, universe, TieredCostModel(), **kw)["books"]
    b = build(shocked, universe, TieredCostModel(), **kw)["books"]
    for arm in a:
        ha = {d: v for d, v in a[arm].holdings.items() if d <= f}
        hb = {d: v for d, v in b[arm].holdings.items() if d <= f}
        if ha != hb:
            return False
        ra, rb = a[arm].returns.loc[:f - pd.Timedelta(days=1)], b[arm].returns.loc[:f - pd.Timedelta(days=1)]
        if not ra.equals(rb):
            return False
    return True


_STUDIES = {
    "l5": (pb.build_l5_books, {"params": pb.L5Params(min_names=6)}, "losers"),
    "l6": (pb.build_l6_books, {}, "low_vol"),
}


@pytest.mark.parametrize("study", ["l5", "l6"])
def test_decisions_never_see_the_fill_day_close(study):
    build, kw, trt = _STUDIES[study]
    cal, close = _panel(700, 60, seed=8)
    universe = _monthly_universe(cal, close)
    fills = sorted(build(close, universe, TieredCostModel(), **kw)["books"][trt].holdings)
    for f in (fills[2], fills[len(fills) // 2]):
        assert _decisions_ignore_prices_from(close, universe, f, build, **kw)


@pytest.mark.parametrize("target,make", [
    ("short_term_return", lambda orig: (lambda c, w=5: orig(c.shift(-1), w))),
    ("trailing_vol", lambda orig: (lambda c, w=252, m=200: orig(c.shift(-1), w, m))),
])
def test_the_lookahead_check_catches_a_planted_one_day_peek(monkeypatch, target, make):
    """Mutation check: with a score that reads tomorrow's close, the same
    check must fail, so the test above is not passing vacuously."""
    cal, close = _panel(700, 60, seed=8)
    universe = _monthly_universe(cal, close)
    build, kw, trt = _STUDIES["l5" if target == "short_term_return" else "l6"]
    monkeypatch.setattr(pb, target, make(getattr(pb, target)))
    fills = sorted(build(close, universe, TieredCostModel(), **kw)["books"][trt].holdings)
    assert not all(_decisions_ignore_prices_from(close, universe, f, build, **kw)
                   for f in (fills[2], fills[len(fills) // 2]))


def test_l6_schedule_carries_held_names_through_the_band(monkeypatch):
    """Month 1: N00 is least volatile and enters. Month 2: N00 ranks 6th of 20
    (inside the lowest 40%), so it stays. Month 3: it ranks 9th, so it goes."""
    cal = pd.bdate_range("2020-01-01", "2020-05-15")
    names = [f"N{i:02d}" for i in range(20)]
    close = pd.DataFrame(10.0, index=cal, columns=names)
    s1, s2, s3 = lb.month_end_signal_days(cal)[:3]
    vol = pd.DataFrame(np.nan, index=cal, columns=names)
    base = np.arange(1, 21, dtype=float)
    for s, n00_rank in ((s1, 0), (s2, 5), (s3, 8)):
        v = base.copy()
        order = [n for n in names if n != "N00"]
        order.insert(n00_rank, "N00")
        vol.loc[s, order] = v
    monkeypatch.setattr(pb, "trailing_vol", lambda c, w=252, m=200: vol)
    out = pb.l6_schedules(close, {s: tuple(names) for s in (s1, s2, s3)})
    fills = lb.fill_days(cal, [s1, s2, s3])
    assert "N00" in out["low_vol"][fills[s1]]
    assert "N00" in out["low_vol"][fills[s2]]
    assert "N00" not in out["low_vol"][fills[s3]]


def test_read_window_starts_after_both_arms_are_invested():
    """Batch review #7: on the later first fill the arm is still in cash and
    pays its buy-in, so the read starts the next session."""
    cal, close = _panel(700, 40, seed=6)
    universe = _monthly_universe(cal, close, first=100)
    built = pb.build_l6_books(close, universe, TieredCostModel())
    low, ew = built["books"]["low_vol"], built["books"]["equal_weight"]
    t0 = built["comparison_start"]
    assert t0 > max(low.start, ew.start)
    assert low.exposure.loc[t0 - pd.Timedelta(days=1):t0].iloc[-1] > 0.99  # invested going into t0
    assert low.gross_returns.loc[low.start] == 0.0  # the fill day itself earned nothing


def test_from_first_holding_drops_warm_up_fills_only():
    f = [pd.Timestamp(d) for d in ("2020-01-02", "2020-02-03", "2020-03-02", "2020-04-01")]
    sched = {f[0]: {}, f[1]: {}, f[2]: {"A": 1.0}, f[3]: {}}
    out = pb.from_first_holding(sched)
    assert sorted(out) == [f[2], f[3]]  # a later empty fill (a real move to cash) is kept
