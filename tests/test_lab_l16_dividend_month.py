"""Paper lab L16 (the dividend month): row filter, payer types, schedules, coverage and books.

``validation/lab_dividend_month.py``, registered in ``docs/experiments/l16_dividend_month.md``.
Synthetic frames and dividend rows only: no network, no real bars or dividends, and no real return is read.
"""
from __future__ import annotations

import dataclasses
import json

import numpy as np
import pandas as pd
import pytest

from validation import lab_books
from validation import lab_dividend_month as ld
from validation.lab_dividend_month import L16Params

P = L16Params()
#: No thin-month substitution, so ``predicted`` shows the prediction itself.
RAW = dataclasses.replace(P, thin_names=0)


class FlatCost:
    def calculate_cost(self, side, shares, price):
        return {"total_bps": 2.0}


def _closes(names, start="2010-01-01", end="2014-12-31", seed=0):
    cal = pd.bdate_range(start, end)
    rng = np.random.default_rng(seed)
    steps = rng.normal(0.0003, 0.01, (len(cal), len(names)))
    return pd.DataFrame(100.0 * np.exp(np.cumsum(steps, axis=0)), index=cal, columns=list(names))


def _universe(closes, start=None):
    signals = lab_books.month_end_signal_days(closes.index, start=None if start is None else pd.Timestamp(start))
    return {s: tuple(closes.columns) for s in signals}


def _monthly(months, first="2009-01", last="2014-12", day=10):
    """An ex-date on ``day`` of each calendar month in ``months``, from ``first`` to ``last``."""
    return pd.DatetimeIndex([p.to_timestamp() + pd.Timedelta(days=day - 1)
                             for p in pd.period_range(first, last, freq="M") if p.month in months])


def _row(date, **kw):
    return {"symbol": "A", "date": date, "adjDividend": 0.5, "dividend": 0.5, "frequency": "Quarterly", **kw}


def _at(sch, signal_month):
    """The log row and the arms' names for the signal at the end of ``signal_month`` ("2012-06")."""
    row = next(r for r in sch["log"] if r["signal_day"].startswith(signal_month))
    fill = pd.Timestamp(row["fill_day"])
    return row, {a: sorted(sch[a][fill]) for a in ("all_payers", "predicted", "not_predicted")}


# ---------------------------------------------------------------------------
# Rows and types
# ---------------------------------------------------------------------------

def test_regular_rows_only():
    rows = [
        _row("2012-03-01"),
        _row("2012-03-01"),                                  # duplicate
        _row("2012-01-03", frequency=None),                  # no label is not "Special"
        _row("2012-04-02", frequency="Special"),
        _row("2012-05-02", frequency="  sPeCiAl "),
        _row("2012-06-01", adjDividend=0.0, dividend=0.0),
        _row("2012-07-02", adjDividend=None, dividend=0.2),  # falls back to dividend
        _row("2012-08-01", adjDividend=None, dividend=None),
        _row("2012-09-04", adjDividend=-1.0, dividend=-1.0),
        _row("2012-10-01", adjDividend=float("nan"), dividend=None),
        _row("2012-11-01", adjDividend="x", dividend="x"),
        _row("not a date"),
        _row(None),
        "junk",
    ]
    want = ["2012-01-03", "2012-03-01", "2012-07-02"]
    by_map = ld.regular_ex_dates({"A": rows, "B": [], "C": {"Error": "x"}, "D": None})
    assert list(by_map) == ["A"]
    assert [d.strftime("%Y-%m-%d") for d in by_map["A"]] == want
    flat = ld.regular_ex_dates(rows)
    assert [d.strftime("%Y-%m-%d") for d in flat["A"]] == want


@pytest.mark.parametrize("months, kind", [
    ([], "unknown"),
    ([5], "unknown"),
    ([5, 5], "unknown"),
    ([1, 2, 3], "monthly"),
    ([1, 2, 4], "monthly"),      # median gap 1.5
    ([1, 3], "quarterly"),
    ([1, 4, 7, 13, 16], "quarterly"),
    ([1, 5], "quarterly"),       # 4
    ([1, 6], "semiannual"),      # 5
    ([1, 10], "semiannual"),     # 9
    ([1, 11], "annual"),         # 10
])
def test_payer_type_gap_limits(months, kind):
    assert ld.payer_type(months) == kind


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------

def test_known_answers_by_payer_type():
    ex = {
        "Q_JUL": _monthly({1, 4, 7, 10}),
        "Q_JUN": _monthly({3, 6, 9, 12}),
        "S_JUL": _monthly({1, 7}),
        "S_APR": _monthly({4, 10}),           # April is m-2: a quarterly lag, not a semi-annual one
        "A_JUL": _monthly({7}),
        "A_APR": _monthly({4}),
        "U_APR": _monthly({4}, first="2012-01", last="2012-04"),   # one month only: quarterly lags
        "U_MAY": _monthly({5}, first="2012-01", last="2012-05"),
        "MONTHLY": _monthly(set(range(1, 13))),
        "GAP": _monthly({1, 4, 7, 10}).drop(pd.Timestamp("2012-04-10")),   # one quarter missing
    }
    closes = _closes(ex)
    sch = ld.l16_schedules(ex, closes, _universe(closes), RAW)
    row, held = _at(sch, "2012-06")
    assert held["all_payers"] == sorted(set(ex) - {"MONTHLY"})
    assert held["predicted"] == ["A_JUL", "GAP", "Q_JUL", "S_JUL", "U_APR"]
    assert held["not_predicted"] == ["A_APR", "Q_JUN", "S_APR", "U_MAY"]
    assert row["types"] == {"monthly": 1, "quarterly": 3, "semiannual": 2, "annual": 2, "unknown": 2}
    assert sum(sch["predicted"][pd.Timestamp(row["fill_day"])].values()) == pytest.approx(1.0)


def test_month_arithmetic_crosses_year_boundaries():
    ex = {
        "Q_JAN": _monthly({1, 4, 7, 10}, day=28),
        "Q_FEB": _monthly({2, 5, 8, 11}, day=2),
        "A_FEB": _monthly({2}),
        "OLD": pd.DatetimeIndex(["2012-01-31"]),      # m-11 at end-2012, m-12 at Jan 2013
    }
    closes = _closes(ex)
    sch = ld.l16_schedules(ex, closes, _universe(closes), RAW)
    _, dec = _at(sch, "2012-12")
    assert dec["predicted"] == ["OLD", "Q_JAN"]
    assert "OLD" in dec["all_payers"]
    _, jan = _at(sch, "2013-01")
    assert jan["predicted"] == ["A_FEB", "Q_FEB"]
    assert "OLD" not in jan["all_payers"]


def test_only_ex_dates_on_or_before_the_signal_day():
    closes = _closes(["ON", "AFTER", "DECLARED"])
    signal = pd.Timestamp("2012-04-30")
    ex = {
        "ON": pd.DatetimeIndex([signal]),
        "AFTER": pd.DatetimeIndex([signal + pd.Timedelta(days=1)]),
        # a payer whose next ex-date is already declared, in the predicted month itself
        "DECLARED": pd.DatetimeIndex(["2012-03-15", "2012-05-15"]),
    }
    sch = ld.l16_schedules(ex, closes, _universe(closes), RAW)
    row, held = _at(sch, "2012-04")
    assert held["all_payers"] == ["DECLARED", "ON"]
    assert held["predicted"] == []          # April and March do not predict May
    assert row["types"]["unknown"] == 2     # the May row did not make DECLARED quarterly


@pytest.mark.parametrize("n_predicted, thin", [(9, True), (10, False)])
def test_thin_month(n_predicted, thin):
    ex = {f"P{i:02d}": _monthly({1, 4, 7, 10}) for i in range(n_predicted)}
    ex.update({f"R{i:02d}": _monthly({3, 6, 9, 12}) for i in range(5)})
    closes = _closes(ex)
    sch = ld.l16_schedules(ex, closes, _universe(closes), P)
    row, held = _at(sch, "2012-06")
    assert row["thin"] is thin and row["predicted"] == n_predicted and row["pool"] == n_predicted + 5
    assert len(held["predicted"]) == (n_predicted + 5 if thin else n_predicted)
    assert held["not_predicted"] == [f"R{i:02d}" for i in range(5)]     # the prediction's complement


def test_arms_share_one_pool_and_members_only():
    ex, closes, universe = _random_case()
    universe = {s: v[:-5] for s, v in universe.items()}
    sch = ld.l16_schedules(ex, closes, universe, dataclasses.replace(P, thin_names=3))
    for row in sch["log"]:
        fill = pd.Timestamp(row["fill_day"])
        pool = set(sch["all_payers"][fill])
        assert pool <= set(universe[pd.Timestamp(row["signal_day"])])
        assert set(sch["predicted"][fill]) <= pool
        named = set(row["predicted_names"])
        assert named | set(sch["not_predicted"][fill]) == pool and not named & set(sch["not_predicted"][fill])


def test_start_keeps_fills_on_or_after_it():
    ex, closes, universe = _random_case()
    sch = ld.l16_schedules(ex, closes, universe, P, start="2012-01-01")
    assert min(sch["all_payers"]) == pd.Timestamp("2012-01-02")     # the December signal's fill
    assert sch["log"][0]["signal_day"] == "2011-12-30"


# ---------------------------------------------------------------------------
# No lookahead
# ---------------------------------------------------------------------------

def _random_case(seed=3, n=40):
    rng = np.random.default_rng(seed)
    names = [f"N{i:02d}" for i in range(n)]
    ex = {}
    for i, name in enumerate(names):
        step = (1, 3, 3, 3, 6, 12)[i % 6]
        months = {((i % 12) + k * step) % 12 + 1 for k in range(12)}
        dates = _monthly(months, day=int(rng.integers(1, 28)))
        ex[name] = dates[rng.random(len(dates)) > 0.1]
    closes = _closes(names, seed=seed)
    return ex, closes, _universe(closes)


def _perturbed(ex, closes, day, seed=11):
    """Every bar and every dividend row after ``day`` replaced."""
    rng = np.random.default_rng(seed)
    bars = closes.copy()
    after = bars.index > day
    bars.loc[after] = rng.uniform(1.0, 500.0, (int(after.sum()), bars.shape[1]))
    bars.loc[after] = bars.loc[after].mask(rng.random(bars.loc[after].shape) < 0.2)
    rows = {}
    for name, dates in ex.items():
        kept = [_row(d.strftime("%Y-%m-%d")) for d in dates if d <= day]
        extra = pd.bdate_range(day + pd.Timedelta(days=1), closes.index[-1])
        kept += [_row(d.strftime("%Y-%m-%d")) for d in rng.choice(extra, size=25, replace=False).astype("datetime64[D]").astype(object)]
        rows[name] = kept
    return ld.regular_ex_dates(rows), bars


def _unchanged(cut) -> bool:
    """Are the schedules and log of every signal up to ``cut`` the same after mutating the future?"""
    ex, closes, universe = _random_case()
    params = dataclasses.replace(P, thin_names=3)
    cut = pd.Timestamp(cut)
    ex2, bars2 = _perturbed(ex, closes, cut)
    a = ld.l16_schedules(ex, closes, universe, params)
    b = ld.l16_schedules(ex2, bars2, universe, params)
    log_a = [r for r in a["log"] if pd.Timestamp(r["signal_day"]) <= cut]
    log_b = [r for r in b["log"] if pd.Timestamp(r["signal_day"]) <= cut]
    assert log_a
    fills = [pd.Timestamp(r["fill_day"]) for r in log_a]
    return log_a == log_b and all(a[arm][f] == b[arm][f]
                                  for arm in ("all_payers", "predicted", "not_predicted") for f in fills)


CUT = "2012-06-29"   # a signal day


def test_no_lookahead_in_the_schedules():
    assert _unchanged(CUT)


def test_a_leaky_as_of_rule_fails_the_same_check(monkeypatch):
    def leaky(days, signal_day):
        return days <= np.datetime64(signal_day + pd.Timedelta(days=31), "ns")

    with monkeypatch.context() as m:
        m.setattr(ld, "_known", leaky)
        assert not _unchanged(CUT)


# ---------------------------------------------------------------------------
# Coverage and window
# ---------------------------------------------------------------------------

SMALL = dataclasses.replace(P, thin_names=3, min_pool=5, min_predicted=2, min_years=2.0, floor_year=2010)


def test_coverage_counts_and_followup():
    ex = {f"Q{i}": _monthly({1, 4, 7, 10}, day=2) for i in range(6)}
    ex["STOPPED"] = _monthly({1, 4, 7, 10}, last="2012-04", day=2)
    ex["MONTHLY"] = _monthly(set(range(1, 13)))
    closes = _closes(ex, end="2012-12-31")
    cov = ld.l16_coverage(ex, closes, _universe(closes, start="2012-01-01"),
                          dataclasses.replace(SMALL, min_predicted=0))
    assert [r["signal_day"][:7] for r in cov["signals"]][:2] == ["2012-01", "2012-02"]
    year = cov["by_year"][0]
    assert (year["year"], year["signals"], year["pool_median"]) == (2012, 11, 7.0)
    assert year["types_median"]["monthly"] == 1.0
    assert cov["window"]["start_year"] == 2012 and cov["window"]["run"] is False    # under 2 years
    assert cov["summary_scope"] == "window"
    # Signals Jan..Nov 2012 are filled; November's month m+1 (December) is not over, so it is not scored.
    # Predicted months are Jan, Apr, Jul, Oct (next month), from signals Mar, Jun, Sep (Dec is not scored).
    follow = cov["followup"]
    predictions = sum(r["predicted"] for r in cov["signals"] if r["signal_day"][:7] <= "2012-10")
    assert follow["predictions"] == predictions == 21
    assert follow["followed"] == 19                    # STOPPED pays in April, never again
    # 2012-07-02 and 2012-10-02 against first sessions 07-02 and 10-01; 04-02 is April's first session.
    assert follow["on_first_session"] == 13
    assert follow["share_followed"] == pytest.approx(19 / 21)
    assert cov["thin_months"] == [r["signal_day"] for r in cov["signals"] if r["predicted"] < 3]
    assert set(cov["name_turnover"]) == {"all_payers", "predicted", "not_predicted"}


def test_coverage_holds_no_return():
    ex, closes, universe = _random_case()
    cov = ld.l16_coverage(ex, closes, universe, SMALL)
    scrambled = pd.DataFrame(np.random.default_rng(9).uniform(1, 900, closes.shape),
                             index=closes.index, columns=closes.columns)
    assert ld.l16_coverage(ex, scrambled, universe, SMALL) == cov
    text = json.dumps(cov).lower()
    for word in ("return", "sharpe", "drawdown", "alpha", "beta"):
        assert word not in text


def _table(years, pool=150, predicted=25):
    return [{"year": y, "pool_median": pool, "predicted_median": predicted} for y in years]


def test_window_limits_both_sides():
    end = pd.Timestamp("2026-12-18")
    ok = ld.l16_window(_table(range(2003, 2027)), end=end)
    assert (ok["study_start"], ok["run"], ok["stop_reason"]) == ("2005-01-01", True, None)
    assert ld.l16_window(_table(range(2005, 2027), pool=149.5), end=end)["study_start"] is None
    assert ld.l16_window(_table(range(2005, 2027), predicted=24.5), end=end)["run"] is False
    # A later bad year moves the start past it; so does a missing year.
    table = _table(range(2005, 2027))
    table[3]["pool_median"] = 149
    assert ld.l16_window(table, end=end)["start_year"] == 2009
    assert ld.l16_window(_table([2005, 2006, *range(2008, 2027)]), end=end)["start_year"] == 2008
    # Ten years from 1 January: 3653 days passes, 3652 does not.
    start = pd.Timestamp("2015-01-01")
    short = ld.l16_window(_table(range(2015, 2025)), end=start + pd.Timedelta(days=3652))
    long = ld.l16_window(_table(range(2015, 2025)), end=start + pd.Timedelta(days=3653))
    assert short["run"] is False and "10 years" in short["stop_reason"]
    assert long["run"] is True


# ---------------------------------------------------------------------------
# Books and empty inputs
# ---------------------------------------------------------------------------

def test_books():
    ex, closes, universe = _random_case()
    out = ld.build_l16_books(ex, closes, universe, FlatCost(), start="2012-01-01",
                             params=dataclasses.replace(P, thin_names=3))
    assert set(out["books"]) == {"predicted", "all_payers", "not_predicted", "equal_weight", "control"}
    assert set(out["schedules"]) == {"predicted", "all_payers", "not_predicted"}
    for book in out["books"].values():
        assert book.start == pd.Timestamp("2012-01-02")
    assert out["comparison_start"] == pd.Timestamp("2012-01-03")


def test_comparison_waits_for_the_later_first_non_empty_fill():
    ex = {"A": pd.DatetimeIndex(["2012-03-15"])}
    closes = _closes(["A"])
    out = ld.build_l16_books(ex, closes, _universe(closes), FlatCost())
    assert out["books"]["all_payers"].start == pd.Timestamp("2012-04-02")
    assert out["comparison_start"] == pd.Timestamp("2012-04-03")


@pytest.mark.parametrize("closes, universe", [
    (pd.DataFrame(), {}),
    (pd.DataFrame(), {pd.Timestamp("2012-01-31"): ("A",)}),
    (pd.DataFrame(index=pd.bdate_range("2012-01-01", "2012-04-30")), {pd.Timestamp("2012-01-31"): ("A",)}),
    (_closes(["A"], end="2010-12-31"), {}),
])
def test_empty_inputs_never_raise(closes, universe):
    assert ld.regular_ex_dates([]) == ld.regular_ex_dates({}) == ld.regular_ex_dates(None) == {}
    for ex in ({}, {"A": pd.DatetimeIndex([])}):
        ld.l16_schedules(ex, closes, universe)
        cov = ld.l16_coverage(ex, closes, universe)
        assert cov["window"]["run"] is False and cov["followup"]["share_followed"] is None
        assert ld.build_l16_books(ex, closes, universe, FlatCost())["comparison_start"] is None


def test_a_split_adjusted_amount_rounded_to_zero_keeps_the_real_dividend():
    from validation.lab_dividend_month import regular_ex_dates

    row = {"date": "2006-02-15", "frequency": "Quarterly"}
    rows = {"KEEP": [{**row, "adjDividend": 0.0, "dividend": 0.12}],
            "ADJ": [{**row, "adjDividend": 0.12, "dividend": None}],
            "ZERO": [{**row, "adjDividend": 0.0, "dividend": 0.0}],
            "BAD": [{**row, "adjDividend": float("nan"), "dividend": "x"}]}
    assert sorted(regular_ex_dates(rows)) == ["ADJ", "KEEP"]
