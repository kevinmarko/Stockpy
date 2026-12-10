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
    assert set(sch["trend"]) == set(sch["sixty_forty"]) == set(sch["sixty_forty_raw"])  # same fill days
    for f, w in sch["sixty_forty_raw"].items():
        assert w == {"SPY": 0.6, "IEF": 0.4}
    for f, w in sch["sixty_forty"].items():                        # the risk-matched control
        assert sum(w.values()) == pytest.approx(1.0) and set(w) <= {"SPY", "IEF", "BIL"}
        assert w["SPY"] / w["IEF"] == pytest.approx(1.5) and w["SPY"] <= 0.6 + 1e-12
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


# --- second 2026-11-30 note: the risk-matched control (decision 2) -----------

def _book_vol_by_hand(close, weights, day, window=60):
    """Independent: sample sd (ddof 1) of the last ``window`` daily log returns
    of the book rebalanced daily to ``weights``."""
    pos = close.index.get_loc(day)
    syms = [s for s, w in weights.items() if w != 0]
    c = close[syms].iloc[pos - window:pos + 1].to_numpy()
    r = c[1:] / c[:-1] - 1.0
    port = r @ np.array([weights[s] for s in syms])
    return float(np.std(np.log1p(port), ddof=1))


def test_book_log_vol_is_the_sample_sd_of_exactly_60_log_returns():
    cal, close = _panel(400, seed=2)
    day = cal[300]
    w = {"SPY": 0.6, "IEF": 0.4}
    assert et.book_log_vol(close, w, day) == pytest.approx(_book_vol_by_hand(close, w, day), rel=1e-12)
    assert np.isfinite(et.book_log_vol(close, w, cal[60]))      # 61 closes = 60 returns: enough
    assert np.isnan(et.book_log_vol(close, w, cal[59]))         # 59 returns: never filled in
    gap = close.copy()
    gap.loc[cal[280], "IEF"] = np.nan                            # one missing close in the window
    assert np.isnan(et.book_log_vol(gap, w, day))
    assert np.isfinite(et.book_log_vol(gap, {"SPY": 1.0}, day))  # a zero-weight name is not needed


def test_risk_matched_control_known_answer():
    cal, close = _panel(400, seed=2)
    day = cal[300]
    trend = {"BIL": 0.7, "IEF": 0.3}                             # a calm trend book
    out = et.risk_matched_control(close, trend, day)
    tv = _book_vol_by_hand(close, trend, day)
    cv = _book_vol_by_hand(close, {"SPY": 0.6, "IEF": 0.4}, day)
    k = min(1.0, tv / cv)
    assert 0 < k < 1 and out["scale"] == pytest.approx(k, rel=1e-12)
    assert out["weights"] == pytest.approx({"SPY": 0.6 * k, "IEF": 0.4 * k, "BIL": 1 - k})
    assert out["trend_vol"] == pytest.approx(tv) and out["sixty_forty_vol"] == pytest.approx(cv)


def test_the_control_is_never_levered_above_100_percent_60_40():
    cal, close = _panel(400, seed=2)
    day = cal[300]
    out = et.risk_matched_control(close, {"EEM": 0.5, "DBC": 0.5}, day)   # a wilder trend book
    assert out["trend_vol"] > out["sixty_forty_vol"]
    assert out["scale"] == 1.0 and out["weights"] == {"SPY": 0.6, "IEF": 0.4}


def test_an_unmeasurable_risk_match_holds_every_book_and_counts_short():
    cal, close = _panel(700, seed=4)
    sch0 = et.l4_schedules(close)
    s = pd.Timestamp(sch0["log"][4]["signal_day"])
    bad = close.copy()
    bad.loc[cal[cal.get_loc(s) - 10], "IEF"] = np.nan            # 60/40's window is not whole on s
    sch = et.l4_schedules(bad)
    row = next(r for r in sch["log"] if r["signal_day"] == s.strftime("%Y-%m-%d"))
    f = pd.Timestamp(row["fill_day"])
    assert row["traded"] is False and "risk match" in row["reason"]
    assert f not in sch["trend"] and f not in sch["sixty_forty"] and f not in sch["sixty_forty_raw"]
    assert sch["short_rebalances"] >= 1


def _control_weights_ignore_prices_after(close, s):
    """Mutate every price strictly after signal day ``s`` (the fill day's
    included): the control's weights for every fill up to the one after ``s``
    must be bit-identical."""
    rng = np.random.default_rng(13)
    shocked = close.copy()
    mask = shocked.index > s
    shocked.loc[mask] *= rng.uniform(0.3, 3.0, size=shocked.loc[mask].shape)
    a, b = et.l4_schedules(close), et.l4_schedules(shocked)
    f = close.index[close.index.get_loc(s) + 1]
    for key in ("sixty_forty", "trend"):
        if {d: w for d, w in a[key].items() if d <= f} != {d: w for d, w in b[key].items() if d <= f}:
            return False
    return True


def test_the_control_weights_never_see_a_price_after_the_signal_day():
    cal, close = _panel(800, seed=8)
    signals = [pd.Timestamp(r["signal_day"]) for r in et.l4_schedules(close)["log"]]
    for s in (signals[1], signals[len(signals) // 2], signals[-2]):
        assert _control_weights_ignore_prices_after(close, s)


def test_the_control_lookahead_check_catches_a_planted_peek(monkeypatch):
    cal, close = _panel(800, seed=8)
    orig = et.book_log_vol
    # The volatility read one session late: it sees the fill day's close.
    monkeypatch.setattr(et, "book_log_vol",
                        lambda c, w, day, window=60: orig(c, w, c.index[c.index.get_loc(day) + 1], window))
    signals = [pd.Timestamp(r["signal_day"]) for r in et.l4_schedules(close)["log"]]
    assert not all(_control_weights_ignore_prices_after(close, s) for s in (signals[1], signals[5]))


# --- second 2026-11-30 note: guard B's random in/out rules (decision 1) -------

def test_random_rule_seeds_are_fixed_by_rule_index_and_sleeve_id():
    import hashlib

    want = int.from_bytes(hashlib.sha256(b"lab/l4_etf_trend/trend|l4 random in/out rule|7").digest()[:8], "big")
    assert et.random_rule_seed(7) == want
    assert et.random_rule_seed(7, "lab/x/y") != want and et.random_rule_seed(8) != want
    assert et.RANDOM_RULES_N == 20 and et.TREND_SLEEVE_ID == "lab/l4_etf_trend/trend"


def _random_rules_reference(close, n_rules=et.RANDOM_RULES_N, sleeve_id=et.TREND_SLEEVE_ID):
    """The pre-br022 formula (slots recomputed per rule and day), kept as the reference."""
    params = et.L4Params()
    sch = et.l4_schedules(close, params)
    _tr, vol = et.l4_inputs(close, params)
    share = et.in_shares(sch["log"], params)
    traded = [r for r in sch["log"] if r.get("traded")]
    rules = {}
    for k in range(1, n_rules + 1):
        rng = np.random.default_rng(et.random_rule_seed(k, sleeve_id))
        sched = {}
        for r in traded:
            u = rng.random(len(params.risk_etfs))
            s = pd.Timestamp(r["signal_day"])
            slots = et.inverse_vol_slots(pd.Series(
                {sym: float(vol.loc[s, sym]) for sym in params.risk_etfs if sym not in r["missing"]},
                dtype=float))
            w = {}
            for j, sym in enumerate(params.risk_etfs):
                if sym not in slots:
                    continue
                p = share.get(sym)
                key = sym if (p is not None and float(u[j]) < float(p)) else params.cash_etf
                w[key] = w.get(key, 0.0) + slots[sym]
            sched[pd.Timestamp(r["fill_day"])] = w
        rules[f"R{k:02d}"] = sched
    return rules


@pytest.mark.parametrize("seed", [9, 3, 17])
def test_br022_slots_computed_once_per_day_leave_every_rule_bit_identical(seed):
    # Batch review 16 br022: the per-day inverse-vol slots moved out of the per-rule loop.
    # Same seeds, same draw order: every rule's schedule must equal the old formula exactly.
    _cal, close = _panel(800, seed=seed)
    assert et.random_rule_schedules(close)["rules"] == _random_rules_reference(close)


def test_random_rules_use_trends_slots_and_fill_days_and_only_draw_in_or_out():
    cal, close = _panel(800, seed=9)
    sch = et.l4_schedules(close)
    rr = et.random_rule_schedules(close)
    again = et.random_rule_schedules(close)
    assert list(rr["rules"]) == [f"R{k:02d}" for k in range(1, 21)]
    assert rr["rules"] == again["rules"]                                    # deterministic
    tr, vol = et.l4_inputs(close)
    for rid, sched in rr["rules"].items():
        assert set(sched) == set(sch["trend"])                             # trend's fill days exactly
        for row in sch["log"]:
            f, s = pd.Timestamp(row["fill_day"]), pd.Timestamp(row["signal_day"])
            slots = et.inverse_vol_slots(vol.loc[s, [x for x in et.RISK_ETFS if x not in row["missing"]]])
            w = sched[f]
            assert sum(w.values()) == pytest.approx(1.0)
            for sym in et.RISK_ETFS:
                if sym in w:
                    assert w[sym] == pytest.approx(slots[sym])               # the same slot weight
            out_slots = sum(slots[x] for x in slots if x not in w)
            assert w.get("BIL", 0.0) == pytest.approx(out_slots)
    assert len({tuple(sorted(s[min(s)].items())) for s in rr["rules"].values()}) > 1   # they differ


def test_random_rules_match_trends_exposure_on_average():
    cal, close = _panel(3000, seed=10)
    sch = et.l4_schedules(close)
    rr = et.random_rule_schedules(close)
    share = et.in_shares(sch["log"])
    n = len(sch["trend"])
    for sym in et.RISK_ETFS:
        held = np.mean([sum(1 for w in s.values() if sym in w) / n for s in rr["rules"].values()])
        assert held == pytest.approx(share[sym], abs=0.05), sym
        trend_held = sum(1 for w in sch["trend"].values() if sym in w) / n
        assert trend_held == pytest.approx(share[sym])


def _flat_book(name, idx, mean):
    r = pd.Series(mean, index=idx)
    zero = pd.Series(0.0, index=idx)
    return lb.BookResult(name, r, r, zero, pd.Series(1.0, index=idx), zero)


def test_random_rule_guard_is_l9s_bar_strictly_above_the_90th_percentile():
    idx = pd.bdate_range("2020-01-01", periods=300)
    noise = np.random.default_rng(0).normal(0, 1e-4, len(idx))
    ctl = _flat_book("c", idx, 0.0)
    rules = {}
    for k in range(1, 21):
        r = pd.Series(k * 1e-5 + noise, index=idx)
        rules[f"R{k:02d}"] = lb.BookResult(f"R{k:02d}", r, r, r * 0, r * 0 + 1, r * 0)
    e = {rid: float(b.returns.mean() * 252) for rid, b in rules.items()}
    p90 = float(np.percentile(list(e.values()), 90))
    # The 90th percentile of 20 lies a tenth of the way from the 18th to the 19th
    # smallest: beating 18 is necessary, not sufficient (L9's bar, kept exactly).
    below_bar = pd.Series(18.05e-5 + noise, index=idx)              # above R18, below the 90th percentile
    above_bar = pd.Series(18.5e-5 + noise, index=idx)               # above it, still only 18 beaten
    g_below = et.random_rule_guard(lb.BookResult("t", below_bar, below_bar, below_bar * 0, below_bar * 0 + 1, below_bar * 0),
                               ctl, rules, None)
    g_above = et.random_rule_guard(lb.BookResult("t", above_bar, above_bar, above_bar * 0, above_bar * 0 + 1, above_bar * 0),
                               ctl, rules, None)
    assert g_below["lottery_p90"] == pytest.approx(p90) and g_below["n_beaten"] == 18 and g_below["passes"] is False
    assert g_above["n_beaten"] == 18 and g_above["passes"] is True and g_above["measurable"] is True
    short = dict(list(rules.items())[:19])
    assert et.random_rule_guard(rules["R20"], ctl, short, None)["passes"] is False   # fails closed


# --- second 2026-11-30 note: survivorship (review finding lr014) -------------

def test_the_survivorship_disclosure_never_claims_the_bias_cancels():
    note = et.SURVIVORSHIP_NOTE
    assert "mostly cancels" not in note and "does NOT cancel" in note
    for sym in ("EFA", "EEM", "TLT", "TIP", "GLD", "DBC", "VNQ"):
        assert sym in note
    assert "toward the treatment" in note


# --- review finding lr003: the ETF volatility's registered definition --------

def test_l4_volatility_is_the_registered_sample_sd_of_60_log_returns():
    cal, close = _panel(400, seed=2)
    tr, vol = et.l4_inputs(close)
    s = 300
    for sym in ("EEM", "TLT"):
        want = np.std(np.diff(np.log(close[sym].iloc[s - 60:s + 1].to_numpy())), ddof=1)
        assert vol.iloc[s][sym] == pytest.approx(want, rel=1e-12)
    assert np.isnan(vol.iloc[59]["EEM"]) and np.isfinite(vol.iloc[60]["EEM"])   # exactly 60 returns


# --- review finding lr041: a complete final month counts ---------------------

def test_worst_spy_months_counts_a_final_month_that_ends_on_its_last_session():
    cal = pd.bdate_range("2020-01-01", "2020-12-31")
    spy = pd.Series(0.0, index=cal)
    spy.loc[cal[cal.month == 12][0]] = -0.5                      # December is the worst month
    arm = spy * 0.5
    old = et.worst_spy_months(spy, {"trend": arm}, cal, None)
    new = et.worst_spy_months(spy, {"trend": arm}, cal, None, last_month_complete=True)
    assert old["months"] == 11 and "2020-12" not in old["worst"]
    assert new["months"] == 12 and new["worst"] == ["2020-12"]
