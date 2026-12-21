"""Tests for validation/lab_lottery.py: paper lab L9, the random-strategy
lottery (docs/experiments/l9_random_lottery.md). Synthetic bars only."""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from execution.cost_model import TieredCostModel
from validation import lab_books as lb
from validation import lab_lottery as ll

STUDY_FILE = Path(__file__).resolve().parent.parent / "docs" / "experiments" / "l9_random_lottery.md"

# A literal copy of the study file's table (registered 2026-11-25). The doc
# wins: if the generator ever disagrees, the generator is wrong.
REGISTERED = [
    ("R01", "dollar_volume", 252, +1, 5, 50),
    ("R02", "volatility", 21, +1, 5, 50),
    ("R03", "dollar_volume", 126, +1, 5, 25),
    ("R04", "trend_gap", 126, -1, 21, 50),
    ("R05", "dollar_volume", 21, -1, 21, 50),
    ("R06", "dollar_volume", 21, +1, 21, 100),
    ("R07", "max_daily_return", 5, +1, 63, 25),
    ("R08", "trend_gap", 5, -1, 21, 25),
    ("R09", "return", 252, +1, 5, 50),
    ("R10", "dollar_volume", 252, -1, 5, 25),
    ("R11", "return", 21, -1, 63, 25),
    ("R12", "volatility", 21, -1, 21, 100),
    ("R13", "volatility", 252, -1, 63, 100),
    ("R14", "trend_gap", 126, -1, 63, 50),
    ("R15", "return", 21, +1, 5, 100),
    ("R16", "high_proximity", 126, +1, 5, 100),
    ("R17", "volatility", 126, -1, 5, 25),
    ("R18", "high_proximity", 63, -1, 63, 50),
    ("R19", "dollar_volume", 126, +1, 21, 25),
    ("R20", "trend_gap", 63, -1, 21, 25),
]


def _drawn():
    return [(s.id, s.factor, s.lookback, s.direction, s.hold, s.top_n) for s in ll.draw_strategies()]


def _doc_table():
    """The 20 rows parsed out of the study file itself."""
    rows = []
    pat = re.compile(r"^\|\s*(R\d\d)\s*\|\s*(\w+)\s*\|\s*(\d+)\s*\|\s*([+\-−])\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*$")
    for line in STUDY_FILE.read_text(encoding="utf-8").splitlines():
        m = pat.match(line.strip())
        if m:
            sid, factor, lookback, sign, hold, top_n = m.groups()
            rows.append((sid, factor, int(lookback), +1 if sign == "+" else -1, int(hold), int(top_n)))
    return rows


# --- the generator, pinned -------------------------------------------------

def test_generator_reproduces_the_registered_table_literal_copy():
    assert _drawn() == REGISTERED


def test_generator_reproduces_the_table_parsed_from_the_study_file():
    doc = _doc_table()
    assert len(doc) == 20, "the study file's table should have exactly 20 rows"
    assert doc == REGISTERED  # the literal copy has not drifted from the doc
    assert _drawn() == doc


def test_generator_rules():
    out = ll.draw_strategies()
    assert len(out) == ll.N_STRATEGIES == 20
    assert len({s.as_tuple() for s in out}) == 20  # repeats were skipped
    assert ll.draw_strategies() == out  # deterministic
    # Skipping repeats: exhausting the 540-tuple grammar returns every tuple once.
    full = ll.draw_strategies(seed=7, n=540)
    assert len({s.as_tuple() for s in full}) == 540
    assert ll.draw_strategies(n=0) == []
    with pytest.raises(ValueError):
        ll.draw_strategies(n=541)
    assert out[0].as_dict() == {"id": "R01", "factor": "dollar_volume", "lookback": 252, "direction": "+",
                                "hold": 5, "top_n": 50}
    assert ll.FACTOR_NAMES == ("return", "volatility", "max_daily_return", "high_proximity",
                               "trend_gap", "dollar_volume")
    assert ll.LOOKBACKS == (5, 21, 63, 126, 252) and ll.DIRECTIONS == (1, -1)
    assert ll.HOLDS == (5, 21, 63) and ll.TOP_NS == (25, 50, 100)


# --- factors on hand-built bars ---------------------------------------------

def _bars(adj, raw=None, volume=None):
    cal = pd.bdate_range("2020-01-01", periods=len(adj))
    a = pd.DataFrame({"A": adj}, index=cal, dtype=float)
    r = pd.DataFrame({"A": raw if raw is not None else adj}, index=cal, dtype=float)
    v = pd.DataFrame({"A": volume if volume is not None else [1000.0] * len(adj)}, index=cal, dtype=float)
    return ll.LotteryBars(a, r, v)


def test_return_factor_and_the_full_window_rule():
    b = _bars([10, 11, 12, 15, 18])
    f = ll.factor_return(b, 2)["A"]
    assert f.iloc[:2].isna().all()  # fewer than L+1 = 3 closes
    assert f.iloc[2] == pytest.approx(12 / 10 - 1)
    assert f.iloc[3] == pytest.approx(15 / 11 - 1)
    gap = ll.factor_return(_bars([10, 11, np.nan, 15, 18, 20]), 2)["A"]
    assert gap.iloc[2:5].isna().all() and gap.iloc[5] == pytest.approx(20 / 15 - 1)
    zero = ll.factor_return(_bars([10, 0, 12, 15]), 2)["A"]
    assert zero.iloc[2:4].isna().all()  # a non-positive close is missing, never a price
    with pytest.raises(ValueError):
        ll.factor_return(b, 0)


def test_volatility_factor_matches_numpy_and_refuses_a_flat_series():
    closes = [10, 10.5, 10.2, 11.0, 10.8, 11.3]
    f = ll.factor_volatility(_bars(closes), 3)["A"]
    lr = np.diff(np.log(closes))
    assert np.isnan(f.iloc[2])  # 3 returns need 4 closes
    assert f.iloc[3] == pytest.approx(np.std(lr[0:3], ddof=1))
    assert f.iloc[5] == pytest.approx(np.std(lr[2:5], ddof=1))
    assert ll.factor_volatility(_bars([10.0] * 6), 3)["A"].isna().all()  # degenerate, not a score
    with pytest.raises(ValueError):
        ll.factor_volatility(_bars(closes), 1)


def test_max_daily_return_factor():
    b = _bars([10, 12, 11, 11.55])
    assert ll.factor_max_daily_return(b, 3)["A"].iloc[3] == pytest.approx(0.2)
    assert ll.factor_max_daily_return(b, 2)["A"].iloc[3] == pytest.approx(0.05)
    assert np.isnan(ll.factor_max_daily_return(b, 3)["A"].iloc[2])


def test_high_proximity_and_trend_gap_use_the_last_l_closes():
    b = _bars([10, 20, 15, 12])
    # L = 2: the last two closes (15, 12); the older 20 is outside "over L".
    assert ll.factor_high_proximity(b, 2)["A"].iloc[3] == pytest.approx(12 / 15)
    assert ll.factor_high_proximity(b, 3)["A"].iloc[3] == pytest.approx(12 / 20)
    assert ll.factor_trend_gap(b, 2)["A"].iloc[3] == pytest.approx(12 / 13.5 - 1)
    assert ll.factor_trend_gap(b, 3)["A"].iloc[3] == pytest.approx(12 / np.mean([20, 15, 12]) - 1)
    assert np.isnan(ll.factor_trend_gap(b, 3)["A"].iloc[2])  # needs L+1 = 4 closes
    assert ll.factor_high_proximity(_bars([10, 11, 12, 13]), 2)["A"].iloc[3] == pytest.approx(1.0)


def test_dollar_volume_uses_as_traded_closes_and_never_fills_a_missing_volume():
    adj = [5, 5, 5, 5, 5]  # split-adjusted: far below what traded
    raw = [50, 50, 50, 25, 25]
    vol = [100, 300, 200, 0, 400]
    f = ll.factor_dollar_volume(_bars(adj, raw, vol), 3)["A"]
    # Last 3 sessions: 50*200, 25*0, 25*400 -> median 10,000; the zero is a real zero.
    assert f.iloc[4] == pytest.approx(10_000.0)
    assert f.iloc[3] == pytest.approx(np.median([50 * 300, 50 * 200, 0.0]))
    assert np.isnan(f.iloc[2])  # L+1 = 4 adjusted closes needed
    missing = ll.factor_dollar_volume(_bars(adj, raw, [100, 300, np.nan, 0, 400]), 3)["A"]
    assert missing.iloc[3:5].isna().all()  # a missing volume is missing, never 0
    no_raw = ll.factor_dollar_volume(_bars(adj, [50, 50, 50, np.nan, 25], vol), 3)["A"]
    assert no_raw.iloc[3:5].isna().all()
    gap_adj = ll.factor_dollar_volume(_bars([5, np.nan, 5, 5, 5], raw, vol), 3)["A"]
    assert gap_adj.iloc[:5].isna().all()  # the adjusted-close window rule holds for every factor


def test_every_registered_factor_is_wired():
    assert set(ll.FACTORS) == set(ll.FACTOR_NAMES)


# --- signal days, H and N ---------------------------------------------------

def test_rebalance_signal_days_anchor_and_spacing():
    cal = pd.bdate_range("2020-01-01", periods=40)
    # Universe from session 10; L = 5 is already satisfied there.
    assert ll.rebalance_signal_days(cal, cal[10], 5, 7) == list(cal[10::7])
    # L = 21 needs 22 sessions: the anchor moves to index 21.
    assert ll.rebalance_signal_days(cal, cal[10], 21, 5) == list(cal[21::5])
    assert ll.rebalance_signal_days(cal, cal[10] - pd.Timedelta(days=30), 3, 10) == list(cal[3::10])
    assert ll.rebalance_signal_days(pd.DatetimeIndex([]), cal[0], 5, 5) == []
    with pytest.raises(ValueError):
        ll.rebalance_signal_days(cal, cal[0], 5, 0)


def _growth_panel(n_days=80, n_names=8):
    """Name i grows at a constant daily rate rising with i: N07 always has
    the highest trailing return, N00 the lowest."""
    cal = pd.bdate_range("2020-01-01", periods=n_days)
    names = [f"N{i:02d}" for i in range(n_names)]
    t = np.arange(n_days)[:, None]
    rates = 0.001 * (np.arange(n_names) - 3)
    close = pd.DataFrame(20 * np.exp(t * rates), index=cal, columns=names)
    vol = pd.DataFrame(1000.0, index=cal, columns=names)
    return cal, ll.LotteryBars(close, close, vol)


def test_h_sets_the_spacing_and_n_the_book_size_with_direction():
    cal, bars = _growth_panel()
    universe = {cal[10]: tuple(bars.adj_close.columns), cal[40]: tuple(bars.adj_close.columns)}
    up = ll.LotteryStrategy("T1", "return", 5, +1, 7, 3)
    down = ll.LotteryStrategy("T2", "return", 5, -1, 7, 3)
    big = ll.LotteryStrategy("T3", "return", 5, +1, 7, 100)
    out = ll.lottery_schedules(bars, universe, [up, down, big])
    sched = out["schedules"]
    fills = sorted(sched["T1"])
    pos = {d: i for i, d in enumerate(cal)}
    assert pos[fills[0]] == 11  # signal at the anchor (index 10), filled the next session
    assert all(pos[b] - pos[a] == 7 for a, b in zip(fills, fills[1:]))  # every H sessions
    assert all(set(sched["T1"][f]) == {"N05", "N06", "N07"} for f in fills)
    assert all(set(sched["T2"][f]) == {"N00", "N01", "N02"} for f in fills)
    assert all(len(sched["T3"][f]) == 8 for f in sched["T3"])  # N above the ranked count: all ranked
    assert all(w == pytest.approx(1 / 3) for w in sched["T1"][fills[0]].values())
    assert out["log"]["T1"][0] == {"signal_day": cal[10].strftime("%Y-%m-%d"), "universe": 8,
                                   "ranked": 8, "held": 3}


def test_latest_universe_on_or_before_the_signal_is_ranked():
    cal, bars = _growth_panel()
    names = tuple(bars.adj_close.columns)
    universe = {cal[10]: names, cal[30]: names[:4]}  # N04..N07 leave at index 30
    strat = ll.LotteryStrategy("T", "return", 5, +1, 5, 2)
    sched = ll.lottery_schedules(bars, universe, [strat])["schedules"]["T"]
    pos = {d: i for i, d in enumerate(cal)}
    for f, w in sched.items():
        assert set(w) == ({"N06", "N07"} if pos[f] - 1 < 30 else {"N02", "N03"})


def test_names_without_the_full_window_are_never_held():
    cal, bars = _growth_panel()
    adj = bars.adj_close.copy()
    adj.loc[cal[:30], "N07"] = np.nan  # N07 lists late
    bars = ll.LotteryBars(adj, adj, bars.volume)
    universe = {cal[10]: tuple(adj.columns)}
    strat = ll.LotteryStrategy("T", "return", 5, +1, 5, 1)
    sched = ll.lottery_schedules(bars, universe, [strat])["schedules"]["T"]
    pos = {d: i for i, d in enumerate(cal)}
    for f, w in sched.items():
        # N07 needs closes 30..35 before its 5-session return exists.
        assert set(w) == ({"N06"} if pos[f] - 1 < 35 else {"N07"})


# --- books -------------------------------------------------------------------

def _panel(n_days=420, n_names=60, seed=0, start="2006-01-02"):
    rng = np.random.default_rng(seed)
    cal = pd.bdate_range(start, periods=n_days)
    names = [f"N{i:02d}" for i in range(n_names)]
    vol = np.linspace(0.005, 0.03, n_names)
    r = rng.normal(0.0002, vol, (n_days, n_names))
    close = pd.DataFrame(30 * np.exp(np.cumsum(r, axis=0)), index=cal, columns=names)
    volume = pd.DataFrame(rng.integers(10_000, 2_000_000, (n_days, n_names)).astype(float),
                          index=cal, columns=names)
    return cal, ll.LotteryBars(close, close * 1.0, volume)


def _monthly_universe(cal, bars, first=60):
    return {s: tuple(bars.adj_close.columns) for s in lb.month_end_signal_days(cal, start=cal[first])}


def test_registered_books_against_the_equal_weight_control():
    cal, bars = _panel()
    universe = _monthly_universe(cal, bars)
    built = ll.build_lottery_books(bars, universe, TieredCostModel())
    books = built["books"]
    assert set(books) == {f"R{i:02d}" for i in range(1, 21)} | {"equal_weight"}
    assert built["control_sleeve_id"] == "lab/control/equal_weight"
    latest = max(b.start for b in books.values())
    idx = books["equal_weight"].returns.index
    assert built["common_start"] == idx[idx > latest][0]  # the session after: every arm invested
    ew = books["equal_weight"]
    assert all(len(v) == 60 for v in ew.holdings.values())
    for s in built["strategies"]:
        b = books[s.id]
        assert b.start is not None
        # Whole book replaced each fill: min(N, ranked) names, equal weight.
        assert all(len(v) == min(s.top_n, 60) for v in b.holdings.values())
        assert (b.costs.loc[b.turnover.index] > 0).all()
        r = b.returns.dropna()
        assert (r <= b.gross_returns.loc[r.index] + 1e-15).all()
    pos = {d: i for i, d in enumerate(cal)}
    r13 = sorted(books["R13"].holdings)  # L = 252, H = 63
    assert pos[r13[0]] == 253 and all(pos[b] - pos[a] == 63 for a, b in zip(r13, r13[1:]))


def test_build_needs_no_universe_to_fail_softly():
    cal, bars = _panel(120, 10)
    built = ll.build_lottery_books(bars, {}, TieredCostModel(), strategies=ll.draw_strategies()[:2])
    assert built["common_start"] is None
    assert all(b.returns.empty for b in built["books"].values())


# --- the null distribution ---------------------------------------------------

def _book(name, returns, fills=()):
    idx = returns.index
    turnover = pd.Series({pd.Timestamp(f): 1.0 for f in fills}, dtype=float)
    return lb.BookResult(name=name, returns=returns, gross_returns=returns,
                         costs=pd.Series(0.001, index=idx), exposure=pd.Series(1.0, index=idx),
                         turnover=turnover)


def test_lottery_distribution_median_p90_and_gate_count():
    idx = pd.bdate_range("2020-01-01", periods=300)
    rng = np.random.default_rng(3)
    control = _book("equal_weight", pd.Series(rng.normal(0.0003, 0.01, 300), index=idx))
    books = {}
    for i in range(20):
        r = control.returns + 0.0001 * (i - 10) + rng.normal(0, 0.002, 300)
        books[f"R{i + 1:02d}"] = _book(f"R{i + 1:02d}", r, fills=[idx[0], idx[100]])
    books["R20"] = _book("R20", pd.Series(np.nan, index=idx))  # nothing measurable
    gate = {sid: {"deployable": i < 3} for i, sid in enumerate(books)}
    gate["R05"] = {"deployable": False, "error": "boom"}
    d = ll.lottery_distribution(books, control, idx[0], gate=gate)
    e = d["statistics"]["e_t_mean_annualized"]
    vals = [v for v in e["values"].values() if v is not None]
    assert e["n"] == 19 and e["unavailable"] == 1 and len(vals) == 19
    assert e["values"]["R03"] == pytest.approx(float((books["R03"].returns - control.returns).mean() * 252))
    assert e["median"] == pytest.approx(np.median(vals))
    assert e["p90"] == pytest.approx(np.percentile(vals, 90))
    assert d["p90_e_t_mean_annualized"] == e["p90"]
    assert d["gate"]["passed"] == 3 and d["gate"]["did_not_run"] == 1 and d["gate"]["failed"] == 16
    assert d["strategies"]["R01"]["mean_turnover_per_fill"] == pytest.approx(1.0)
    # A sub-window: from idx[150] only; turnover counts no fill before it.
    sub = ll.lottery_distribution(books, control, idx[150], idx[249])
    assert sub["gate"] is None
    assert sub["strategies"]["R01"]["days"] == 100
    assert sub["strategies"]["R01"]["mean_turnover_per_fill"] is None
    assert sub["start"] == str(idx[150].date()) and sub["end"] == str(idx[249].date())


def test_p90_beats_at_least_18_of_20():
    vals = list(np.arange(20, dtype=float))
    p90 = float(np.percentile(vals, 90))
    assert vals[17] < p90 < vals[18]


# --- lookahead ------------------------------------------------------------------

#: One strategy per factor, short L and H so a short panel has many fills.
_PER_FACTOR = [ll.LotteryStrategy(f"F{i}", f, 21, (+1, -1)[i % 2], 5, 5) for i, f in enumerate(ll.FACTOR_NAMES)]


def _shock(bars, f, seed=11):
    rng = np.random.default_rng(seed)
    out = []
    for frame in (bars.adj_close, bars.raw_close, bars.volume):
        s = frame.copy()
        mask = s.index >= f
        s.loc[mask] *= rng.uniform(0.3, 3.0, size=s.loc[mask].shape)
        out.append(s)
    return ll.LotteryBars(*out)


def _decisions_ignore_data_from(bars, universe, f, strategies):
    """True when shocking every price and volume from fill day ``f`` on leaves
    every book's holdings for fills up to ``f`` unchanged, and every return
    before f."""
    a = ll.build_lottery_books(bars, universe, TieredCostModel(), strategies=strategies)["books"]
    b = ll.build_lottery_books(_shock(bars, f), universe, TieredCostModel(), strategies=strategies)["books"]
    for arm in a:
        ha = {d: v for d, v in a[arm].holdings.items() if d <= f}
        hb = {d: v for d, v in b[arm].holdings.items() if d <= f}
        if ha != hb:
            return False
        day_before = f - pd.Timedelta(days=1)
        if not a[arm].returns.loc[:day_before].equals(b[arm].returns.loc[:day_before]):
            return False
    return True


def test_no_factor_sees_the_fill_day_or_later():
    cal, bars = _panel(300, 60, seed=8)
    universe = _monthly_universe(cal, bars)
    for strat in _PER_FACTOR:
        fills = sorted(ll.build_lottery_books(bars, universe, TieredCostModel(),
                                              strategies=[strat])["books"][strat.id].holdings)
        for f in (fills[2], fills[len(fills) // 2]):
            assert _decisions_ignore_data_from(bars, universe, f, [strat]), strat.factor


def test_registered_strategies_never_see_the_fill_day_or_later():
    cal, bars = _panel(420, 60, seed=9)
    universe = _monthly_universe(cal, bars)
    f = sorted(ll.build_lottery_books(bars, universe, TieredCostModel())["books"]["R13"].holdings)[1]
    assert _decisions_ignore_data_from(bars, universe, f, ll.draw_strategies())


def _peeking(orig):
    def peek(bars, lookback):
        return orig(ll.LotteryBars(bars.adj_close.shift(-1), bars.raw_close.shift(-1), bars.volume.shift(-1)),
                    lookback)
    return peek


@pytest.mark.parametrize("strat", _PER_FACTOR, ids=[s.factor for s in _PER_FACTOR])
def test_the_lookahead_check_catches_a_planted_one_day_peek(monkeypatch, strat):
    """Mutation check: with a factor that reads tomorrow's bar, the same
    check must fail, so the test above is not passing vacuously."""
    cal, bars = _panel(300, 60, seed=8)
    universe = _monthly_universe(cal, bars)
    monkeypatch.setitem(ll.FACTORS, strat.factor, _peeking(ll.FACTORS[strat.factor]))
    fills = sorted(ll.build_lottery_books(bars, universe, TieredCostModel(),
                                          strategies=[strat])["books"][strat.id].holdings)
    checked = fills[2::max(1, len(fills) // 6)][:6]
    assert not all(_decisions_ignore_data_from(bars, universe, f, [strat]) for f in checked)


# --- Wave 2's 200-draw table and guard (lab_README.md, 2026-12-08 (c); registered 2026-12-17) ----

def test_the_wave2_table_is_pinned_and_l9s_is_untouched():
    import hashlib

    table = ll.draw_wave2_strategies()
    assert ll.WAVE2_SEED == 2026121601 and ll.WAVE2_N_STRATEGIES == 200 and len(table) == 200
    assert len({s.as_tuple() for s in table}) == 200
    assert [s.id for s in table[:2]] == ["R01", "R02"] and table[-1].id == "R200"
    assert table[0].as_tuple() == ("high_proximity", 21, -1, 21, 50)
    assert table[-1].as_tuple() == ("dollar_volume", 126, 1, 21, 25)
    assert hashlib.sha256(repr([s.as_tuple() for s in table]).encode()).hexdigest() == \
        "8a2276298e7c22e8b7a8df0629e7a1a9e80cf5bf2d01753f055e9c4309cd2b1e"
    # L9's registered 20-strategy table is the same call as before and is not a prefix of wave 2's.
    assert [s.as_tuple() for s in ll.draw_strategies()][0] == ("dollar_volume", 252, 1, 5, 50)
    assert ll.N_STRATEGIES == 20 and ll.SEED == 2026112509
    assert [s.as_tuple() for s in ll.draw_strategies()] != [s.as_tuple() for s in table[:20]]


def _w2_book(returns: pd.Series, name: str = "b") -> lb.BookResult:
    z = pd.Series(0.0, index=returns.index)
    return lb.BookResult(name, returns, returns, z, z + 1.0, z)


def _wave2_books(n=200, days=400, seed=0, alpha_scale=0.0001):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2015-01-02", periods=days)
    ctrl = pd.Series(rng.normal(0.0004, 0.01, days), index=idx)
    books = {}
    for i in range(n):
        r = 0.8 * ctrl + (i - n / 2) * alpha_scale / n + pd.Series(rng.normal(0, 0.003, days), index=idx)
        books[f"R{i + 1:02d}"] = _w2_book(r)
    return books, _w2_book(ctrl, "equal_weight"), idx


def test_wave2_guard_passes_only_strictly_above_the_p90_of_200_alphas():
    books, ctrl, idx = _wave2_books()
    alphas = [ll.alpha_vs_equal_weight(b, ctrl, idx[0]) for b in books.values()]
    p90 = float(np.percentile(alphas, 90))
    hi = ll.wave2_lottery_guard(p90 + 1e-6, books, ctrl, idx[0])
    assert hi["status"] == "measured" and hi["measurable"] and hi["passes"] is True
    assert hi["lottery_p90"] == pytest.approx(p90) and hi["n_measured"] == 200 and hi["seed"] == ll.WAVE2_SEED
    assert 0.89 < hi["percentile_rank"] < 0.93 and hi["metric"] == "alpha_vs_equal_weight"
    tie = ll.wave2_lottery_guard(p90, books, ctrl, idx[0])
    assert tie["measurable"] and tie["passes"] is False  # strictly above, never equal
    low = ll.wave2_lottery_guard(float(np.median(alphas)), books, ctrl, idx[0])
    assert low["passes"] is False and low["percentile_rank"] == pytest.approx(0.5, abs=0.01)


def test_wave2_guard_is_unavailable_never_a_fail_when_it_cannot_be_measured():
    books, ctrl, idx = _wave2_books()
    short = dict(list(books.items())[:199])
    for g in (ll.wave2_lottery_guard(0.5, short, ctrl, idx[0]),            # one draw short: never shrunk
              ll.wave2_lottery_guard(None, books, ctrl, idx[0]),           # no group alpha
              ll.wave2_lottery_guard(float("nan"), books, ctrl, idx[0]),
              ll.wave2_lottery_guard(0.5, {}, ctrl, idx[0])):               # no draw yet
        assert g["status"] == "unavailable" and g["measurable"] is False and g["passes"] is False
        assert g["reason"].startswith("unavailable:") and g["lottery_p90"] is None and g["percentile_rank"] is None
    assert "199 of 199" in ll.wave2_lottery_guard(0.5, short, ctrl, idx[0])["reason"]
    # A window too short for any alpha leaves every draw unmeasurable.
    assert ll.wave2_lottery_guard(0.5, books, ctrl, idx[-10])["status"] == "unavailable"


def test_wave2_guard_does_not_fill_an_unmeasurable_draw():
    books, ctrl, idx = _wave2_books()
    broken = dict(books)
    broken["R05"] = _w2_book(pd.Series(np.nan, index=idx))
    g = ll.wave2_lottery_guard(0.5, broken, ctrl, idx[0])
    assert g["status"] == "unavailable" and g["n_measured"] == 199 and g["n_strategies"] == 200
    assert ll.wave2_lottery_guard(0.5, broken, ctrl, idx[0], min_strategies=199)["status"] == "measured"


def test_wave2_guard_requires_exactly_the_registered_strategy_ids():
    books, ctrl, idx = _wave2_books()
    registered = [s.id for s in ll.draw_wave2_strategies()]
    assert sorted(books) == sorted(registered) and ll.wave2_lottery_guard(0.5, books, ctrl, idx[0])["status"] == "measured"
    wrong = {f"X{i:03d}": b for i, b in enumerate(books.values())}  # any 200 books are not the table
    g = ll.wave2_lottery_guard(0.5, wrong, ctrl, idx[0])
    assert g["status"] == "unavailable" and g["measurable"] is False and g["passes"] is False
    assert "registered table" in g["reason"] and "200 unregistered" in g["reason"]
    swapped = dict(books)
    swapped["R999"] = swapped.pop("R05")
    g = ll.wave2_lottery_guard(0.5, swapped, ctrl, idx[0])
    assert g["status"] == "unavailable" and "1 missing, 1 unregistered" in g["reason"]
