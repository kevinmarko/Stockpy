"""Paper lab L14 (sector-adjusted reversal vs the raw loser rule): pool, score, books and coverage.

``validation/lab_sector_reversal.py``. Synthetic frames only: no network, no real bars.
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from validation import lab_books as lb
from validation import lab_price_books as pb
from validation import lab_sector_reversal as sr
from validation.lab_sector_reversal import L14Params

#: A small book, so known answers fit on a few names.
SMALL = L14Params(frac=0.20, min_names=2)


class FlatCost:
    def calculate_cost(self, side, shares, price, **_):
        return {"total_bps": 2.0}


def _week_panel(moves, start="2020-01-01", end="2020-03-20", signal="2020-02-07"):
    """Flat at 100 except that each name ends the 5 sessions to ``signal`` up or
    down ``moves[name]`` (and stays there), so its 5-session return is exactly that."""
    cal = pd.bdate_range(start, end)
    close = pd.DataFrame(100.0, index=cal, columns=list(moves))
    s = pd.Timestamp(signal)
    for name, move in moves.items():
        close.loc[s:, name] = 100.0 * (1.0 + move)
    return close, s, cal[cal.get_loc(s) + 1]


def _universe(names, day="2020-01-31"):
    return {pd.Timestamp(day): tuple(names)}


def _log_row(out, day):
    return next(r for r in out["log"] if r["signal_day"] == day)


# Tech fell as a whole (mean -10%); Energy rose (mean +4%).
MOVES = {
    "T1": -0.12, "T2": -0.11, "T3": -0.10, "T4": -0.09, "T5": -0.08,
    "E1": -0.02, "E2": 0.04, "E3": 0.05, "E4": 0.06, "E5": 0.07,
}
SECTORS = {n: ("Technology" if n.startswith("T") else "Energy") for n in MOVES}


def test_known_answer_raw_picks_the_bad_sector_and_adjusted_picks_within_sectors():
    close, s, f = _week_panel(MOVES)
    out = sr.l14_schedules(close, _universe(MOVES), SECTORS, SMALL)
    # raw: the two biggest falls are T1 (-12%) and T2 (-11%).
    assert out["raw_losers"][f] == {"T1": 0.5, "T2": 0.5}
    # adjusted: E1 is -2% - 4% = -6%; T1 is -12% + 10% = -2%; the rest are higher.
    assert out["sector_losers"][f] == {"E1": 0.5, "T1": 0.5}
    row = _log_row(out, "2020-02-07")
    assert row == {
        "signal_day": "2020-02-07", "universe": 10, "pool": 10, "ranked": 10,
        "held_sector_losers": 2, "largest_sector_share_sector_losers": 0.5,
        "held_raw_losers": 2, "largest_sector_share_raw_losers": 1.0,
    }


def test_unlabelled_and_missing_close_names_are_in_neither_arm_nor_the_peer_mean():
    moves = dict(MOVES, NOLAB=-0.50, BLANK=-0.50, GAP=-0.50, OUT=-0.50)
    close, s, f = _week_panel(moves)
    cal = close.index
    close.loc[cal[cal.get_loc(s) - 3], "GAP"] = np.nan  # one of the 6 closes is missing
    sectors = dict(SECTORS, BLANK="  ", GAP="Technology", OUT="Technology")  # NOLAB is absent
    members = [n for n in moves if n != "OUT"] + ["NOBARS"]
    sectors["NOBARS"] = "Technology"
    out = sr.l14_schedules(close, _universe(members), sectors, SMALL)
    assert out["raw_losers"][f] == {"T1": 0.5, "T2": 0.5}
    assert out["sector_losers"][f] == {"E1": 0.5, "T1": 0.5}  # GAP and OUT did not move Tech's mean
    row = _log_row(out, "2020-02-07")
    assert (row["universe"], row["pool"], row["ranked"]) == (14, 10, 10)


def test_thin_sectors_are_pooled_and_share_one_mean():
    moves = dict(MOVES, U1=-0.30, U2=-0.02, U3=0.0, M1=0.01, M2=0.01)
    sectors = dict(SECTORS, U1="Utilities", U2="Utilities", U3="Utilities", M1="Materials", M2="Materials")
    close, s, f = _week_panel(moves)
    out = sr.l14_schedules(close, _universe(moves), sectors, L14Params(frac=0.01, min_names=1))
    # pooled mean -6%: U1 is -24% relative, far below every other name.
    assert out["sector_losers"][f] == {"U1": 1.0}
    assert _log_row(out, "2020-02-07")["ranked"] == 15


def test_a_thin_pool_under_five_names_is_ranked_by_neither_arm():
    moves = dict(MOVES, U1=-0.40, U2=-0.35, M1=-0.30, M2=-0.25)  # 4 thin names, the worst falls
    sectors = dict(SECTORS, U1="Utilities", U2="Utilities", M1="Materials", M2="Materials")
    close, s, f = _week_panel(moves)
    out = sr.l14_schedules(close, _universe(moves), sectors, SMALL)
    assert out["raw_losers"][f] == {"T1": 0.5, "T2": 0.5}
    assert out["sector_losers"][f] == {"E1": 0.5, "T1": 0.5}
    row = _log_row(out, "2020-02-07")
    assert (row["pool"], row["ranked"]) == (14, 10)


def test_peer_groups_are_recomputed_from_each_weeks_pool():
    moves = dict(MOVES, U1=-0.40, U2=-0.35, U3=-0.30, U4=-0.25, U5=-0.20)
    sectors = dict(SECTORS, **{f"U{i}": "Utilities" for i in range(1, 6)})
    close, s, f = _week_panel(moves)
    cal = close.index
    close.loc[cal[cal.get_loc(s) - 2], "U5"] = np.nan  # Utilities has 4 names this week only
    out = sr.l14_schedules(close, _universe(moves), sectors, SMALL)
    assert _log_row(out, "2020-02-07")["ranked"] == 10
    assert _log_row(out, "2020-02-21")["ranked"] == 15


def test_ties_break_by_symbol_in_both_arms():
    moves = {f"T{i}": -0.05 for i in (5, 3, 1, 4, 2)}
    close, s, f = _week_panel(moves)
    out = sr.l14_schedules(close, _universe(moves), {n: "Technology" for n in moves}, SMALL)
    assert sorted(out["raw_losers"][f]) == ["T1", "T2"]
    assert sorted(out["sector_losers"][f]) == ["T1", "T2"]


def test_holiday_week_signals_on_its_last_session_and_fills_on_the_next():
    cal = pd.bdate_range("2020-06-01", "2020-07-17").drop(pd.Timestamp("2020-07-03"))
    close = pd.DataFrame(100.0, index=cal, columns=list(MOVES))
    for name, move in MOVES.items():
        close.loc["2020-07-02":, name] = 100.0 * (1.0 + move)
    out = sr.l14_schedules(close, _universe(MOVES, "2020-06-30"), SECTORS, SMALL)
    assert "2020-07-02" in [r["signal_day"] for r in out["log"]]
    assert out["raw_losers"][pd.Timestamp("2020-07-06")] == {"T1": 0.5, "T2": 0.5}


def _random_panel(n_days=420, per_sector=24, seed=3, start="2006-01-02"):
    rng = np.random.default_rng(seed)
    cal = pd.bdate_range(start, periods=n_days)
    sectors = {f"{sec}{i:02d}": sec for sec in ("A", "B", "C") for i in range(per_sector)}
    shock = {sec: rng.normal(0, 0.012, n_days) for sec in ("A", "B", "C")}
    cols = {n: 40 * np.exp(np.cumsum(shock[sec] + rng.normal(0.0002, 0.015, n_days)))
            for n, sec in sectors.items()}
    return pd.DataFrame(cols, index=cal), sectors


def _monthly_universe(close, first=40):
    cal = pd.DatetimeIndex(close.index)
    return {s: tuple(close.columns) for s in lb.month_end_signal_days(cal, start=cal[first])}


def test_the_fifty_name_floor():
    close, sectors = _random_panel()
    out = sr.l14_schedules(close, _monthly_universe(close), sectors)
    assert {r["held_sector_losers"] for r in out["log"]} == {50}
    assert {r["held_raw_losers"] for r in out["log"]} == {50}
    assert {r["ranked"] for r in out["log"]} == {72}


def test_both_arms_pick_from_one_pool():
    close, sectors = _random_panel()
    universe = _monthly_universe(close)
    everyone = sr.l14_schedules(close, universe, sectors, L14Params(frac=1.0))
    assert everyone["sector_losers"] == everyone["raw_losers"]
    normal = sr.l14_schedules(close, universe, sectors, L14Params(frac=0.1, min_names=5))
    assert normal["sector_losers"] != normal["raw_losers"]


def test_one_sector_makes_the_two_arms_identical():
    close, sectors = _random_panel()
    out = sr.l14_schedules(close, _monthly_universe(close), {n: "A" for n in sectors},
                           L14Params(min_names=5))
    assert out["sector_losers"] == out["raw_losers"]
    assert all(out["sector_losers"].values())


def _past_is_unchanged(close, universe, sectors, params, cut):
    """Mutate every bar and every universe after ``cut``; compare the schedules
    of every signal day up to ``cut``."""
    cal = pd.DatetimeIndex(close.index)
    rng = np.random.default_rng(99)
    later = close.copy()
    mask = later.index > cut
    later.loc[mask] = rng.uniform(1.0, 500.0, (int(mask.sum()), later.shape[1]))
    later.iloc[np.flatnonzero(mask)[::3], ::4] = np.nan
    new_universe = {d: (names if d <= cut else tuple(names[::2])) for d, names in universe.items()}
    new_universe[cal[cal.get_loc(cut) + 1]] = tuple(close.columns[:7])
    a = sr.l14_schedules(close, universe, sectors, params)
    b = sr.l14_schedules(later, new_universe, sectors, params)
    fill = cal[cal.get_loc(cut) + 1]
    for arm in sr.ARMS:
        past_a = {d: w for d, w in a[arm].items() if d <= fill}
        past_b = {d: w for d, w in b[arm].items() if d <= fill}
        if past_a != past_b:
            return False
    day = cut.strftime("%Y-%m-%d")
    return [r for r in a["log"] if r["signal_day"] <= day] == [r for r in b["log"] if r["signal_day"] <= day]


def _a_late_signal_day(close):
    return pb.week_end_signal_days(pd.DatetimeIndex(close.index))[-10]


def test_nothing_after_the_signal_day_changes_the_schedules():
    close, sectors = _random_panel()
    universe = _monthly_universe(close)
    assert _past_is_unchanged(close, universe, sectors, L14Params(min_names=5), _a_late_signal_day(close))


def test_the_perturbation_check_catches_a_leaky_score(monkeypatch):
    close, sectors = _random_panel()
    universe = _monthly_universe(close)
    honest = sr.short_term_return
    with monkeypatch.context() as m:
        m.setattr(sr, "short_term_return", lambda c, window: honest(c, window).shift(-1))
        assert not _past_is_unchanged(close, universe, sectors, L14Params(min_names=5), _a_late_signal_day(close))


def test_books_are_net_of_costs_and_compare_from_the_later_first_fill():
    close, sectors = _random_panel()
    universe = _monthly_universe(close)
    built = sr.build_l14_books(close, universe, sectors, FlatCost(), params=L14Params(min_names=5))
    books = built["books"]
    assert set(books) == {"sector_losers", "raw_losers", "equal_weight", "control"}
    assert set(built["schedules"]) == set(sr.ARMS)
    cal = close.index
    later = max(books[a].start for a in sr.ARMS)
    assert built["comparison_start"] == cal[cal.get_loc(later) + 1]
    assert built["comparison_start"] > min(built["schedules"]["raw_losers"])
    for arm in sr.ARMS:
        r = books[arm].returns.loc[built["comparison_start"]:]
        assert r.notna().all()
        assert books[arm].costs.sum() > 0


def test_a_late_first_pool_moves_the_start_and_drops_leading_empty_fills():
    close, sectors = _random_panel()
    universe = _monthly_universe(close)
    dates = sorted(universe)
    for d in dates[:3]:
        universe[d] = ("A00", "A01")  # two names: a thin pool, nothing ranked
    built = sr.build_l14_books(close, universe, sectors, FlatCost(), params=L14Params(min_names=5))
    first_full = min(f for f, w in built["schedules"]["raw_losers"].items() if w)
    assert first_full > dates[3]
    assert built["books"]["raw_losers"].start == first_full
    assert built["comparison_start"] > first_full


def _numbers(value, path=()):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _numbers(v, path + (str(k),))
    elif isinstance(value, list):
        for v in value:
            yield from _numbers(v, path)
    else:
        yield path, value


def test_coverage_reports_counts_and_shares_and_no_return():
    close, sectors = _random_panel()
    cov = sr.l14_coverage(close, _monthly_universe(close), sectors, L14Params(min_names=5))
    json.dumps(cov)
    assert set(cov) == {"signals", "years", "name_turnover", "mean_largest_sector_share", "stop", "params"}
    assert set(cov["signals"][0]) == {
        "signal_day", "universe", "pool", "ranked", "held_sector_losers", "held_raw_losers",
        "largest_sector_share_sector_losers", "largest_sector_share_raw_losers"}
    assert set(cov["years"][0]) == {
        "year", "weeks", "weeks_in_year", "full", "median_pool", "median_ranked", "qualifies"}
    for path, _ in _numbers(cov):
        assert not any(word in part for part in path for word in ("return", "price", "close", "nav"))
    assert 0 < cov["mean_largest_sector_share"]["sector_losers"] <= 1
    assert 0 < cov["name_turnover"]["sector_losers"]["mean_name_turnover_per_fill"] <= 1


def _years_panel(first_year, last_year, n_names):
    cal = pd.bdate_range(f"{first_year - 1}-11-01", f"{last_year + 1}-02-28")
    names = [f"N{i:03d}" for i in range(n_names)]
    close = pd.DataFrame(100.0, index=cal, columns=names)
    universe = {pd.Timestamp(f"{first_year - 1}-11-30"): tuple(names)}
    return close, universe, {n: "Technology" for n in names}


@pytest.mark.parametrize("years,n_names,stop", [(10, 250, False), (9, 250, True), (10, 249, True)])
def test_stop_on_both_sides_of_its_limit(years, n_names, stop):
    close, universe, sectors = _years_panel(2007, 2006 + years, n_names)
    out = sr.l14_coverage(close, universe, sectors)
    full = [y["year"] for y in out["years"] if y["full"]]
    assert full == list(range(2007, 2007 + years))  # the partial first and last years are not full
    assert out["stop"]["full_years"] == years
    assert out["stop"]["qualifying_years"] == (years if n_names >= 250 else 0)
    assert out["stop"]["stop"] is stop


def test_a_year_with_a_missing_week_is_not_full_and_53_week_years_need_all_53():
    close, universe, sectors = _years_panel(2009, 2010, 6)  # 2010 has 53 Fridays
    close = close.drop(close.loc["2009-06-08":"2009-06-12"].index)
    years = {y["year"]: y for y in sr.l14_coverage(close, universe, sectors)["years"]}
    assert years[2009]["full"] is False and years[2009]["weeks"] == years[2009]["weeks_in_year"] - 1
    assert years[2010]["full"] is True and years[2010]["weeks_in_year"] == 53


@pytest.mark.parametrize("closes,universe,sectors", [
    (pd.DataFrame(), {}, {}),
    (pd.DataFrame(), {pd.Timestamp("2020-01-31"): ("A",)}, {"A": "Technology"}),
    (pd.DataFrame(100.0, index=pd.bdate_range("2020-01-01", "2020-03-31"), columns=["A"]), {}, {}),
    (pd.DataFrame(100.0, index=pd.bdate_range("2020-01-01", "2020-03-31"), columns=["A"]),
     {pd.Timestamp("2020-01-31"): ()}, {}),
    (pd.DataFrame(100.0, index=pd.bdate_range("2020-01-01", "2020-03-31"), columns=["A"]),
     {pd.Timestamp("2020-01-31"): ("A",)}, {}),
])
def test_empty_inputs_never_raise(closes, universe, sectors):
    built = sr.build_l14_books(closes, universe, sectors, FlatCost())
    assert built["comparison_start"] is None
    assert all(not w for arm in sr.ARMS for w in built["schedules"][arm].values())
    cov = sr.l14_coverage(closes, universe, sectors)
    assert cov["stop"]["stop"] is True
    assert cov["mean_largest_sector_share"] == {"sector_losers": None, "raw_losers": None}
