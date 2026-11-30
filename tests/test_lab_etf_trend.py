"""Tests for validation/lab_etf_trend.py: paper lab L4, 12-month trend across
ten asset-class ETFs vs a fixed 60/40 (docs/experiments/l4_etf_trend.md,
2026-11-30 note). Synthetic bars only: no network, no database."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from execution.cost_model import TieredCostModel
from validation import lab_books as lb
from validation import lab_etf_trend as et


class FlatCost:
    def __init__(self, bps: float):
        self.bps = bps

    def calculate_cost(self, side, shares, price, **_):
        return {"total_bps": self.bps}


def _panel(n_days=700, seed=0, start="2006-01-02", late=None):
    """Adjusted closes for the ten ETFs. ``late`` maps a symbol to the session
    index of its first bar (earlier rows NaN, as before a fund's inception)."""
    rng = np.random.default_rng(seed)
    cal = pd.bdate_range(start, periods=n_days)
    cols = {}
    for i, sym in enumerate(et.L4_ETFS):
        drift = 0.0001 if sym == "BIL" else 0.0004 * ((i % 4) - 1.2)
        vol = 0.0003 if sym == "BIL" else 0.006 + 0.003 * (i % 5)
        cols[sym] = 50 * np.exp(np.cumsum(rng.normal(drift, vol, n_days)))
    close = pd.DataFrame(cols, index=cal)
    for sym, first in (late or {}).items():
        close.iloc[:first, close.columns.get_loc(sym)] = np.nan
    return cal, close


# --- the arms' rules --------------------------------------------------------

def test_the_ten_etfs_and_the_cash_leg_are_the_study_files():
    assert et.L4_ETFS == ("SPY", "EFA", "EEM", "IEF", "TLT", "TIP", "GLD", "DBC", "VNQ", "BIL")
    assert et.CASH_ETF == "BIL" and len(et.RISK_ETFS) == 9 and "BIL" not in et.RISK_ETFS
    assert et.L4_BAR_SYMBOLS == tuple(sorted(et.L4_ETFS))
    p = et.L4Params()
    assert (p.lookback, p.vol_window) == (252, 60)        # "fixed now", not tuned
    assert dict(p.sixty_forty) == {"SPY": 0.6, "IEF": 0.4}


def test_total_return_is_a_two_point_ratio_on_adjusted_closes():
    idx = pd.bdate_range("2020-01-01", periods=6)
    c = pd.DataFrame({"A": [10, 11, 12, 13, 14, 15], "B": [10, np.nan, 12, 13, 0, 15]}, index=idx, dtype=float)
    tr = et.total_return(c, 2)
    assert tr["A"].iloc[2] == pytest.approx(12 / 10 - 1)
    assert tr["A"].iloc[5] == pytest.approx(15 / 13 - 1)
    assert np.isnan(tr["B"].iloc[3])     # its close two sessions back is missing: never filled in
    assert np.isnan(tr["B"].iloc[4])     # a non-positive close is not a price
    assert np.isnan(tr["A"].iloc[1])     # not enough history


def test_inverse_vol_slots_normalize_and_skip_degenerate_volatility():
    w = et.inverse_vol_slots(pd.Series({"A": 0.01, "B": 0.02, "C": 0.0, "D": np.nan}))
    assert set(w) == {"A", "B"}
    assert w["A"] == pytest.approx(2 / 3) and w["B"] == pytest.approx(1 / 3)
    assert et.inverse_vol_slots(pd.Series({"A": np.nan})) == {}


def _inputs(tr_overrides=None, vol_overrides=None):
    tr = pd.Series({s: 0.10 for s in et.L4_ETFS})
    tr["BIL"] = 0.02
    vol = pd.Series({s: 0.01 * (1 + i) for i, s in enumerate(et.RISK_ETFS)})
    for k, v in (tr_overrides or {}).items():
        tr[k] = v          # plain assignment: Series.update would skip a NaN
    for k, v in (vol_overrides or {}).items():
        vol[k] = v
    return tr, vol


def test_trend_weights_known_answer():
    """Inverse-vol slots over the nine; a slot out of trend goes to BIL; a tie
    with BIL's return is not "beating" it (2026-11-30 note, item 4)."""
    tr, vol = _inputs({"EEM": -0.05, "GLD": 0.02})   # EEM loses to BIL, GLD ties it
    out = et.trend_weights(tr, vol)
    inv = {s: 1.0 / vol[s] for s in et.RISK_ETFS}
    total = sum(inv.values())
    slot = {s: inv[s] / total for s in et.RISK_ETFS}
    assert out["to_cash"] == ["EEM", "GLD"] and out["missing"] == []
    assert out["in_trend"] == [s for s in et.RISK_ETFS if s not in ("EEM", "GLD")]
    w = out["weights"]
    assert w["BIL"] == pytest.approx(slot["EEM"] + slot["GLD"])
    for s in out["in_trend"]:
        assert w[s] == pytest.approx(slot[s])
    assert "EEM" not in w and "GLD" not in w
    assert sum(w.values()) == pytest.approx(1.0)     # fully invested


def test_all_out_of_trend_is_all_bil_and_all_in_holds_no_bil():
    tr, vol = _inputs({s: -0.5 for s in et.RISK_ETFS})
    assert et.trend_weights(tr, vol)["weights"] == pytest.approx({"BIL": 1.0})
    tr, vol = _inputs()
    w = et.trend_weights(tr, vol)["weights"]
    assert "BIL" not in w and sum(w.values()) == pytest.approx(1.0)


def test_a_missing_input_is_never_filled_in():
    tr, vol = _inputs(vol_overrides={"DBC": np.nan})
    out = et.trend_weights(tr, vol)
    assert out["missing"] == ["DBC"] and "DBC" not in out["weights"]
    assert sum(out["weights"].values()) == pytest.approx(1.0)   # renormalized over the eight
    tr, vol = _inputs({"BIL": np.nan})
    out = et.trend_weights(tr, vol)
    assert out["weights"] is None and "BIL" in out["reason"]     # no slot can be decided


# --- schedules --------------------------------------------------------------

def test_both_arms_start_on_the_first_month_all_ten_are_complete():
    # BIL's first bar is session 100, so its 12-month return exists from session 352.
    cal, close = _panel(700, late={"BIL": 100})
    sch = et.l4_schedules(close)
    signals = lb.month_end_signal_days(cal)
    first_ok = cal[100 + 252]
    want = min(s for s in signals if s >= first_ok)
    assert sch["start_signal_day"] == want
    fills = lb.fill_days(cal, signals)
    assert min(sch["trend"]) == fills[want] == min(sch["sixty_forty"])
    assert set(sch["trend"]) == set(sch["sixty_forty"])            # same fill days, every month
    for f, w in sch["sixty_forty"].items():
        assert w == {"SPY": 0.6, "IEF": 0.4}
    for f, w in sch["trend"].items():
        assert sum(w.values()) == pytest.approx(1.0) and set(w) <= set(et.L4_ETFS)
    assert sch["short_rebalances"] == 0 and all(r["traded"] for r in sch["log"])


def test_the_schedule_is_the_rule_applied_to_each_signal_days_inputs():
    cal, close = _panel(700, seed=3)
    sch = et.l4_schedules(close)
    tr, vol = et.l4_inputs(close)
    fills = lb.fill_days(cal, lb.month_end_signal_days(cal))
    for row in sch["log"][:5] + sch["log"][-3:]:
        s = pd.Timestamp(row["signal_day"])
        want = et.trend_weights(tr.loc[s], vol.loc[s])["weights"]
        assert sch["trend"][fills[s]] == want


def test_a_gap_after_the_start_is_counted_and_bil_missing_means_no_fill():
    cal, close = _panel(700, seed=4)
    sch0 = et.l4_schedules(close)
    signals = [pd.Timestamp(r["signal_day"]) for r in sch0["log"]]
    gap_eem, gap_bil = signals[3], signals[6]
    bad = close.copy()
    bad.loc[gap_eem, "EEM"] = np.nan                  # EEM has no close, so no inputs, that day
    bad.loc[gap_bil, "BIL"] = np.nan                  # BIL has no 12-month return that day
    sch = et.l4_schedules(bad)
    fills = lb.fill_days(cal, lb.month_end_signal_days(cal))
    log = {r["signal_day"]: r for r in sch["log"]}
    assert "EEM" not in sch["trend"][fills[gap_eem]]
    assert sum(sch["trend"][fills[gap_eem]].values()) == pytest.approx(1.0)
    # One missing close removes two daily returns, so EEM stays out until its
    # 60-session window is whole again (every return must be finite; item 5).
    pos = cal.get_loc(gap_eem)
    for s in signals:
        if gap_eem < s and cal.get_loc(s) <= pos + 60:
            assert log[s.strftime("%Y-%m-%d")]["missing"] == ["EEM"]
    assert fills[gap_bil] not in sch["trend"] and fills[gap_bil] not in sch["sixty_forty"]
    assert log[gap_bil.strftime("%Y-%m-%d")]["traded"] is False
    gaps = [r for r in sch["log"] if r["missing"] or not r["traded"]]
    assert sch["short_rebalances"] == len(gaps) >= 3
    assert sch0["short_rebalances"] == 0
    cov = et.coverage(bad)
    assert cov["short_rebalances"] == len(cov["gaps"]) == len(gaps)


def test_no_complete_month_means_no_start():
    cal, close = _panel(200)                          # too short for any 12-month return
    sch = et.l4_schedules(close)
    assert sch["start_signal_day"] is None and sch["trend"] == {} and sch["sixty_forty"] == {}
    cal, close = _panel(700)
    cov = et.coverage(close.assign(DBC=np.nan))       # one ETF with no bars: never complete
    assert cov["start_signal_day"] is None and cov["first_fill"] is None and cov["rebalances"] == 0
    assert next(e for e in cov["etfs"] if e["symbol"] == "DBC")["bars"] == 0


# --- books ------------------------------------------------------------------

def test_books_are_net_of_costs_and_compare_from_the_session_after_the_first_fill():
    cal, close = _panel(700, seed=5)
    free = et.build_l4_books(close, FlatCost(0.0))
    paid = et.build_l4_books(close, FlatCost(25.0))
    for arm in ("trend", "sixty_forty"):
        fb, pb = free["books"][arm], paid["books"][arm]
        assert pb.costs.sum() > 0 and fb.costs.sum() == 0
        f0 = min(fb.holdings)
        assert pb.returns.loc[f0] < fb.returns.loc[f0]           # the buy-in is charged
    t0 = paid["comparison_start"]
    first = min(paid["books"]["trend"].holdings)
    assert t0 == cal[cal > first][0]
    assert paid["schedules"]["trend"] and set(paid["books"]) == {"trend", "sixty_forty"}
    # The read's books are the schedules it returns (the live sleeves trade those).
    for arm in ("trend", "sixty_forty"):
        for f, w in paid["schedules"][arm].items():
            assert tuple(sorted(w)) == paid["books"][arm].holdings[f]


def test_tiered_cost_model_charges_every_monthly_trade():
    cal, close = _panel(700, seed=6)
    built = et.build_l4_books(close, TieredCostModel(), trade_prices=close)
    sixty = built["books"]["sixty_forty"]
    fills = sorted(sixty.holdings)
    assert len(fills) > 5
    assert all(sixty.costs.loc[f] > 0 for f in fills)          # drifted weights are reset each month


# --- lookahead --------------------------------------------------------------

def _decisions_ignore_prices_from(close, f):
    """Shock every price from fill day ``f`` on: every target and holding for
    fills up to ``f``, and every return before ``f``, must be bit-identical."""
    rng = np.random.default_rng(11)
    shocked = close.copy()
    mask = shocked.index >= f
    shocked.loc[mask] *= rng.uniform(0.3, 3.0, size=shocked.loc[mask].shape)
    a = et.build_l4_books(close, TieredCostModel())
    b = et.build_l4_books(shocked, TieredCostModel())
    for arm in ("trend", "sixty_forty"):
        sa = {d: w for d, w in a["schedules"][arm].items() if d <= f}
        sb_ = {d: w for d, w in b["schedules"][arm].items() if d <= f}
        if sa != sb_:
            return False
        ra = a["books"][arm].returns.loc[:f - pd.Timedelta(days=1)]
        rb = b["books"][arm].returns.loc[:f - pd.Timedelta(days=1)]
        if not ra.equals(rb):
            return False
    return True


def test_decisions_never_see_the_fill_day_close():
    cal, close = _panel(800, seed=8)
    fills = sorted(et.l4_schedules(close)["trend"])
    for f in (fills[1], fills[len(fills) // 2], fills[-1]):
        assert _decisions_ignore_prices_from(close, f)


@pytest.mark.parametrize("target", ["total_return", "trailing_vol"])
def test_the_lookahead_check_catches_a_planted_one_day_peek(monkeypatch, target):
    """Mutation check: with an input that reads tomorrow's close, the same
    check fails, so the test above does not pass vacuously."""
    cal, close = _panel(800, seed=8)
    orig = getattr(et, target)
    monkeypatch.setattr(et, target, lambda c, *a, **k: orig(c.shift(-1), *a, **k))
    fills = sorted(et.l4_schedules(close)["trend"])
    assert not all(_decisions_ignore_prices_from(close, f) for f in (fills[1], fills[len(fills) // 2]))


# --- exploratory ------------------------------------------------------------

def test_worst_spy_months_uses_complete_months_and_the_lowest_spy_returns():
    cal = pd.bdate_range("2020-01-01", "2020-12-31")
    month_ret = {1: 0.02, 2: -0.10, 3: -0.20, 4: 0.03, 5: 0.01, 6: -0.05, 7: 0.04, 8: 0.0,
                 9: -0.01, 10: 0.02, 11: 0.05, 12: 0.01}
    spy = pd.Series(0.0, index=cal)
    for m, r in month_ret.items():
        days = cal[cal.month == m]
        spy.loc[days[0]] = r                               # the month's whole return on its first day
    arm = spy * 0.5
    # Start mid-January: January is partial; December is the calendar's last month.
    out = et.worst_spy_months(spy, {"trend": arm}, cal, pd.Timestamp("2020-01-15"))
    assert out["months"] == 10                              # Feb..Nov
    assert out["k"] == 1 and out["worst"] == ["2020-03"]
    assert out["arms"]["trend"]["mean_monthly"] == pytest.approx(-0.10)
    assert out["arms"]["SPY"]["compounded"] == pytest.approx(-0.20)
    gap = arm.copy()
    gap.loc[cal[cal.month == 3][3]] = np.nan                # an arm missing a March day drops March
    assert "2020-03" not in et.worst_spy_months(spy, {"trend": gap}, cal, pd.Timestamp("2020-01-15"))["worst"]
