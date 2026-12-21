"""Tests for study L15 (the earnings cycle's late phase):
validation/lab_earnings_cycle.py (docs/experiments/l15_earnings_cycle.md).
Synthetic reports and bars only: no network, no real data."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from validation import lab_earnings_cycle as l15

CAL = pd.bdate_range("2019-01-01", "2021-12-31")


class FlatCost:
    def calculate_cost(self, side, shares, price):
        return {"total_bps": 5.0}


def _closes(names=("A", "B"), cal=CAL, seed=3):
    rng = np.random.default_rng(seed)
    data = {s: 100.0 * np.cumprod(1.0 + rng.normal(0, 0.01, len(cal))) for s in names}
    return pd.DataFrame(data, index=cal)


def _uni(names=("A", "B"), day="2019-01-01"):
    return {pd.Timestamp(day): list(names)}


def _ev(pairs):
    return pd.DataFrame([{"symbol": s, "event_date": pd.Timestamp(d)} for s, d in pairs],
                        columns=["symbol", "event_date"])


def _signals(cal=CAL):
    out = l15.l15_schedules(None, pd.DataFrame(index=cal), _uni())
    return [pd.Timestamp(r["signal_day"]) for r in out["log"]]


def _row(out, signal):
    return next(r for r in out["log"] if r["signal_day"] == pd.Timestamp(signal).strftime("%Y-%m-%d"))


def _held(out, arm, signal):
    return sorted(out[arm][pd.Timestamp(_row(out, signal)["fill_day"])])


SIGNAL = pd.Timestamp("2020-06-05")  # a Friday
S_POS = CAL.get_loc(SIGNAL)


def _four(symbol, last):
    """Four reports, the latest on ``last``, the others inside 400 days of SIGNAL."""
    last = pd.Timestamp(last)
    older = [SIGNAL - pd.Timedelta(days=d) for d in (350, 260, 170)]
    return [(symbol, d) for d in older] + [(symbol, last)]


def _run(events, names=("A",), floor=0, cal=CAL, **kw):
    params = l15.L15Params(floor_names=floor)
    return l15.l15_schedules(_ev(events), pd.DataFrame(index=cal), _uni(names), params, **kw)


# --- the late phase ---------------------------------------------------------------

@pytest.mark.parametrize("n,late", [(30, False), (31, True), (46, True), (47, False)])
def test_late_phase_edges(n, late):
    events = [("A", SIGNAL - pd.Timedelta(days=d)) for d in (390, 370, 350)] + [("A", CAL[S_POS - n])]
    out = _run(events)
    assert _held(out, "always_in", SIGNAL) == ["A"]
    assert _held(out, "skip_late", SIGNAL) == ([] if late else ["A"])
    assert _held(out, "left_out", SIGNAL) == (["A"] if late else [])


def test_a_report_on_the_signal_day_is_not_used():
    base = _four("A", CAL[S_POS - 40])
    out = _run(base + [("A", SIGNAL)])
    assert _held(out, "left_out", SIGNAL) == ["A"]  # n stays 40
    next_signal = SIGNAL + pd.Timedelta(days=7)
    assert _held(out, "left_out", next_signal) == []  # from the next week it is the last report
    # and it does not count towards the four
    assert _held(_run(base[1:] + [("A", SIGNAL)]), "always_in", SIGNAL) == []


def test_a_weekend_report_takes_the_session_before():
    friday = CAL[S_POS - 30]
    assert friday.dayofweek == 4
    monday = CAL[S_POS - 29]
    for date, n in ((friday + pd.Timedelta(days=1), 30), (friday + pd.Timedelta(days=2), 30), (monday, 29)):
        out = l15.l15_schedules(_ev(_four("A", date)), pd.DataFrame(index=CAL), _uni(["A"]),
                                l15.L15Params(floor_names=0, late_first=30, late_last=30))
        assert bool(_held(out, "left_out", SIGNAL)) is (n == 30)


@pytest.mark.parametrize("age,eligible", [(399, True), (400, True), (401, False)])
def test_the_400_day_lookback(age, eligible):
    events = [("A", SIGNAL - pd.Timedelta(days=d)) for d in (age, 300, 200, 100)]
    assert _held(_run(events), "always_in", SIGNAL) == (["A"] if eligible else [])


def test_three_reports_are_not_enough_and_duplicates_count_once():
    events = [("A", SIGNAL - pd.Timedelta(days=d)) for d in (300, 200, 100)]
    assert _held(_run(events), "always_in", SIGNAL) == []
    assert _held(_run(events + events), "always_in", SIGNAL) == []
    assert _held(_run(events + [("A", SIGNAL - pd.Timedelta(days=20))]), "always_in", SIGNAL) == ["A"]


def test_an_overdue_report_returns_the_name():
    out = _run(_four("A", CAL[S_POS - 31]))
    weeks = [SIGNAL + pd.Timedelta(days=7 * k) for k in range(6)]  # n = 31, 36, 41, 46, 51, 56
    assert [bool(_held(out, "left_out", w)) for w in weeks[:5]] == [True, True, True, True, False]
    assert _held(out, "skip_late", weeks[4]) == ["A"]


def test_a_report_before_the_first_session_has_no_n_and_is_counted():
    cal = CAL[CAL >= "2020-05-01"]
    events = [("A", SIGNAL - pd.Timedelta(days=d)) for d in (300, 250, 200, 100)]
    out = _run(events, cal=cal)
    row = _row(out, SIGNAL)
    assert row["no_report_session"] == 1 and row["late"] == 0
    assert _held(out, "skip_late", SIGNAL) == ["A"]


# --- the floor and the pool ---------------------------------------------------------

@pytest.mark.parametrize("outside,floor", [(99, True), (100, False)])
def test_the_floor(outside, floor):
    late = ["L1", "L2"]
    on_time = [f"N{i:03d}" for i in range(outside)]
    events = []
    for s in late:
        events += _four(s, CAL[S_POS - 40])
    for s in on_time:
        events += _four(s, CAL[S_POS - 5])
    out = l15.l15_schedules(_ev(events), pd.DataFrame(index=CAL), _uni(late + on_time))
    row = _row(out, SIGNAL)
    assert row["floor"] is floor and row["eligible"] == outside + 2 and row["late"] == 2
    assert _held(out, "skip_late", SIGNAL) == sorted(on_time + (late if floor else []))
    assert _held(out, "left_out", SIGNAL) == ([] if floor else late)


def test_both_arms_draw_on_one_pool_of_members_only():
    events = _four("A", CAL[S_POS - 40]) + _four("B", CAL[S_POS - 5]) + _four("OUT", CAL[S_POS - 5])
    events += [("C", SIGNAL - pd.Timedelta(days=10))]
    out = _run(events, names=("A", "B", "C"))
    assert _held(out, "always_in", SIGNAL) == ["A", "B"]
    assert _held(out, "skip_late", SIGNAL) == ["B"]
    fill = pd.Timestamp(_row(out, SIGNAL)["fill_day"])
    assert out["always_in"][fill] == {"A": 0.5, "B": 0.5} and out["skip_late"][fill] == {"B": 1.0}
    for f in out["always_in"]:
        assert set(out["skip_late"][f]) | set(out["left_out"][f]) == set(out["always_in"][f])
        assert not set(out["skip_late"][f]) & set(out["left_out"][f])


def test_the_latest_universe_on_or_before_the_signal():
    uni = {pd.Timestamp("2019-01-01"): ["A"], SIGNAL: ["B"]}
    events = _ev(_four("A", CAL[S_POS - 5]) + _four("B", CAL[S_POS - 5]))
    out = l15.l15_schedules(events, pd.DataFrame(index=CAL), uni, l15.L15Params(floor_names=0))
    assert _held(out, "always_in", SIGNAL) == ["B"]
    assert _held(out, "always_in", SIGNAL - pd.Timedelta(days=7)) in ([], ["A"])


def test_a_holiday_week_signals_on_the_last_session_and_counts_sessions():
    holiday = SIGNAL  # the Friday is closed
    cal = CAL.drop(holiday)
    thursday = holiday - pd.Timedelta(days=1)
    pos = cal.get_loc(thursday)
    out = _run(_four("A", cal[pos - 31]), cal=cal)
    row = _row(out, thursday)
    assert row["fill_day"] == "2020-06-08" and row["late"] == 1
    assert not any(r["signal_day"] == "2020-06-05" for r in out["log"])


def test_start_keeps_fills_on_or_after_it():
    out = _run(_four("A", CAL[S_POS - 5]), start=pd.Timestamp("2020-06-08"))
    assert min(out["always_in"]) == pd.Timestamp("2020-06-08")  # signalled the Friday before
    assert out["log"][0]["signal_day"] == "2020-06-05"


# --- usable rows --------------------------------------------------------------------

def test_null_actual_and_quarter_end_placeholders_are_dropped():
    def raw(date, actual=1.0):
        return {"symbol": "A", "event_date": date, "eps_actual": actual, "eps_estimated": None,
                "revenue_actual": None, "revenue_estimated": None}

    rows = [raw("2019-08-07"), raw("2019-11-06"), raw("2020-02-05"), raw("2020-03-31"),
            raw("2020-05-06", actual=None), raw("2022-02-02")]
    usable = l15.usable_reports(rows, as_of=CAL[-1])
    assert sorted(usable["event_date"].dt.strftime("%m-%d")) == ["02-05", "08-07", "11-06"]
    out = l15.l15_schedules(usable, pd.DataFrame(index=CAL), _uni(["A"]))
    assert _held(out, "always_in", SIGNAL) == []


# --- lookahead ----------------------------------------------------------------------

NAMES = tuple(f"S{i:02d}" for i in range(30))


def _quarterly(seed, first="2018-06-01", last="2021-12-20", names=NAMES):
    rng = np.random.default_rng(seed)
    pairs = []
    for s in names:
        d = pd.Timestamp(first) + pd.Timedelta(days=int(rng.integers(0, 80)))
        while d <= pd.Timestamp(last):
            pairs.append((s, d))
            d += pd.Timedelta(days=int(rng.integers(80, 101)))
    return _ev(pairs)


def _lookahead_check():
    """Mutate every bar and every report dated on or after the signal; every
    schedule up to that signal must be bit-identical."""
    events = _quarterly(1)
    closes = _closes(NAMES)
    params = l15.L15Params(floor_names=5)
    base = l15.l15_schedules(events, closes, _uni(NAMES), params)
    for signal in (pd.Timestamp("2020-03-06"), SIGNAL, pd.Timestamp("2021-02-12")):
        bars = closes.copy()
        bars.loc[bars.index >= signal] = -999.0
        future = _quarterly(2)
        mutated = pd.concat([events[events["event_date"] < signal], future[future["event_date"] >= signal],
                             _ev([(s, signal) for s in NAMES])], ignore_index=True)
        other = l15.l15_schedules(mutated, bars, _uni(NAMES), params)
        fill = pd.Timestamp(_row(base, signal)["fill_day"])
        for arm in ("always_in", "skip_late", "left_out"):
            assert {f: v for f, v in base[arm].items() if f <= fill} == \
                   {f: v for f, v in other[arm].items() if f <= fill}
    assert any(base["left_out"].values()) and any(base["always_in"].values())


def test_no_lookahead():
    _lookahead_check()


def test_the_lookahead_check_catches_a_leaky_variant(monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(l15, "_reports_before",
                  lambda days, signals: np.searchsorted(days, signals + 30, side="left"))
        with pytest.raises(AssertionError):
            _lookahead_check()


# --- books --------------------------------------------------------------------------

def test_books_and_comparison_start():
    closes = _closes(NAMES)
    out = l15.build_l15_books(_quarterly(1), closes, _uni(NAMES), FlatCost(),
                              params=l15.L15Params(floor_names=5), start=pd.Timestamp("2020-01-01"))
    assert set(out["books"]) == {"always_in", "skip_late", "left_out", "equal_weight", "control"}
    assert set(out["schedules"]) == {"always_in", "skip_late", "left_out"}
    first = max(min(f for f, w in out["schedules"][a].items() if w) for a in l15.ARMS)
    assert first >= pd.Timestamp("2020-01-01")
    assert out["comparison_start"] == CAL[CAL.get_loc(first) + 1]
    d = out["books"]["skip_late"].returns - out["books"]["always_in"].returns
    assert np.isfinite(d.loc[out["comparison_start"]:]).all()


# --- coverage and the window ---------------------------------------------------------

LONG = pd.bdate_range("2003-01-01", "2021-12-31")


def _regular(names, first="2003-01-06", last="2021-12-20"):
    dates = pd.date_range(first, last, freq="91D")
    return _ev([(s, d) for s in names for d in dates])


def test_coverage_holds_no_return():
    closes = _closes(NAMES)
    cov = l15.l15_coverage(_quarterly(1), closes, _uni(NAMES))
    assert set(cov) == {"weekly", "by_year", "window", "stop", "stop_reason", "weekly_signals",
                        "weekly_signals_in_window", "left_out", "left_out_in_window", "weeks_at_floor",
                        "weeks_at_floor_in_window"}
    assert set(cov["weekly"][0]) == {"signal_day", "fill_day", "universe", "eligible", "late", "left_out",
                                     "held_skip_late", "floor", "no_report_session", "share"}
    assert set(cov["by_year"][0]) == {"year", "weeks", "coverage", "min_share"}
    # The bars are never read: garbage prices give the same result.
    assert l15.l15_coverage(_quarterly(1), closes * np.nan, _uni(NAMES)) == cov
    assert cov["weekly_signals"] == len(cov["weekly"])


def test_window_starts_after_the_last_thin_year_and_counts_floor_weeks():
    names = [f"N{i}" for i in range(10)]
    events = pd.concat([_regular(names[:7]), _regular(names[7:], first="2007-01-02")], ignore_index=True)
    cov = l15.l15_coverage(events, pd.DataFrame(index=LONG), _uni(names, "2002-12-31"))
    by_year = {r["year"]: r["coverage"] for r in cov["by_year"]}
    assert by_year[2006] < 0.8 <= by_year[2008]
    assert cov["window"]["start_date"] == "2008-01-01" and cov["stop"] is False and cov["stop_reason"] is None
    assert cov["window"]["years"] == pytest.approx((LONG[-1] - pd.Timestamp("2008-01-01")).days / 365.25)
    assert cov["weeks_at_floor"] > cov["weeks_at_floor_in_window"] > 0
    assert cov["left_out"] == {"min": 0, "median": 0.0, "max": 0}
    assert cov["weekly_signals_in_window"] < cov["weekly_signals"]


# days / 365.25, as window_start: 3653 days from 2005-01-01 pass, 3652 do not.
@pytest.mark.parametrize("end,stop", [("2015-01-02", False), ("2015-01-01", True)])
def test_stop_both_sides_of_ten_years(end, stop):
    names = ["A", "B"]
    cov = l15.l15_coverage(_regular(names, first="2003-01-06"), pd.DataFrame(index=LONG[LONG <= "2015-01-02"]),
                           _uni(names, "2004-12-31"), end=pd.Timestamp(end))
    assert cov["window"]["start_date"] == "2005-01-01"
    assert cov["stop"] is stop and (cov["stop_reason"] is not None) is stop


@pytest.mark.parametrize("n_names,ok", [(4, True), (3, False)])
def test_coverage_at_eighty_percent(n_names, ok):
    names = ["A", "B", "C", "D", "E"]
    cov = l15.l15_coverage(_regular(names[:n_names]), pd.DataFrame(index=LONG), _uni(names, "2004-12-31"))
    assert (cov["window"]["start_date"] == "2005-01-01") is ok
    assert cov["stop"] is (not ok)


# --- empty inputs ---------------------------------------------------------------------

@pytest.mark.parametrize("events,closes,universe", [
    (None, _closes(), _uni()),
    (_ev([]), _closes(), _uni()),
    (l15.usable_reports([]), _closes(), _uni()),
    (_quarterly(1), _closes(), {}),
    (_quarterly(1), _closes(), _uni([])),
    (None, pd.DataFrame(index=pd.DatetimeIndex([])), _uni()),
    (None, pd.DataFrame(index=pd.DatetimeIndex([])), {}),
])
def test_empty_inputs_never_raise(events, closes, universe):
    sch = l15.l15_schedules(events, closes, universe)
    assert not any(sch["always_in"].values()) and not any(sch["skip_late"].values())
    built = l15.build_l15_books(events, closes, universe, FlatCost())
    assert built["comparison_start"] is None
    cov = l15.l15_coverage(events, closes, universe)
    assert cov["stop"] is True and cov["window"]["start_date"] is None
