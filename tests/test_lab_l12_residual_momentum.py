"""Paper lab L12 (residual momentum vs L1's raw rule): score, books, runner and scheduler wiring.

``validation/lab_residual_momentum.py``, ``scripts/lab_backtest.py --study l12`` and the scheduler entry.
Synthetic frames only: no network, no real bars, and no real return is ever read.
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from scripts import lab_backtest as bt
from scripts import lab_guards
from scripts import lab_scheduler as ls
from tests.test_lab_backtest import N_NAMES, FakeFetch, FakeHarness, _make_db
from validation import lab_books
from validation import lab_lottery
from validation import lab_residual_momentum as lr
from validation.lab_residual_momentum import L12Params

P = L12Params()
N_MONTHS = 48


class FlatCost:
    """Two basis points a trade, so book tests do not depend on the tiered model's tables."""

    def calculate_cost(self, side, shares, price):
        return {"total_bps": 2.0}


def _calendar(months=N_MONTHS, start="2010-01-01"):
    first = pd.Timestamp(start)
    return pd.bdate_range(first, first + pd.DateOffset(months=months) - pd.Timedelta(days=1))


def _closes_from_monthly(rets: dict, months=N_MONTHS):
    """Daily closes that are flat inside each month, so month-end close j is the
    price level after j monthly returns. ``rets[name]`` is an array of ``months``
    returns (index 0 is unused: the level starts at 100); a NaN return, or a NaN
    entry in ``level_nan``-style input, leaves that month's close missing."""
    cal = _calendar(months)
    month_id = (cal.year - cal[0].year) * 12 + (cal.month - cal[0].month)
    cols = {}
    for name, r in rets.items():
        r = np.asarray(r, dtype=float)
        level = np.full(months, np.nan)
        prev = 100.0
        if np.isfinite(r[0]):
            level[0] = 100.0
        for j in range(1, months):
            if np.isfinite(r[j]):
                prev = prev * (1.0 + r[j])
                level[j] = prev
        cols[name] = level[month_id]
    return pd.DataFrame(cols, index=cal)


def _month_end(closes, j):
    ends = lr.month_end_days(closes.index)
    return ends[j]


def _orthogonal_noise(m, seed, scale=0.02):
    """Noise orthogonal to [1, m] over the window, so OLS recovers alpha and beta exactly."""
    rng = np.random.default_rng(seed)
    e0 = rng.normal(0.0, scale, len(m))
    x = np.column_stack([np.ones(len(m)), m])
    return e0 - x @ np.linalg.lstsq(x, e0, rcond=None)[0]


def _reference_score(r, m, params=P):
    """Independent re-implementation: np.polyfit on the finite months, plain Python sums."""
    r = np.asarray(r, float)[-params.window_months:]
    m = np.asarray(m, float)[-params.window_months:]
    fin = np.isfinite(r) & np.isfinite(m)
    if fin.sum() < params.min_months:
        return np.nan
    beta, alpha = np.polyfit(m[fin], r[fin], 1)
    eps = np.full(len(r), np.nan)
    eps[fin] = r[fin] - alpha - beta * m[fin]
    lo = len(r) - params.skip_months - params.sum_months
    hi = len(r) - params.skip_months
    win = eps[lo:hi]
    if np.isfinite(win).sum() < params.min_sum_months:
        return np.nan
    sd = np.std(eps[fin], ddof=1)
    if sd < 1e-12:
        return np.nan
    return float(np.nansum(win) / sd)


# ---------------------------------------------------------------------------
# The score
# ---------------------------------------------------------------------------

def test_known_alpha_beta_and_residuals_give_the_hand_computed_score():
    k = 40
    rng = np.random.default_rng(1)
    m = rng.normal(0.008, 0.04, N_MONTHS)
    window = slice(k - 35, k + 1)
    e = np.zeros(N_MONTHS)
    e[window] = _orthogonal_noise(m[window], seed=2)
    r = 0.004 + 1.3 * m + e
    closes = _closes_from_monthly({"SPY": m, "A": r})
    day = _month_end(closes, k)
    got = lr.residual_momentum_scores(closes, [day], P)["A"].iloc[0]
    # The residuals are exactly e; the sum is over the 11 months before the latest.
    expected = e[k - 11:k].sum() / np.std(e[window], ddof=1)
    assert got == pytest.approx(expected, rel=1e-9)
    assert got == pytest.approx(_reference_score(r[window], m[window]), rel=1e-9)


def test_the_latest_month_is_in_the_fit_but_not_in_the_sum():
    k = 40
    rng = np.random.default_rng(3)
    m = rng.normal(0.008, 0.04, N_MONTHS)
    window = slice(k - 35, k + 1)
    e = np.zeros(N_MONTHS)
    e[window] = _orthogonal_noise(m[window], seed=4)
    # A residual that is huge in the latest month only: it must reach the std, not the sum.
    spike = np.zeros(N_MONTHS)
    spike[k] = 0.30
    e2 = e.copy()
    e2[window] = e[window] + spike[window]
    a = 0.004 + 1.3 * m + e
    b = 0.004 + 1.3 * m + e2
    closes = _closes_from_monthly({"SPY": m, "A": a, "B": b})
    day = _month_end(closes, k)
    scores = lr.residual_momentum_scores(closes, [day], P).iloc[0]
    assert scores["A"] == pytest.approx(_reference_score(a[window], m[window]), rel=1e-9)
    assert scores["B"] == pytest.approx(_reference_score(b[window], m[window]), rel=1e-9)
    # B differs from A (the spike moves the fit and the std) and equals the reference that leaves the
    # latest month out of the sum; a sum that included the latest month would be a different number.
    beta, alpha = np.polyfit(m[window], b[window], 1)
    eps = b[window] - alpha - beta * m[window]
    with_latest = eps[-11:].sum() / np.std(eps, ddof=1)       # the last 11 months, latest included
    assert scores["B"] != scores["A"] and scores["B"] != pytest.approx(with_latest, rel=1e-6)
    # And moving the spike one month earlier (into the window) is a different score.
    spike2 = np.zeros(N_MONTHS)
    spike2[k - 1] = 0.30
    c = a + spike2
    closes2 = _closes_from_monthly({"SPY": m, "C": c})
    assert lr.residual_momentum_scores(closes2, [day], P)["C"].iloc[0] == pytest.approx(
        _reference_score(c[window], m[window]), rel=1e-9)


def test_random_names_match_an_independent_polyfit_reference():
    k = 44
    rng = np.random.default_rng(5)
    m = rng.normal(0.008, 0.04, N_MONTHS)
    rets = {"SPY": m}
    for i in range(12):
        rets[f"N{i}"] = 0.002 * i + rng.uniform(0.2, 1.8) * m + rng.normal(0, 0.05, N_MONTHS)
    closes = _closes_from_monthly(rets)
    day = _month_end(closes, k)
    scores = lr.residual_momentum_scores(closes, [day], P).iloc[0]
    win = slice(k - 35, k + 1)
    for i in range(12):
        assert scores[f"N{i}"] == pytest.approx(_reference_score(rets[f"N{i}"][win], m[win]), rel=1e-9)


def test_thirty_of_thirty_six_months_are_needed():
    k = 44
    rng = np.random.default_rng(6)
    m = rng.normal(0.008, 0.04, N_MONTHS)
    base = 0.001 + m + rng.normal(0, 0.05, N_MONTHS)
    # A first close at month k-30 gives finite returns for months k-29..k: 30 of 36.
    ok = base.copy()
    ok[: k - 30] = np.nan
    short = base.copy()
    short[: k - 29] = np.nan  # 29 finite months
    closes = _closes_from_monthly({"SPY": m, "OK30": ok, "SHORT29": short})
    # Month k-30's close must exist: its level is the base 100 only if the next return is finite.
    day = _month_end(closes, k)
    scores = lr.residual_momentum_scores(closes, [day], P).iloc[0]
    assert np.isfinite(scores["OK30"]) and np.isnan(scores["SHORT29"])


def test_nine_of_eleven_window_months_are_needed():
    k = 44
    rng = np.random.default_rng(7)
    m = rng.normal(0.008, 0.04, N_MONTHS)
    base = 0.001 + m + rng.normal(0, 0.05, N_MONTHS)
    nine = base.copy()
    nine[k - 6] = np.nan      # one missing close in mid-window: two returns lost, 9 of 11 present
    eight = base.copy()
    eight[k - 6] = np.nan
    eight[k - 1] = np.nan     # a second gap: months k-1 and k lost, one more in the window -> 8 of 11
    closes = _closes_from_monthly({"SPY": m, "NINE": nine, "EIGHT": eight})
    day = _month_end(closes, k)
    scores = lr.residual_momentum_scores(closes, [day], P).iloc[0]
    assert np.isfinite(scores["NINE"]) and np.isnan(scores["EIGHT"])
    # The sum is over the present months only (not rescaled): equals the reference.
    win = slice(k - 35, k + 1)
    r9 = base[win].copy()
    r9[(k - 6) - (k - 35)] = np.nan
    r9[(k - 5) - (k - 35)] = np.nan
    assert scores["NINE"] == pytest.approx(_reference_score(r9, m[win]), rel=1e-9)


def test_a_degenerate_residual_or_spy_spread_is_nan_never_zero():
    k = 44
    rng = np.random.default_rng(8)
    m = rng.normal(0.008, 0.04, N_MONTHS)
    exact = 0.003 + 0.9 * m                      # a perfect line: residual spread ~ 1e-17
    flat_spy = np.full(N_MONTHS, 0.01)
    noisy = 0.001 + rng.normal(0, 0.05, N_MONTHS)
    closes = _closes_from_monthly({"SPY": m, "EXACT": exact, "NOISY": noisy})
    day = _month_end(closes, k)
    s = lr.residual_momentum_scores(closes, [day], P).iloc[0]
    assert np.isnan(s["EXACT"]) and np.isfinite(s["NOISY"])
    closes_flat = _closes_from_monthly({"SPY": flat_spy, "NOISY": noisy})
    s2 = lr.residual_momentum_scores(closes_flat, [_month_end(closes_flat, k)], P).iloc[0]
    assert np.isnan(s2["NOISY"]) and not (s2 == 0.0).any()


def test_a_non_positive_or_missing_close_costs_its_months_and_is_never_filled():
    k = 44
    rng = np.random.default_rng(9)
    m = rng.normal(0.008, 0.04, N_MONTHS)
    closes = _closes_from_monthly({"SPY": m, "A": 0.001 + m + rng.normal(0, 0.05, N_MONTHS)})
    base = lr.residual_momentum_scores(closes, [_month_end(closes, k)], P)["A"].iloc[0]
    broken = closes.copy()
    ends = lr.month_end_days(closes.index)
    broken.loc[ends[k - 20], "A"] = 0.0           # a zero price is not a price
    got = lr.residual_momentum_scores(broken, [ends[k]], P)["A"].iloc[0]
    assert np.isfinite(base) and np.isfinite(got) and got != base
    mono = _reference_score_with_gap(closes, k, k - 20)
    assert got == pytest.approx(mono, rel=1e-9)


def _reference_score_with_gap(closes, k, gap):
    ends = lr.month_end_days(closes.index)
    px = closes.loc[ends]
    px = px.copy()
    px.iloc[gap, px.columns.get_loc("A")] = np.nan
    ret = px / px.shift(1) - 1.0
    win = slice(k - 35, k + 1)
    return _reference_score(ret["A"].to_numpy()[win], ret["SPY"].to_numpy()[win])


def test_inputs_are_validated():
    k = 40
    rng = np.random.default_rng(10)
    closes = _closes_from_monthly({"SPY": rng.normal(0, 0.04, N_MONTHS), "A": rng.normal(0, 0.05, N_MONTHS)})
    with pytest.raises(ValueError, match="benchmark"):
        lr.residual_momentum_scores(closes.drop(columns="SPY"), [_month_end(closes, k)], P)
    not_month_end = _month_end(closes, k) - pd.Timedelta(days=7)
    with pytest.raises(ValueError, match="last session of a month"):
        lr.residual_momentum_scores(closes, [not_month_end], P)
    with pytest.raises(ValueError):
        L12Params(sum_months=40)
    with pytest.raises(ValueError):
        L12Params(frac=0.0)


def test_the_scores_are_vectorized_over_names_without_iterrows():
    import inspect

    src = inspect.getsource(lr)
    assert "iterrows" not in src and "itertuples" not in src


# ---------------------------------------------------------------------------
# Lookahead
# ---------------------------------------------------------------------------

def _random_panel(n_names=24, months=N_MONTHS, seed=11):
    rng = np.random.default_rng(seed)
    rets = {"SPY": rng.normal(0.008, 0.04, months)}
    for i in range(n_names):
        rets[f"N{i:02d}"] = 0.002 * (i % 5) + rng.uniform(0.3, 1.7) * rets["SPY"] + rng.normal(0, 0.05, months)
    return _closes_from_monthly(rets, months)


def _universe(closes, signals, members):
    return {s: tuple(members) for s in signals}


def _signals_from(closes, first_month=31):
    ends = lr.month_end_days(closes.index)
    return list(ends[first_month:-1])


def test_perturbation_every_bar_after_a_signal_day_leaves_scores_and_selection_bit_identical():
    closes = _random_panel()
    signals = _signals_from(closes)
    members = [c for c in closes.columns if c != "SPY"]
    universe = _universe(closes, signals, members)
    cut = signals[6]
    base_scores = lr.residual_momentum_scores(closes, signals, P)
    base_sched = lr.l12_schedules(closes, universe, P)

    mutated = closes.copy()
    after = mutated.index > cut
    rng = np.random.default_rng(99)
    mutated.loc[after] = mutated.loc[after].to_numpy() * rng.uniform(0.2, 5.0, mutated.loc[after].shape)
    mutated.iloc[-5:, 3] = np.nan
    new_scores = lr.residual_momentum_scores(mutated, signals, P)
    upto = [s for s in signals if s <= cut]
    a = base_scores.loc[upto].to_numpy()
    b = new_scores.loc[upto].to_numpy()
    assert np.array_equal(a, b, equal_nan=True)            # bit-identical, not approximately equal
    assert not np.array_equal(base_scores.to_numpy(), new_scores.to_numpy(), equal_nan=True)  # the mutation bites

    new_sched = lr.l12_schedules(mutated, universe, P)
    cal = closes.index
    last_fill = cal[cal.get_loc(cut) + 1]
    for arm in ("residual", "raw"):
        old = {f: w for f, w in base_sched[arm].items() if f <= last_fill}
        new = {f: w for f, w in new_sched[arm].items() if f <= last_fill}
        assert old == new and old


def test_changing_bars_up_to_the_signal_day_does_change_the_score():
    """The perturbation test above can fail: bars on or before the signal day are read."""
    closes = _random_panel()
    signals = _signals_from(closes)
    day = signals[3]
    base = lr.residual_momentum_scores(closes, [day], P)
    bumped = closes.copy()
    ends = lr.month_end_days(closes.index)
    j = list(ends).index(day)
    bumped.loc[ends[j - 3], "N03"] *= 1.5
    assert not np.array_equal(base.to_numpy(), lr.residual_momentum_scores(bumped, [day], P).to_numpy(),
                              equal_nan=True)


# ---------------------------------------------------------------------------
# Schedules and selection
# ---------------------------------------------------------------------------

def test_residual_arm_holds_the_top_fifth_equal_weight_and_replaces_the_whole_book(monkeypatch):
    closes = _random_panel(n_names=10)
    signals = _signals_from(closes)[:3]
    members = [c for c in closes.columns if c != "SPY"]
    universe = _universe(closes, signals, members)
    table = pd.DataFrame(0.0, index=signals, columns=closes.columns)
    for s, order in zip(signals, [("N00", "N01"), ("N01", "N02"), ("N05", "N06")]):
        table.loc[s, :] = np.arange(len(closes.columns), dtype=float)
        table.loc[s, list(order)] = [100.0, 99.0]
    monkeypatch.setattr(lr, "residual_momentum_scores", lambda c, sd, p=P: table.loc[list(sd)])
    sch = lr.l12_schedules(closes, universe, P)
    fills = lab_books.fill_days(closes.index, signals)
    held = [sch["residual"][fills[s]] for s in signals]
    assert held[0] == {"N00": 0.5, "N01": 0.5}              # 20% of 10 names = 2, equal weight, fully invested
    assert held[1] == {"N01": 0.5, "N02": 0.5}              # N00 left the top fifth: gone at once
    assert held[2] == {"N05": 0.5, "N06": 0.5}              # whole book replaced
    assert all(sum(w.values()) == pytest.approx(1.0) for w in held)
    assert [r["held_residual"] for r in sch["log"]] == [2, 2, 2]


def test_raw_arm_is_l1s_raw_rule_from_the_same_adapter_path():
    closes = _random_panel(n_names=30)
    signals = _signals_from(closes)
    members = [c for c in closes.columns if c != "SPY"]
    universe = _universe(closes, signals, members)
    l1 = lab_books.L1Params()
    assert P.frac == l1.enter_frac == 0.20
    mine = lr.l12_schedules(closes, universe, P)["raw"]
    spy = closes["SPY"]
    l1_books = lab_books.build_l1_books(closes, universe, spy, None, FlatCost())
    assert mine == l1_books["schedules"]["raw"]


def test_each_arm_ranks_only_the_names_it_can_score():
    closes = _random_panel(n_names=20)
    members = [c for c in closes.columns if c != "SPY"]
    young = closes.copy()
    young.loc[young.index < pd.Timestamp("2012-06-01"), "N00"] = np.nan   # little history
    signals = _signals_from(young, first_month=33)[:2]
    sch = lr.l12_schedules(young, _universe(young, signals, members), P)
    assert all(r["ranked_residual"] < r["ranked_raw"] or r["ranked_raw"] == 19 for r in sch["log"])
    assert all(r["ranked_residual"] <= r["universe"] - 1 for r in sch["log"])


def test_no_ranked_names_means_cash_and_an_empty_fill():
    closes = _random_panel(n_names=10)
    early = [lr.month_end_days(closes.index)[5]]
    members = [c for c in closes.columns if c != "SPY"]
    sch = lr.l12_schedules(closes, _universe(closes, early, members), P)
    assert list(sch["residual"].values()) == [{}] and sch["log"][0]["held_residual"] == 0
    assert lr.from_first_holding(sch["residual"]) == {}


# ---------------------------------------------------------------------------
# Books, overlap and worst months
# ---------------------------------------------------------------------------

def test_books_are_net_of_costs_and_the_read_starts_after_the_later_first_fill():
    closes = _random_panel(n_names=40)
    signals = _signals_from(closes, first_month=6)
    members = [c for c in closes.columns if c != "SPY"]
    universe = _universe(closes, signals, members)
    built = lr.build_l12_books(closes, universe, FlatCost(), params=P)
    books = built["books"]
    assert set(books) == {"residual", "raw", "equal_weight", "control"}
    assert books["raw"].start < books["residual"].start     # residual needs 30 months of returns
    start = built["comparison_start"]
    assert start is not None and start > books["residual"].start
    assert books["residual"].returns.loc[start:].notna().all()
    assert (books["residual"].costs.loc[books["residual"].start:] >= 0).all()
    assert books["residual"].costs.sum() > 0 and (books["residual"].returns <= books["residual"].gross_returns).sum() > 0
    assert set(built["schedules"]) == {"residual", "raw"}


def test_name_overlap_and_worst_months():
    a = {pd.Timestamp("2020-01-02"): {"X": .5, "Y": .5}, pd.Timestamp("2020-02-03"): {"X": 1.0},
         pd.Timestamp("2020-03-02"): {}}
    b = {pd.Timestamp("2020-01-02"): {"X": .5, "Z": .5}, pd.Timestamp("2020-02-03"): {"Q": 1.0},
         pd.Timestamp("2020-03-02"): {"X": 1.0}}
    o = lr.book_overlap(a, b)
    assert o["fills"] == 2 and o["mean_share_of_first_in_second"] == pytest.approx(0.25)
    assert o["mean_jaccard"] == pytest.approx((1 / 3 + 0.0) / 2)
    assert lr.book_overlap(a, b, start=pd.Timestamp("2020-02-01"))["fills"] == 1
    assert lr.book_overlap({}, b)["mean_jaccard"] is None

    idx = pd.bdate_range("2020-01-01", "2020-06-30")
    base = pd.Series(0.001, index=idx)
    base[idx.month == 3] = -0.01
    base[idx.month == 5] = -0.005
    other = pd.Series(0.002, index=idx)
    w = lr.worst_months(base, other, k=2)
    assert [r["month"] for r in w] == ["2020-03", "2020-05"]
    assert w[0]["other"] > w[0]["base"] and lr.worst_months(pd.Series(dtype=float), other) == []


# ---------------------------------------------------------------------------
# The runner (scripts/lab_backtest.py --study l12)
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _few_wave2_draws(monkeypatch):
    """Three registered draws stand in for the 200 (speed): the read's lottery guard is then
    ``unavailable`` with ``table_registered`` False. ``test_the_read_carries_the_wave2_lottery``
    checks the default path builds the registered table."""
    few = lab_lottery.draw_wave2_strategies()[:3]
    real = bt.wave2_lottery_books
    monkeypatch.setattr(bt, "wave2_lottery_books", lambda *a, **k: real(*a, **{**k, "strategies": few}))


@pytest.fixture()
def env(tmp_path):
    symbols = [f"S{i:02d}" for i in range(N_NAMES)] + ["SPY", "QQQ"]
    fetch = FakeFetch(periods=1500)               # ~5.9 years: enough for 30 months of residual history
    db = _make_db(tmp_path / "quant_platform.db", symbols, fetch.cal)
    exclude = tmp_path / "exclude.txt"
    exclude.write_text("SPY\nQQQ  # an ETF\n", encoding="utf-8")
    FakeHarness.instances = []
    return {"tmp": tmp_path, "db": db, "fetch": fetch, "exclude": exclude, "out": tmp_path / "out"}


def _argv(env, *extra):
    return ["--study", "l12", "--start", "2015-01-01", "--end", "2020-12-31", "--db", str(env["db"]),
            "--exclude-file", str(env["exclude"]), "--output-dir", str(env["out"]), "--n-draws", "300", *extra]


def test_l12_is_registered_with_its_study_file_start_and_coverage_pass():
    assert "l12" in bt.STUDIES and "l12" in bt.COVERAGE_STUDIES
    assert bt.STUDY_FILES["l12"] == "l12_residual_momentum" and bt.DEFAULT_STARTS["l12"] == "2005-01-01"
    assert "l12" not in bt.PRICE_STUDIES and "l12" not in bt.COVERAGE_ONLY_STUDIES
    # Wave 2: outside the m = 8 Holm family and L9's lottery table.
    assert "l12_residual_momentum" not in lab_guards.GUARD_GROUP_FILES
    assert "l12_residual_momentum" in lab_guards.WAVE2_GROUP_FILES
    assert "l12_residual_momentum" not in bt.LOTTERY_GROUP_FILES


def test_coverage_only_prints_membership_and_computes_no_return(env, capsys, monkeypatch):
    def no_returns(*a, **k):
        raise AssertionError("--coverage-only must not simulate a book")

    monkeypatch.setattr(lab_books, "simulate_book", no_returns)
    monkeypatch.setattr(lr, "simulate_book", no_returns)
    code = bt.main(_argv(env, "--coverage-only"), fetch=env["fetch"], harness_cls=FakeHarness)
    out = capsys.readouterr().out
    assert "membership and turnover (no returns computed)" in out
    assert "residual: " in out and "raw: " in out
    assert "Primary" not in out and "Gate" not in out and not FakeHarness.instances
    assert code == 2  # 30 names is short of the 500-name universe
    assert not (env["out"] / "lab_studies").exists()


def test_the_read_compares_residual_with_raw_and_gates_those_two_arms(env, capsys):
    code = bt.main(_argv(env, "--json"), fetch=env["fetch"], harness_cls=FakeHarness)
    rep = json.loads(capsys.readouterr().out)
    assert code == 2
    assert rep["study"] == "l12_residual_momentum" and rep["wave"] == 2
    assert rep["labels"] == {"treatment": "residual", "control": "raw"}
    assert rep["primary"] == "d_t = residual - raw, net daily return"
    d = rep["primary_read"]["d_t"]
    assert d["n"] > 0 and d["start"] >= rep["comparison_start"]
    assert set(rep["gate"]) == {"residual", "raw"}
    assert set(rep["arms"]) == {"residual", "raw", "equal_weight", "control"}
    assert {"residual_vs_equal_weight", "raw_vs_equal_weight", "residual_vs_control", "raw_vs_control",
            "beta_alpha_residual_on_raw", "worst_five_raw_months", "overlap_residual_in_raw"} <= set(rep["exploratory"])
    assert len(rep["exploratory"]["worst_five_raw_months"]) <= 5
    assert rep["subperiod_2015"]["d_t"]["n"] > 0
    assert rep["membership"]["residual"]["fills"] > 0 and rep["membership"]["raw"]["fills"] > 0
    # Both arms hold names from the comparison start (the later arm's first fill).
    assert rep["arms"]["residual"]["start"] >= rep["comparison_start"]
    # The wave-2 guards attach through lab_guards: Holm over L11 to L13 (m = 3), the lottery guard
    # unavailable (no 200-draw input yet), never a fail; the primary metric stays raw d_t.
    g = rep["guards"]
    assert g["wave"] == "wave2" and g["m"] == 3 and "l12_residual_momentum" in g["family"]
    grp = g["groups"]["l12_residual_momentum"]
    assert grp["lottery_status"] == "unavailable" and grp["lottery"]["passes"] is False
    assert rep["primary_read"].get("metric") != "alpha_vs_control"
    assert "guard_status" not in rep
    assert rep["guard_inputs"]["e_t_vs_equal_weight"]["control_sleeve_id"] == "lab/control/equal_weight"
    lot = rep["guard_inputs"]["wave2_lottery"]
    assert lot["metric"] == "alpha_vs_equal_weight" and lot["status"] == "unavailable" and "alphas" not in lot
    assert lot["table"]["n_strategies"] == 3 and lot["table"]["table_registered"] is False
    assert lot["e_t_mean_annualized"] is not None      # residual's alpha against equal weight


def test_text_read_names_the_arms(env, capsys):
    bt.main(_argv(env, "--no-gate"), fetch=env["fetch"])
    out = capsys.readouterr().out
    assert "Primary d_t (residual - raw)" in out and "Sharpe raw" in out


def test_freeze_names_the_study_file(env, capsys, monkeypatch):
    base = ["--study", "l12", "--end", "2020-12-31", "--db", str(env["db"]),
            "--exclude-file", str(env["exclude"]), "--output-dir", str(env["out"]), "--freeze"]
    path = env["out"] / "lab_studies" / "l12_residual_momentum_backtest.json"
    assert bt.main(base + ["--n-draws", "300"], fetch=env["fetch"]) == 1      # a frozen read uses 10,000 draws
    # Freeze safety (2026-12-21): L12 (no fetched inputs) takes the wave-2 argument guard too.
    assert bt.main(base + ["--no-gate"], fetch=env["fetch"]) == 1
    assert bt.main(base + ["--start", "2015-01-01"], fetch=env["fetch"]) == 1
    assert not path.exists()
    # The synthetic read cannot pass the pre-freeze check (3 draws stand in for 200, 30 names);
    # that check has its own tests (tests/test_lab_wave2_freeze_safety.py).
    monkeypatch.setattr(bt, "wave2_freeze_problems", lambda *a, **k: [])
    bt.main(base, fetch=env["fetch"], harness_cls=FakeHarness)
    assert path.exists()
    rep = json.loads(path.read_text())
    assert rep["labels"]["treatment"] == "residual" and rep["guards"]["wave"] == "wave2"


def test_coverage_only_flag_rules(env, capsys):
    assert bt.main(_argv(env, "--coverage-only", "--freeze"), fetch=env["fetch"]) == 1


# ---------------------------------------------------------------------------
# The scheduler entry
# ---------------------------------------------------------------------------

def test_scheduler_entry_shares_the_from2005_bars_and_is_outside_l9():
    assert "l12" in ls.GROUP_ORDER and ls.BARS_FAMILY["l12"] == "from2005"
    assert ls.file_name("l12") == "l12_residual_momentum"


def test_guard_summary_says_unavailable_for_a_missing_entry_and_for_an_unmeasured_lottery():
    assert "unavailable" in ls.guard_summary({}) and "Holm fail" not in ls.guard_summary({})
    g = {"holm": {"passes": True}, "lottery": {"measurable": False, "passes": False}}
    assert ls.guard_summary(g).startswith("Holm pass, lottery unavailable")


def test_a_pass_freezes_l12_without_an_l9_window_and_l9_does_not_wait_for_it(tmp_path):
    from tests.test_lab_scheduler import END, NOW, FakeRunner, _flag

    out = tmp_path / "out"
    runner = FakeRunner(out)
    pushes = []
    s = ls.Scheduler(output_dir=out, cache_dir=tmp_path / "cache", now_utc=NOW, runner=runner,
                     notifier=lambda t, m, p: pushes.append((t, m, p)), candidates_reader=lambda: ["AAA", "BBB"])
    events = s.run_pass()
    name = "l12_residual_momentum"
    assert lab_guards.frozen_path(out, name).exists()
    assert (out / "lab_studies" / f"{name}_coverage.json").exists()          # the coverage pass froze first
    assert (out / "lab_studies" / f"{name}_note.md").exists()
    assert not (out / "lab_studies" / "l9_windows" / f"{name}.json").exists()
    assert name not in [_flag(c, "--lottery-window-for") for c in runner.calls]
    read = [c for c in runner.calls if _flag(c, "--study") == "l12" and "--freeze" in c]
    assert len(read) == 1 and _flag(read[0], "--end") == END
    assert _flag(read[0], "--bars-cache").endswith("from2005_bars_snapshot.pkl")
    assert _flag(read[0], "--guard-window-start") is not None
    note = (out / "lab_studies" / f"{name}_note.md").read_text()
    # Its own Holm family (m = 3); no draw yet. L11 and L13 freeze later in the pass, so the verdict
    # written with L12's note is provisional (freeze safety, 2026-12-21).
    assert "Holm pass [provisional (1 of 3 frozen)], lottery unavailable" in note
    log = [json.loads(x) for x in (out / "lab_studies" / ls.LOG_FILE).read_text().splitlines()]
    # One wave-2 line per wave-2 group frozen in the pass (L11 and L13 joined the scheduler on 2026-12-21).
    assert [x["wave2_guards"]["wave"] for x in log
            if "wave2_guards" in x and x["trigger"].startswith(name)] == ["wave2"]
    assert all(x["guards"]["wave"] == "wave1" for x in log)
    assert any(e.study == "l12" and e.kind == "guards" for e in events)
    # L9's own read still waits only for the m = 8 groups (L2 is cooling), not for L12.
    assert not (out / "lab_studies" / "l9_random_lottery_backtest.json").exists()
    later = ls.Scheduler(output_dir=out, cache_dir=tmp_path / "cache",
                         now_utc=NOW + pd.Timedelta(days=7).to_pytimedelta(), runner=runner,
                         notifier=None, candidates_reader=lambda: ["AAA", "BBB"]).run_pass()
    assert any(e.kind == "lottery_frozen" for e in later if e.study == "l9")


def test_the_scheduler_still_holds_l9_until_every_m8_group_has_read(tmp_path):
    from tests.test_lab_scheduler import NOW, FakeRunner

    out = tmp_path / "out"
    runner = FakeRunner(out, fail={"l5"})
    s = ls.Scheduler(output_dir=out, cache_dir=tmp_path / "cache", now_utc=NOW + pd.Timedelta(days=7).to_pytimedelta(),
                     runner=runner, notifier=None, candidates_reader=lambda: ["AAA"])
    s.run_pass()
    assert lab_guards.frozen_path(out, "l12_residual_momentum").exists()
    assert not lab_guards.frozen_path(out, "l9_random_lottery").exists()



def test_the_read_carries_the_wave2_lottery_on_the_equal_weight_books_universe(env, capsys, monkeypatch):
    # The default path asks for the registered table (no injected strategies) on the read's own
    # universe and bars, and measures against the equal-weight book (lab_README.md 2026-12-17 item 3).
    seen = {}

    def spy(data, control_universe, cost_model, *, strategies=None):
        seen.update(strategies=strategies, universe=control_universe)
        return {s.id: None for s in lab_lottery.draw_wave2_strategies()}

    def fake_block(alpha, books, control, start, end=None):
        seen.update(n=len(books), control=control.name, start=start)
        return {"status": "unavailable", "table": bt.wave2_table_provenance(books)}

    monkeypatch.setattr(bt, "wave2_lottery_books", spy)
    monkeypatch.setattr(bt, "wave2_lottery_block", fake_block)
    bt.main(_argv(env, "--json", "--no-gate"), fetch=env["fetch"])
    rep = json.loads(capsys.readouterr().out)
    assert seen["universe"]["universe"] and seen["universe"]["calendar"] is not None
    assert seen["strategies"] is None and seen["n"] == 200 and seen["control"] == "equal_weight"
    assert seen["start"] == pd.Timestamp(rep["comparison_start"])
    assert rep["guard_inputs"]["wave2_lottery"]["table"]["table_registered"] is True


def test_a_failed_lottery_build_errors_and_never_freezes(env, capsys, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("lottery build failed")

    monkeypatch.setattr(bt, "wave2_lottery_books", boom)
    argv = ["--study", "l12", "--start", "2015-01-01", "--end", "2020-12-31", "--db", str(env["db"]),
            "--exclude-file", str(env["exclude"]), "--output-dir", str(env["out"]), "--no-gate", "--freeze"]
    assert bt.main(argv, fetch=env["fetch"]) == 1
    assert not (env["out"] / "lab_studies" / "l12_residual_momentum_backtest.json").exists()


def test_l12_read_carries_the_exploratory_diagnostics_and_nothing_reads_them(env, capsys, tmp_path):
    # Operator request 2026-12-21 (design review): lottery-null diagnostics only; decides nothing.
    from tests.test_lab_wave2_exploratory import assert_block_is_inert

    bt.main(_argv(env, "--json", "--no-gate"), fetch=env["fetch"])
    rep = json.loads(capsys.readouterr().out)
    diag = rep["exploratory_design_review"]["lottery_null_diagnostics"]
    assert diag["matched_draws"]["reason"] and diag["gross_guard"]["reason"]    # 3 draws: unavailable
    assert diag["matched_draws"]["hold"] == 63 and diag["matched_draws"]["top_n"] == 100
    assert_block_is_inert("l12", rep, tmp_path)


def test_l12_exploratory_failure_leaves_the_read_identical(env, capsys, monkeypatch, tmp_path):
    from tests import test_lab_wave2_exploratory as wx

    few = lab_lottery.draw_wave2_strategies()[:3]
    real = bt.wave2_lottery_books
    monkeypatch.setattr(bt, "wave2_lottery_books", lambda *a, **k: real(*a, **{**k, "strategies": few}))
    code = bt.main(_argv(env, "--json", "--no-gate"), fetch=env["fetch"])
    normal = json.loads(capsys.readouterr().out)
    monkeypatch.setattr(bt, "wave2_lottery_diagnostics", wx.raiser("diag"))
    assert bt.main(_argv(env, "--json", "--no-gate"), fetch=env["fetch"]) == code
    broken = json.loads(capsys.readouterr().out)
    wx.assert_only_the_block_differs(normal, broken)
    assert broken[wx.KEY]["lottery_null_diagnostics"] == wx.unavailable("diag")
    wx.assert_block_is_inert("l12", broken, tmp_path)
