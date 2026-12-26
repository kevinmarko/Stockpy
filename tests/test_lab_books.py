"""Tests for validation/lab_books.py (paper lab phase 1 books)."""
from __future__ import annotations

import hashlib

import numpy as np
import pandas as pd
import pytest

from execution.cost_model import TieredCostModel
from validation import lab_books as lb


class ZeroCost:
    def calculate_cost(self, side, shares, price, **_):
        return {"total_bps": 0.0}


class FlatCost:
    def __init__(self, bps: float):
        self.bps = bps

    def calculate_cost(self, side, shares, price, **_):
        return {"total_bps": self.bps}


def _panel(n_days=800, n_names=40, seed=0, start="2006-01-02"):
    rng = np.random.default_rng(seed)
    cal = pd.bdate_range(start, periods=n_days)
    names = [f"N{i:02d}" for i in range(n_names)]
    mu = rng.normal(0.0003, 0.0005, n_names)
    r = rng.normal(mu, 0.015, (n_days, n_names))
    close = pd.DataFrame(30 * np.exp(np.cumsum(r, axis=0)), index=cal, columns=names)
    spy = pd.Series(100 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, n_days))), index=cal, name="SPY")
    return cal, close, spy


# --- calendar ---------------------------------------------------------------

def test_month_end_signal_days_skips_the_incomplete_last_month():
    cal = pd.bdate_range("2020-01-01", "2020-03-17")
    days = lb.month_end_signal_days(cal)
    assert days == [pd.Timestamp("2020-01-31"), pd.Timestamp("2020-02-28")]


def test_month_end_signal_days_quarterly_filter_and_start():
    cal = pd.bdate_range("2020-01-01", "2021-01-15")
    q = lb.month_end_signal_days(cal, months={3, 6, 9, 12})
    assert [d.month for d in q] == [3, 6, 9, 12]
    late = lb.month_end_signal_days(cal, start=pd.Timestamp("2020-11-01"))
    assert late == [pd.Timestamp("2020-11-30"), pd.Timestamp("2020-12-31")]


def test_fill_days_lag_and_guards():
    cal = pd.bdate_range("2020-01-27", "2020-02-04")
    f = lb.fill_days(cal, [pd.Timestamp("2020-01-31")])
    assert f[pd.Timestamp("2020-01-31")] == pd.Timestamp("2020-02-03")
    assert lb.fill_days(cal, [pd.Timestamp("2020-02-04")]) == {}
    with pytest.raises(ValueError):
        lb.fill_days(cal, [pd.Timestamp("2020-01-31")], exec_lag=0)
    with pytest.raises(ValueError):
        lb.fill_days(cal, [pd.Timestamp("2020-02-01")])  # a Saturday


# --- scores and selection ---------------------------------------------------

def test_momentum_12_1_values():
    cal = pd.bdate_range("2020-01-01", periods=300)
    close = pd.DataFrame({"A": np.arange(1, 301, dtype=float)}, index=cal)
    m = lb.momentum_12_1(close)
    t = 299
    assert m["A"].iloc[t] == pytest.approx(close["A"].iloc[t - 22] / close["A"].iloc[t - 252] - 1)
    assert m["A"].iloc[:252].isna().all()
    with pytest.raises(ValueError):
        lb.momentum_12_1(close, skip_days=252, lookback_days=252)


def test_momentum_ignores_the_future_and_the_last_month():
    cal, close, _ = _panel(400)
    base = lb.momentum_12_1(close)
    t = 350
    bumped = close.copy()
    bumped.iloc[t - 21:] *= 3.0  # last month and everything after
    after = lb.momentum_12_1(bumped)
    pd.testing.assert_series_equal(base.iloc[t], after.iloc[t])


def test_rank_members_orders_breaks_ties_and_drops_missing():
    scores = pd.Series({"B": 1.0, "A": 1.0, "C": 3.0, "D": np.nan, "E": 9.0})
    assert lb.rank_members(scores, ["A", "B", "C", "D"]) == ["C", "A", "B"]


def test_top_and_banded_selection():
    ranked = [f"S{i}" for i in range(10)]  # S0 best
    assert lb.top_selection(ranked, 0.2) == ["S0", "S1"]
    # S3 held: inside top 40% (S0..S3), kept; S7 held: outside, sold.
    assert lb.banded_selection(ranked, ["S3", "S7"], 0.2, 0.4) == ["S0", "S1", "S3"]
    # a held name that left the universe is sold
    assert lb.banded_selection(ranked, ["GONE"], 0.2, 0.4) == ["S0", "S1"]
    with pytest.raises(ValueError):
        lb.banded_selection(ranked, [], 0.5, 0.4)
    with pytest.raises(ValueError):
        lb.top_selection(ranked, 0.0)


def test_random_selection_is_seeded_by_sleeve_and_date_only():
    members = [f"S{i:03d}" for i in range(500)]
    day = pd.Timestamp("2027-01-29")
    a = lb.random_selection(members, day)
    b = lb.random_selection(list(reversed(members)), day)
    c = lb.random_selection(members, pd.Timestamp("2027-02-26"))
    assert a == b and len(a) == 100 and len(set(a)) == 100
    assert a != c
    expected = int(hashlib.sha256(b"lab/control/random|2027-01-29").hexdigest()[:16], 16)
    assert lb.control_seed("lab/control/random", day) == expected
    assert lb.random_selection(members[:30], day) == sorted(members[:30])


# --- universe ---------------------------------------------------------------

def test_pit_universe_reads_only_the_window_up_to_each_signal_day():
    cal = pd.bdate_range("2020-01-01", periods=120)
    seen = {}

    class Result:
        def __init__(self, syms):
            self.symbols, self.candidates = syms, len(syms)
            self.dropped_coverage = self.dropped_price = self.dropped_excluded = self.short_by = 0

    class Rule:
        window = 60

    def fake_select(bars, sessions, as_of, rule, exclusions, sha):
        seen[as_of] = (min(sessions), max(sessions), bars["day"].max())
        return Result(sorted(set(bars["symbol"])))

    close = pd.DataFrame({"A": 10.0, "B": 12.0}, index=cal)
    vol = pd.DataFrame({"A": 1e6, "B": 1e6}, index=cal)
    signals = [cal[70], cal[100]]
    members, diag = lb.pit_universe(close, vol, cal, signals, rule=Rule(), select_fn=fake_select)
    for s in signals:
        lo, hi, max_bar = seen[s.strftime("%Y-%m-%d")]
        assert hi == s.strftime("%Y-%m-%d") and max_bar <= hi
        assert lo == cal[cal.get_loc(s) - 59].strftime("%Y-%m-%d")
    assert members[signals[0]] == ("A", "B") and diag[0]["size"] == 2


def test_pit_universe_with_the_real_rule_applies_the_price_floor_as_traded():
    from scripts.build_lab_universe import UniverseRule

    cal = pd.bdate_range("2020-01-01", periods=80)
    close = pd.DataFrame({"BIG": 40.0, "PENNY": 2.0, "ETF": 300.0}, index=cal)
    vol = pd.DataFrame({"BIG": 1e6, "PENNY": 1e9, "ETF": 1e8}, index=cal)
    members, diag = lb.pit_universe(close, vol, cal, [cal[-1]], rule=UniverseRule(size=5),
                                    exclusions={"ETF"})
    assert members[cal[-1]] == ("BIG",)
    assert diag[0]["dropped_price"] == 1 and diag[0]["dropped_excluded"] == 1


# --- managed exposure -------------------------------------------------------

def test_managed_exposure_targets_vol_and_caps_at_one():
    cal = pd.bdate_range("2010-01-01", periods=400)
    rng = np.random.default_rng(9)
    book = pd.Series(rng.normal(0, 0.024 / np.sqrt(252) * 10, 400), index=cal)  # ~24% vol
    spy = pd.Series(np.linspace(100, 200, 400), index=cal)  # rising: no crash
    out = lb.managed_exposure(book, cal[-1], spy, None, cal)
    vol = book.iloc[-126:].std(ddof=1) * np.sqrt(252)
    assert out["exposure"] == pytest.approx(min(1.0, 0.12 / vol))
    calm = pd.Series(rng.normal(0, 0.001, 400), index=cal)  # ~1.6% vol
    assert lb.managed_exposure(calm, cal[-1], spy, None, cal)["exposure"] == 1.0


def test_managed_exposure_warm_up_is_none():
    cal = pd.bdate_range("2010-01-01", periods=200)
    book = pd.Series(0.001, index=cal).where(cal > cal[100])
    out = lb.managed_exposure(book, cal[150], pd.Series(100.0, index=cal), None, cal)
    assert out["exposure"] is None


def test_crash_filter_needs_market_down_and_high_vix():
    cal = pd.bdate_range("2010-01-01", periods=400)
    rng = np.random.default_rng(11)
    book = pd.Series(rng.normal(0, 0.02, 400), index=cal)
    falling = pd.Series(np.linspace(200, 100, 400), index=cal)
    rising = pd.Series(np.linspace(100, 200, 400), index=cal)
    high = pd.Series(30.0, index=cal)
    low = pd.Series(15.0, index=cal)
    base = lb.managed_exposure(book, cal[-1], rising, high, cal)["exposure"]
    both = lb.managed_exposure(book, cal[-1], falling, high, cal)
    assert both["crash"] and both["exposure"] == pytest.approx(base * 0.5)
    assert not lb.managed_exposure(book, cal[-1], falling, low, cal)["crash"]
    assert not lb.managed_exposure(book, cal[-1], rising, high, cal)["crash"]
    stale = high.loc[: cal[-20]]  # last print 19 sessions old
    out = lb.managed_exposure(book, cal[-1], falling, stale, cal)
    assert not out["vix_known"] and not out["crash"]


# --- simulation -------------------------------------------------------------

def test_simulate_book_buy_and_hold_math_and_timing():
    cal = pd.bdate_range("2020-01-01", periods=6)
    close = pd.DataFrame({"A": [100, 110, 121, 121, 133.1, 133.1]}, index=cal, dtype=float)
    book = lb.simulate_book("t", close, {cal[1]: {"A": 0.5}}, ZeroCost())
    r = book.returns
    assert r.iloc[0] != r.iloc[0]  # NaN before the first fill
    assert r.iloc[1] == 0.0  # fill at day 1's close earns nothing on day 1
    assert r.iloc[2] == pytest.approx(0.05)  # half invested, +10%
    # drift: after +10%, A is 0.55/1.05 of NAV
    assert book.exposure.iloc[2] == pytest.approx(0.55 / 1.05)
    assert book.turnover.iloc[0] == pytest.approx(0.5)


def test_simulate_book_charges_costs_on_fill_days_only():
    cal = pd.bdate_range("2020-01-01", periods=5)
    close = pd.DataFrame({"A": 100.0, "B": 100.0}, index=cal)
    sched = {cal[1]: {"A": 1.0}, cal[3]: {"B": 1.0}}
    book = lb.simulate_book("t", close, sched, FlatCost(10.0))
    assert book.returns.iloc[1] == pytest.approx(-0.001)  # buy A: 1.0 x 10 bps
    assert book.returns.iloc[2] == 0.0
    assert book.returns.iloc[3] == pytest.approx(-0.002)  # sell A + buy B
    assert book.turnover.iloc[1] == pytest.approx(2.0)


def test_simulate_book_with_tiered_cost_model_is_net_of_costs():
    cal, close, _ = _panel(60, 5)
    sched = {cal[1]: {c: 0.2 for c in close.columns}}
    book = lb.simulate_book("t", close, sched, TieredCostModel())
    assert book.costs.iloc[1] > 0
    assert book.returns.iloc[1] < 0


def test_unfillable_target_is_dropped_and_weight_spread():
    cal = pd.bdate_range("2020-01-01", periods=4)
    close = pd.DataFrame({"A": 100.0, "B": [np.nan, np.nan, 100.0, 100.0]}, index=cal)
    book = lb.simulate_book("t", close, {cal[1]: {"A": 0.5, "B": 0.5}}, ZeroCost())
    assert book.unfillable == 1
    assert book.exposure.iloc[1] == pytest.approx(1.0)
    assert book.holdings[cal[1]] == ("A",)


def test_targets_over_one_are_refused():
    cal = pd.bdate_range("2020-01-01", periods=3)
    close = pd.DataFrame({"A": 100.0, "B": 100.0}, index=cal)
    with pytest.raises(ValueError):
        lb.simulate_book("t", close, {cal[1]: {"A": 0.7, "B": 0.7}}, ZeroCost())


# --- L1 end to end ----------------------------------------------------------

def _l1(close, spy, vix, cal, cost=None):
    signals = lb.month_end_signal_days(cal, start=cal[260])
    universe = {s: tuple(close.columns) for s in signals}
    return lb.build_l1_books(close, universe, spy, vix, cost or ZeroCost())


def test_l1_arms_follow_their_rules():
    cal, close, spy = _panel(900, 40)
    out = _l1(close, spy, None, cal)
    books = out["books"]
    raw_names = {len(v) for v in books["raw"].holdings.values()}
    assert raw_names == {8}  # top 20% of 40
    assert all(len(v) == 40 for v in books["control"].holdings.values())  # k=100 > 40 names
    band_sizes = [len(v) for v in books["band_only"].holdings.values()]
    assert min(band_sizes) >= 8 and max(band_sizes) <= 16
    # managed holds the band's names, scaled, and starts after the vol warm-up
    assert out["comparison_start"] > books["raw"].start
    for f, names in books["managed"].holdings.items():
        assert names == books["band_only"].holdings[f]
    assert books["managed"].exposure.dropna().max() <= 1.0 + 1e-9
    assert out["vix_unknown_months"] == sum(1 for e in out["exposure_log"] if e["exposure"] is not None)


def test_l1_books_have_no_lookahead():
    """Change every price after day T. No arm's return on or before T may move."""
    cal, close, spy = _panel(900, 40, seed=3)
    vix = pd.Series(30.0, index=cal)
    base = _l1(close, spy, vix, cal, TieredCostModel())
    T = cal[700]
    rng = np.random.default_rng(99)
    shocked = close.copy()
    shocked.loc[shocked.index > T] *= rng.uniform(0.3, 3.0, size=shocked.loc[shocked.index > T].shape)
    spy2 = spy.copy()
    spy2.loc[spy2.index > T] *= 0.2
    vix2 = vix.copy()
    vix2.loc[vix2.index > T] = 80.0
    after = _l1(shocked, spy2, vix2, cal, TieredCostModel())
    for arm in ("raw", "managed", "control", "band_only"):
        a = base["books"][arm].returns.loc[:T]
        b = after["books"][arm].returns.loc[:T]
        pd.testing.assert_series_equal(a, b, check_names=False)


def test_l1_decisions_never_see_the_fill_day_close():
    """Change every price from a fill day f onward. The names chosen for f
    (decided at the month-end close before it) and every exposure decided
    before f must not move, so no decision uses the price it trades at."""
    cal, close, spy = _panel(900, 40, seed=4)
    vix = pd.Series(30.0, index=cal)
    base = _l1(close, spy, vix, cal)
    fills = sorted(base["books"]["raw"].holdings)
    f = fills[len(fills) // 2]
    rng = np.random.default_rng(7)
    shocked = close.copy()
    mask = shocked.index >= f
    shocked.loc[mask] *= rng.uniform(0.3, 3.0, size=shocked.loc[mask].shape)
    spy2 = spy.copy()
    spy2.loc[spy2.index >= f] *= 0.2
    after = _l1(shocked, spy2, vix, cal)
    for arm in ("raw", "managed", "control", "band_only"):
        before_h = {d: v for d, v in base["books"][arm].holdings.items() if d <= f}
        after_h = {d: v for d, v in after["books"][arm].holdings.items() if d <= f}
        assert before_h == after_h, arm
    before_e = [e for e in base["exposure_log"] if pd.Timestamp(e["signal_day"]) < f]
    after_e = [e for e in after["exposure_log"] if pd.Timestamp(e["signal_day"]) < f]
    assert before_e == after_e


# --- code review fixes ------------------------------------------------------

class ShareCountCost:
    """Charges 1 bp per share traded, so the bps depend on the share count."""

    def __init__(self):
        self.prices = []

    def calculate_cost(self, side, shares, price, **_):
        self.prices.append(price)
        return {"total_bps": 0.0}


def test_costs_are_priced_at_the_as_traded_close_when_given():
    cal = pd.bdate_range("2020-01-01", periods=4)
    adjusted = pd.DataFrame({"A": 1.0}, index=cal)  # far below what traded (pre-split, adjusted)
    traded = pd.DataFrame({"A": 100.0}, index=cal)
    sched = {cal[1]: {"A": 1.0}}
    seen = ShareCountCost()
    lb.simulate_book("t", adjusted, sched, seen, trade_prices=traded)
    assert seen.prices == [100.0]
    seen_adj = ShareCountCost()
    lb.simulate_book("t", adjusted, sched, seen_adj)
    assert seen_adj.prices == [1.0]  # without trade prices: the adjusted close, as before
    # a missing as-traded close is carried from the day before
    gap = traded.copy()
    gap.loc[cal[1], "A"] = np.nan
    seen_gap = ShareCountCost()
    book = lb.simulate_book("t", adjusted, sched, seen_gap, trade_prices=gap)
    assert seen_gap.prices == [100.0] and book.cost_price_fallbacks == 0
    # with none to carry, it falls back to the adjusted one, never to nothing, and is counted
    gap.loc[cal[0], "A"] = np.nan
    seen_none = ShareCountCost()
    book = lb.simulate_book("t", adjusted, sched, seen_none, trade_prices=gap)
    assert seen_none.prices == [1.0] and book.cost_price_fallbacks == 1
    assert book.summary()["cost_price_fallbacks"] == 1


def test_an_as_traded_close_is_carried_at_most_five_sessions():
    cal = pd.bdate_range("2020-01-01", periods=10)
    adjusted = pd.DataFrame({"A": 1.0}, index=cal)
    traded = pd.DataFrame({"A": np.nan}, index=cal)
    traded.iloc[0, 0] = 100.0
    for k, want in ((5, 100.0), (6, 1.0)):
        seen = ShareCountCost()
        lb.simulate_book("t", adjusted, {cal[k]: {"A": 1.0}}, seen, trade_prices=traded)
        assert seen.prices == [want]


def test_tiered_cost_model_counts_real_shares_with_trade_prices():
    cal = pd.bdate_range("2020-01-01", periods=4)
    adjusted = pd.DataFrame({"A": 0.30}, index=cal)
    traded = pd.DataFrame({"A": 30.0}, index=cal)
    sched = {cal[1]: {"A": 1.0}, cal[2]: {}}  # buy, then sell everything
    adj_book = lb.simulate_book("t", adjusted, sched, TieredCostModel(), trade_prices=None)
    real_book = lb.simulate_book("t", adjusted, sched, TieredCostModel(), trade_prices=traded)
    # the sell's per-share TAF is 100x smaller at the real price
    assert real_book.costs.iloc[2] < adj_book.costs.iloc[2]


def test_summary_covers_only_the_window_it_is_given():
    cal = pd.bdate_range("2020-01-01", periods=200)
    close = pd.DataFrame({"A": 100 * np.exp(np.linspace(0, 0.5, 200)), "B": 100.0}, index=cal)
    sched = {cal[1]: {"A": 1.0}, cal[100]: {"B": 1.0}}
    book = lb.simulate_book("t", close, sched, FlatCost(10.0))
    whole = book.summary()
    tail = book.summary(cal[120])
    assert whole["start"] == str(cal[1].date()) and tail["start"] == str(cal[120].date())
    assert whole["fills"] == 2 and tail["fills"] == 0
    assert tail["days"] == 80
    assert tail["total_cost"] == 0.0 and whole["total_cost"] > 0
    # the book held on the window's first day (the cal[100] fill) counts toward names held
    assert tail["mean_names_held"] == 1.0
    early = book.summary(cal[50])
    assert early["mean_names_held"] == 1.0 and early["fills"] == 1


def test_realized_vol_treats_a_near_constant_book_as_degenerate():
    cal = pd.bdate_range("2020-01-01", periods=130)
    flat = pd.Series(1e-3, index=cal) + pd.Series(np.arange(130) * 1e-18, index=cal)
    assert lb.realized_vol(flat, cal[-1], 126) is None
    out = lb.managed_exposure(flat, cal[-1], pd.Series(100.0, index=cal), None, cal)
    assert out["exposure"] is None


# --- lr035 (review 2026-11-30): managed weights are the logged exposure -------

@pytest.mark.parametrize("crash", [False, True], ids=["no_crash", "forced_crash"])
def test_l1_managed_weights_sum_to_the_logged_exposure(crash):
    """Every managed fill's weights add up to the exposure logged for its signal
    day (the rest is cash), and a forced crash-filter month (SPY below its level
    a year earlier and VIX above 25 on the signal day) halves it."""
    cal, close, _spy = _panel(900, 40, seed=5)
    close = 30.0 * (close / 30.0) ** 2.5  # a volatile book, so the vol target scales it below 1
    spy = pd.Series(np.linspace(200.0, 100.0, len(cal)) if crash else np.linspace(100.0, 200.0, len(cal)),
                    index=cal)
    vix = pd.Series(40.0, index=cal)
    out = _l1(close, spy, vix, cal)
    fills = lb.fill_days(cal, sorted(pd.Timestamp(e["signal_day"]) for e in out["exposure_log"]), 1)
    by_fill = {fills[pd.Timestamp(e["signal_day"])]: e for e in out["exposure_log"]
               if pd.Timestamp(e["signal_day"]) in fills}
    sched = out["schedules"]["managed"]
    assert sched
    for f, w in sched.items():
        e = by_fill[f]
        assert sum(w.values()) == pytest.approx(e["exposure"], abs=1e-12)
        assert e["crash_filter"] is crash and e["vix_known"]
        unscaled = min(1.0, lb.L1Params().vol_target / e["book_vol"])
        assert e["exposure"] == pytest.approx(unscaled * (0.5 if crash else 1.0), abs=1e-12)
    assert min(sum(w.values()) for w in sched.values()) < 0.9  # partly in cash, crash or not
    if crash:
        assert out["crash_filter_months"] == len(sched)
        assert max(sum(w.values()) for w in sched.values()) <= 0.5 + 1e-12


def test_spy_below_year_ago_is_the_crash_filters_market_leg():
    cal = pd.bdate_range("2020-01-01", periods=300)
    falling = pd.Series(np.linspace(200.0, 100.0, 300), index=cal)
    rising = pd.Series(np.linspace(100.0, 200.0, 300), index=cal)
    assert lb.spy_below_year_ago(falling, cal[-1], cal)
    assert not lb.spy_below_year_ago(rising, cal[-1], cal)
    assert not lb.spy_below_year_ago(falling, cal[100], cal)  # no close a year back: unknown, not down
    assert not lb.spy_below_year_ago(falling, pd.Timestamp("2030-01-01"), cal)


# --- lr045 (review 2026-11-30): the worst calendar month ------------------------

def test_worst_calendar_month_is_compounded_within_each_month():
    idx = pd.to_datetime(["2020-01-30", "2020-01-31", "2020-02-03", "2020-02-04", "2020-03-02"])
    r = pd.Series([0.10, -0.05, -0.10, -0.10, np.nan], index=idx)
    period, value = lb.worst_calendar_month(r)
    assert period == "2020-02" and value == pytest.approx(0.9 * 0.9 - 1.0)
    assert lb.worst_calendar_month(pd.Series([np.nan], index=idx[:1])) is None


def test_summary_reports_the_worst_month_of_its_window():
    cal = pd.bdate_range("2020-01-01", periods=200)
    close = pd.DataFrame({"A": 100 * np.exp(np.linspace(0, 0.5, 200)), "B": 100.0}, index=cal)
    close.loc[cal[120]:, "A"] *= 0.8  # a lasting 20% fall in one month
    book = lb.simulate_book("t", close, {cal[1]: {"A": 1.0}}, ZeroCost())
    s = book.summary()
    want = lb.worst_calendar_month(book.returns)
    assert (s["worst_month_period"], s["worst_month"]) == want and s["worst_month"] < 0
    empty = lb.simulate_book("t", close, {}, ZeroCost()).summary()
    assert empty["worst_month"] is None and empty["worst_month_period"] is None


def test_simulate_book_is_quiet_and_bit_identical_when_matmul_raises_false_flags():
    """macOS Accelerate can set floating-point flags for finite inputs: no warning, and the same
    bits as a plain ``w @ r`` book. The flags need about 1,000 names or more (at 500 none were
    seen); on a BLAS without them the quiet half passes trivially, so the next test forces one."""
    import warnings

    n = 1200
    rng = np.random.default_rng(3)
    cal = pd.bdate_range("2024-01-02", periods=60)
    cols = [f"S{i:04d}" for i in range(n)]
    close = pd.DataFrame(50 * np.exp(np.cumsum(rng.normal(0, 0.02, (60, n)), axis=0)), index=cal, columns=cols)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        book = lb.simulate_book("t", close, {cal[1]: dict.fromkeys(cols, 1 / n)}, ZeroCost())
    w = np.full(n, 1 / n)
    # The same array layout as simulate_book: a dot product over another stride rounds differently.
    held = pd.DataFrame(close.to_numpy(dtype=float), index=cal).ffill().to_numpy(dtype=float)
    rets = np.where(True, np.vstack([np.zeros((1, n)), held[1:] / held[:-1] - 1.0]), 0.0)
    want = []
    for r in rets[2:]:
        with np.errstate(all="ignore"):
            g = float(w @ r)
        want.append(g)
        w = w * (1.0 + r) / (1.0 + g)
    assert list(book.gross_returns)[2:] == want


def test_simulate_book_silences_a_flag_raised_inside_the_product(monkeypatch):
    """Platform-independent half of the guard: a weights array whose ``@`` always raises the
    divide and invalid flags."""
    import warnings

    products = []

    class Flagging(np.ndarray):
        def __matmul__(self, other):
            products.append(1)
            np.ones(1) / np.zeros(1)
            np.zeros(1) / np.zeros(1)
            return np.asarray(self) @ other

    class NumpyWithFlaggingZeros:
        def __getattr__(self, name):
            return getattr(np, name)

        def zeros(self, *args, **kwargs):
            return np.zeros(*args, **kwargs).view(Flagging)

    cal = pd.bdate_range("2024-01-02", periods=5)
    close = pd.DataFrame({"A": [10.0, 11.0, 12.0, 13.0, 14.0]}, index=cal)
    monkeypatch.setattr(lb, "np", NumpyWithFlaggingZeros())
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        book = lb.simulate_book("t", close, {cal[1]: {"A": 1.0}}, ZeroCost())
    assert products
    assert book.gross_returns.iloc[2] == pytest.approx(12.0 / 11.0 - 1.0)


def test_simulate_book_refuses_a_return_that_is_not_finite():
    """The silenced flags must not hide a real problem: a NaN weight used to turn the rest of the
    book into NaN without a word."""
    cal = pd.bdate_range("2024-01-02", periods=5)
    close = pd.DataFrame({"A": [10.0, 11.0, 12.0, 13.0, 14.0]}, index=cal)
    with pytest.raises(ValueError, match="2024-01-04 is not finite"):
        lb.simulate_book("t", close, {cal[1]: {"A": float("nan")}}, ZeroCost())
