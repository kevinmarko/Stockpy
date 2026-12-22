"""Pins on wave 3's shared read and runners (L14 to L16) that a review found no test held.

Which book is the treatment in d_t and in guard B, the as-traded prices the arm books are costed
at, the FMP job reaching the dividends call, the 2015+ sub-period's start, and the refusal of an
empty universe. Synthetic data only: no network, no real bar, no real read. The panels and fakes
are ``tests/test_lab_wave3_runners.py``'s.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from data import fmp_client
from execution.cost_model import TieredCostModel
from scripts import lab_backtest as bt
from tests import test_lab_wave3_runners as w3r
from tests.test_lab_wave3_runners import ARMS, NAMES, SECTORS, STUDIES

# Fixtures of the runners' tests, used here by name.
w3, small, admits = w3r.w3, w3r.small, w3r.admits

DRAWS = 200
RUN = {"l14": "run_l14", "l15": "run_l15", "l16": "run_l16"}
BUILDER = {"l14": ("lab_sector_reversal", "build_l14_books"),
           "l15": ("lab_earnings_cycle", "build_l15_books"),
           "l16": ("lab_dividend_month", "build_l16_books")}
SIDE_BOOK = {"l15": "left_out", "l16": "not_predicted"}


@pytest.fixture(scope="module")
def panel():
    return w3r._panel()


def _data(panel, adj_divisor=1.0):
    close, vol, reports, divs = panel
    # A lower adjusted close leaves returns and the universe (raw close x volume) as they were.
    data = {"adj_close": close / adj_divisor, "raw_close": close, "raw_volume": vol}
    return data, {"l14": SECTORS, "l15": reports, "l16": divs}


def _run_runner(study, data, events):
    u = bt.price_universe(data, ["SPY"], None)
    return getattr(bt, RUN[study])(data, u, events[study], TieredCostModel(), n_draws=DRAWS)


# ---------------------------------------------------------------------------
# Which book is the treatment
# ---------------------------------------------------------------------------

def _book(name, returns):
    idx = returns.index
    return bt.lab_books.BookResult(name, returns, returns + 0.0001, pd.Series(0.0001, index=idx),
                                   pd.Series(1.0, index=idx), pd.Series(dtype=float, index=idx[:0]))


def _planted(study, cal, edge):
    """Treatment = control + ``edge`` (a daily series or number) + a little noise; equal weight
    shares part of the control, so the two arms' alphas against it are far apart."""
    rng = np.random.default_rng(7)

    def noise(scale):
        return pd.Series(rng.normal(0.0, scale, len(cal)), index=cal)

    ew = noise(0.01)
    c = 0.7 * ew + noise(0.004)
    t = c + edge + noise(0.001)
    trt, ctl = ARMS[study]
    books = {trt: _book(trt, t), ctl: _book(ctl, c), "equal_weight": _book("equal_weight", ew),
             "control": _book("control", noise(0.01))}
    if study in SIDE_BOOK:
        books[SIDE_BOOK[study]] = _book(SIDE_BOOK[study], noise(0.01))
    return books


def _planted_read(study, panel, monkeypatch, books, t0):
    """The real runner and its real coverage, with ``books`` standing in for the built ones."""
    seen = {}
    built = {"books": books, "comparison_start": t0, "schedules": {a: {} for a in books}}
    module, name = BUILDER[study]
    monkeypatch.setattr(getattr(bt, module), name, lambda *a, **k: built)
    monkeypatch.setattr(bt, "wave2_lottery_books", lambda *a, **k: {})

    def block(group_alpha, lot_books, control, start, *a, **k):
        seen.update(alpha=group_alpha, control=control, start=start)
        return {"status": "stub"}

    monkeypatch.setattr(bt, "wave2_lottery_block", block)
    monkeypatch.setattr(bt, "wave2_lottery_diagnostics", lambda *a, **k: {})
    data, events = _data(panel)
    report = _run_runner(study, data, events)
    assert report["stop"]["triggered"] is False
    return report, seen


def _diff(books, study, start):
    trt, ctl = ARMS[study]
    return (books[trt].returns - books[ctl].returns).loc[start:]


@pytest.mark.parametrize("study", STUDIES)
def test_the_primary_is_treatment_minus_control_with_its_sign(small, panel, monkeypatch, study):
    cal = panel[0].index
    books, t0 = _planted(study, cal, 0.002), cal[300]
    report, _ = _planted_read(study, panel, monkeypatch, books, t0)
    d = _diff(books, study, t0)
    assert d.mean() > 0.0015  # the planted difference
    primary = report["primary_read"]
    assert primary["d_t"]["n"] == len(d)
    assert primary["d_t"]["mean_daily"] == pytest.approx(d.mean(), rel=1e-12)
    assert primary["d_t"]["mean_annualized"] == pytest.approx(d.mean() * 252, rel=1e-12)
    assert primary["d_t"]["p_better"] < 0.05 and primary["d_t"]["p_worse"] > 0.95
    assert primary["sharpe_treatment"] > primary["sharpe_control"]
    gross = report["exploratory"]["gross_d_t"]["d_t"]
    assert gross["mean_daily"] == pytest.approx(d.mean(), rel=1e-9) and gross["p_better"] < 0.05


@pytest.mark.parametrize("study", STUDIES)
def test_guard_b_is_given_the_treatments_alpha_against_equal_weight(small, panel, monkeypatch, study):
    cal = panel[0].index
    books, t0 = _planted(study, cal, 0.002), cal[300]
    report, seen = _planted_read(study, panel, monkeypatch, books, t0)
    trt, ctl = ARMS[study]
    ew = books["equal_weight"].returns.loc[t0:]

    def alpha(arm):
        r = books[arm].returns.loc[t0:]
        _beta, intercept = np.polyfit(ew.to_numpy(), r.to_numpy(), 1)
        return intercept * 252

    assert alpha(trt) - alpha(ctl) > 0.3  # the two are far apart
    assert seen["alpha"] == pytest.approx(alpha(trt), rel=1e-9)
    assert seen["control"] is books["equal_weight"] and seen["start"] == t0
    assert report["guard_inputs"]["wave2_lottery"] == {"status": "stub"}


# ---------------------------------------------------------------------------
# The 2015+ sub-period
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("study", STUDIES)
def test_the_subperiod_starts_at_the_first_session_of_2015(small, panel, monkeypatch, study):
    cal = pd.bdate_range("2013-01-02", "2016-12-30")
    edge = pd.Series(np.where(cal < pd.Timestamp("2015-01-01"), 0.004, 0.001), index=cal)
    books, t0 = _planted(study, cal, edge), cal[20]
    report, _ = _planted_read(study, panel, monkeypatch, books, t0)
    full, sub = report["primary_read"], report["subperiod_2015"]
    d = _diff(books, study, "2015-01-01")
    assert sub["d_t"]["start"] == str(cal[cal >= "2015-01-01"][0].date())
    assert sub["d_t"]["n"] == len(d) < full["d_t"]["n"] == len(_diff(books, study, t0))
    assert sub["years"] == pytest.approx(len(d) / 252) and sub["years"] < full["years"]
    assert sub["d_t"]["mean_daily"] == pytest.approx(d.mean(), rel=1e-12)


@pytest.mark.parametrize("study", STUDIES)
def test_a_read_starting_after_2015_has_its_subperiod_from_its_own_start(small, panel, monkeypatch, study):
    cal = pd.bdate_range("2013-01-02", "2017-12-29")
    books = _planted(study, cal, 0.001)  # the books also have returns from 2015 up to t0
    t0 = cal[cal >= "2016-03-01"][0]
    report, _ = _planted_read(study, panel, monkeypatch, books, t0)
    sub = report["subperiod_2015"]
    assert sub["d_t"]["start"] == str(t0.date()) == report["comparison_start"]
    assert sub["d_t"]["n"] == len(_diff(books, study, t0)) == report["primary_read"]["d_t"]["n"]


# ---------------------------------------------------------------------------
# The as-traded prices price the arm books' trades
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("study", STUDIES)
def test_the_arm_books_are_costed_at_the_as_traded_close(small, panel, monkeypatch, study):
    # The model's only price-dependent term in basis points is the per-share TAF on sells.
    data, events = _data(panel, adj_divisor=50.0)
    got = {}

    def capture(report, data_, u, built, *a, **k):
        got.update(built, cal=u["calendar"])
        return report

    monkeypatch.setattr(bt, "_wave3_read", capture)
    _run_runner(study, data, events)
    cal = got["cal"]
    for arm in ARMS[study]:
        def costs(trade_prices, name=arm):
            return bt.lab_books.simulate_book(name, data["adj_close"].reindex(cal), got["schedules"][name],
                                              TieredCostModel(), bt.SLEEVE_CASH, trade_prices).costs

        at_raw, at_adjusted = costs(data["raw_close"].reindex(cal)), costs(None)
        assert at_adjusted.sum() > 1.05 * at_raw.sum() > 0  # the two prices give different costs
        pd.testing.assert_series_equal(got["books"][arm].costs, at_raw, check_names=False, rtol=1e-10, atol=0)


# ---------------------------------------------------------------------------
# The FMP job reaches the dividends call
# ---------------------------------------------------------------------------

@pytest.fixture()
def jobs_seen(monkeypatch):
    seen = []

    def dividends(symbol, limit=None, *, job=None):
        seen.append((symbol, job))
        return [{"symbol": symbol, "date": "2006-01-04"}]

    monkeypatch.setattr(fmp_client, "dividends", dividends)
    return seen


def test_the_dividends_fetch_passes_its_job_to_the_client(jobs_seen):
    job = object()
    assert bt.fmp_fetch_dividends("S00", job=job) == [{"symbol": "S00", "date": "2006-01-04"}]
    assert bt.fmp_fetch_dividends("S01") == [{"symbol": "S01", "date": "2006-01-04"}]
    assert jobs_seen == [("S00", job), ("S01", None)]


def test_l16s_loader_hands_the_admitted_job_to_the_real_client_call(admits, jobs_seen):
    out = bt.load_l16_dividends(NAMES[:2], w3r.END)
    assert out["stats"]["failed"] == 0
    assert jobs_seen == [(NAMES[0], admits["job"]), (NAMES[1], admits["job"])]


# ---------------------------------------------------------------------------
# An empty universe freezes no coverage
# ---------------------------------------------------------------------------

def test_the_input_check_names_an_empty_universe():
    u = {"calendar": pd.bdate_range("2004-01-02", periods=5), "members": []}
    assert bt.wave3_input_problems({}, u, "2004-01-01") == ["no universe member"]
    assert bt.wave3_input_problems({}, {**u, "members": ["S00"]}, "2004-01-01") == []


@pytest.mark.parametrize("study", STUDIES)
def test_coverage_of_an_empty_universe_is_refused(w3, capsys, study):
    w3["exclude"].write_text("\n".join(NAMES + ["SPY", "QQQ"]) + "\n", encoding="utf-8")
    assert w3r._run(w3, study, "--coverage-only") == bt.FREEZE_REFUSED_EXIT
    out = w3r._json(capsys)
    assert out["coverage_refused"] is True and "no universe member" in out["reasons"]
