"""validation/lab_paper_reads.py: the four fidelity tests on made-up numbers, just inside and just outside each limit
(docs/experiments/lab_README.md, note of 2026-12-27). No file, database or network."""
from __future__ import annotations

import math
import statistics
from datetime import datetime, timedelta

import pytest

from execution import lab_sleeves
from execution.cost_model import TieredCostModel
from validation import lab_books
from validation import lab_paper_reads as lpr

T0 = datetime(2027, 1, 4, 15)


def order(sym, side, qty, hours=0, price=100.0):
    return {"symbol": sym, "side": side, "filled_qty": qty, "price": price, "ts": T0 + timedelta(hours=hours)}


def plan(nav=5000.0, prices=None, target_qty=None):
    return {"nav": nav, "prices": prices or {"A": 100.0, "B": 50.0}, "target_qty": target_qty or {"A": 25.0, "B": 50.0}}


def reb(held, *, weights=None, cash=(), day="2027-01-04", **kw):
    return lpr.Rebalance(day, weights or {"A": 0.5, "B": 0.5}, plan(**kw), held, cash)


# -- quantities -------------------------------------------------------------

def test_holdings_follow_fills_and_splits_in_time_order():
    orders = [order("A", "buy", 10), order("A", "sell", 5, 48), order("B", "buy", 3, 1), order("B", "sell", 3, 2)]
    splits = [{"symbol": "A", "delta": 10.0, "ts": T0 + timedelta(hours=24)}]
    assert lpr.holdings_at(orders, splits, T0 + timedelta(hours=1)) == {"A": 10.0, "B": 3.0}
    assert lpr.holdings_at(orders, splits, T0 + timedelta(hours=30)) == {"A": 20.0}
    assert lpr.holdings_at(orders, splits) == {"A": 15.0}


@pytest.mark.parametrize("bad", [{"filled_qty": None}, {"filled_qty": float("nan")}, {"side": "short"}])
def test_an_unusable_order_raises_instead_of_being_skipped(bad):
    with pytest.raises(ValueError):
        lpr.holdings_at([{**order("A", "buy", 1), **bad}], [])


def test_a_split_without_quantities_raises():
    with pytest.raises(ValueError):
        lpr.holdings_at([order("A", "buy", 1)], [{"symbol": "A", "delta": None, "ts": T0}])


def test_mismatch_names_every_difference():
    assert lpr.holdings_mismatch({"A": 10.0, "B": 1.0}, {"A": 10.0 + 1e-7, "C": 2.0}) == ["B", "C"]
    assert lpr.holdings_mismatch({"A": 1.0}, {"A": float("nan")}) == ["A"]


# -- overlap ----------------------------------------------------------------

def test_overlap_known_answers():
    assert lpr.rebalance_overlap(reb({"A": 25.0, "B": 50.0})) == pytest.approx(1.0)
    # A at 40%, B at 50%: shared 0.9 over the larger book, 1.0.
    assert lpr.rebalance_overlap(reb({"A": 20.0, "B": 50.0})) == pytest.approx(0.9)
    # A name outside the target makes the live book the larger one.
    r = reb({"A": 25.0, "B": 50.0, "C": 10.0}, prices={"A": 100.0, "B": 50.0, "C": 50.0})
    assert lpr.rebalance_overlap(r) == pytest.approx(1.0 / 1.1)


def test_half_invested_books_are_compared_on_what_is_invested():
    r = reb({"A": 12.5, "B": 25.0}, weights={"A": 0.25, "B": 0.25})
    assert lpr.rebalance_overlap(r) == pytest.approx(1.0)
    r = reb({"A": 12.5}, weights={"A": 0.25, "B": 0.25})
    assert lpr.rebalance_overlap(r) == pytest.approx(0.5)  # the cash both hold hides nothing


def test_an_all_cash_target_matches_only_an_empty_book():
    assert lpr.rebalance_overlap(lpr.Rebalance("2027-01-04", {}, plan(), {})) == 1.0
    assert lpr.rebalance_overlap(lpr.Rebalance("2027-01-04", {}, plan(), {"A": 5.0})) == 0.0


def test_a_held_name_without_a_plan_price_matches_nothing():
    half = {"A": 0.5}
    r = lpr.Rebalance("2027-01-04", half, plan(), {"A": 25.0, "Z": 50.0}, (), {"Z": 10.0})  # Z: $500 of $5,000
    assert lpr.rebalance_overlap(r) == pytest.approx(0.5 / 0.6)
    r = lpr.Rebalance("2027-01-04", {"A": 0.5, "Z": 0.1}, plan(), {"A": 25.0, "Z": 50.0}, (), {"Z": 10.0})
    assert lpr.rebalance_overlap(r) == pytest.approx(0.5 / 0.6)
    with pytest.raises(ValueError, match="no price"):
        lpr.rebalance_overlap(lpr.Rebalance("2027-01-04", half, plan(), {"A": 25.0, "Z": 50.0}))


def test_overlap_must_be_above_95_percent_on_every_rebalance():
    good = reb({"A": 25.0, "B": 50.0})
    at = reb({"A": 22.5, "B": 50.0}, day="2027-02-01")      # exactly 0.95
    over = reb({"A": 22.51, "B": 50.0}, day="2027-02-01")
    assert lpr.overlap_test([good, over])["passes"] is True
    res = lpr.overlap_test([good, at])
    assert res["passes"] is False and res["below"] == ["2027-02-01"]


def test_a_target_that_never_got_a_plan_is_an_overlap_of_zero():
    res = lpr.overlap_test([lpr.Rebalance("2027-01-04", {"A": 1.0})])
    assert res["passes"] is False and res["value"] == 0.0 and res["missed"] == ["2027-01-04"]


def test_no_rebalance_is_not_measurable():
    assert lpr.overlap_test([])["passes"] is None and lpr.cash_test([])["passes"] is None


def test_a_plan_without_a_nav_raises():
    with pytest.raises(ValueError):
        lpr.rebalance_overlap(reb({"A": 1.0}, nav=float("nan")))


# -- cash -------------------------------------------------------------------

def test_cash_limit_is_the_runners_own():
    assert lpr.CASH_SHORT_MAX == lab_sleeves.CASH_LIMITED_TOL_FRAC


def test_leftovers_up_to_half_a_percent_are_not_a_skip():
    # B is short 0.5 shares x $50 = $25 = 0.5% of $5,000.
    assert lpr.cash_test([reb({"A": 25.0, "B": 49.5}, cash=("B",))])["passes"] is True
    assert lpr.cash_test([reb({"A": 25.0, "B": 49.49}, cash=("B",))])["passes"] is False


def test_only_names_that_ran_short_of_cash_count():
    r = reb({"A": 25.0}, cash=())
    assert lpr.cash_test([r])["passes"] is True and lpr.overlap_test([r])["passes"] is False


def test_the_shortfall_adds_up_across_names():
    res = lpr.cash_test([reb({"A": 24.85, "B": 49.7}, cash=("A", "b"))])  # $15 + $15
    assert res["value"] == pytest.approx(0.006) and res["passes"] is False


def test_a_name_bought_past_its_target_does_not_offset_another():
    r = reb({"A": 30.0, "B": 49.0}, cash=("A", "B"))
    assert lpr.rebalance_cash_short(r) == pytest.approx(0.01)


# -- tracking error ---------------------------------------------------------

def series(errors, rep=0.001):
    days = [f"d{i:03d}" for i in range(len(errors) + 1)]
    navs, nav = {days[0]: 5000.0}, 5000.0
    for d, e in zip(days[1:], errors):
        nav *= 1 + rep + e
        navs[d] = nav
    return navs, {d: rep for d in days}, days


def test_tracking_error_equals_the_plain_formula_without_gaps():
    errs = [0.0005 * math.sin(i) for i in range(60)]
    navs, rep, days = series(errs)
    res = lpr.tracking_error_test(navs, rep, days)
    assert res["value"] == pytest.approx(statistics.stdev(errs) * math.sqrt(252), rel=1e-9) and res["n"] == 60


@pytest.mark.parametrize("te,passes", [(0.0199, True), (0.0201, False)])
def test_tracking_error_limit(te, passes):
    n = 60
    unit = [1.0 if i % 2 else -1.0 for i in range(n)]
    k = te / math.sqrt(252) / statistics.stdev(unit)
    navs, rep, days = series([k * u for u in unit])
    res = lpr.tracking_error_test(navs, rep, days)
    assert res["value"] == pytest.approx(te, rel=1e-6) and res["passes"] is passes


def test_a_constant_difference_is_no_tracking_error():
    navs, rep, days = series([0.0001] * 50)
    assert lpr.tracking_error_test(navs, rep, days)["value"] == pytest.approx(0.0, abs=1e-9)


def test_a_missing_mark_joins_its_neighbours_and_is_never_filled():
    navs, rep, days = series([0.0001] * 50)
    for d in (days[10], days[11], days[30]):
        del navs[d]
    res = lpr.tracking_error_test(navs, rep, days)
    assert res["n"] == 47 and res["missing_marks"] == [days[10], days[11], days[30]]
    # Same drift every session, so a correct span weighting still finds (almost) none.
    assert res["value"] < 1e-4 and res["passes"] is True


def test_a_long_gap_is_weighted_by_its_sessions():
    """Independent daily errors: the value must match the weighted formula worked out by hand here."""
    errs = [0.001 * math.sin(3 * i) for i in range(60)]
    navs, rep, days = series(errs, rep=0.0)
    for d in days[20:29]:
        del navs[d]
    marks = [d for d in days if d in navs]
    e = [(navs[b] / navs[a] - 1, days.index(b) - days.index(a)) for a, b in zip(marks, marks[1:])]
    m = sum(x for x, _ in e) / 60
    want = math.sqrt(sum((x - k * m) ** 2 / k for x, k in e) / (len(e) - 1) * 252)
    unweighted = math.sqrt(sum((x - k * m) ** 2 for x, k in e) / (len(e) - 1) * 252)
    got = lpr.tracking_error_test(navs, rep, days)["value"]
    assert got == pytest.approx(want, rel=1e-9) and abs(got - unweighted) > 1e-6


def test_too_few_observations_is_waiting_not_passing():
    navs, rep, days = series([0.0] * (lpr.MIN_OBSERVATIONS - 1))
    res = lpr.tracking_error_test(navs, rep, days)
    assert res["passes"] is None and res["value"] is None and "39 of the 40" in res["reason"]
    navs, rep, days = series([0.0] * lpr.MIN_OBSERVATIONS)
    assert lpr.tracking_error_test(navs, rep, days)["passes"] is True


@pytest.mark.parametrize("bad", [None, float("nan")])
def test_a_missing_replay_day_is_not_measurable(bad):
    navs, rep, days = series([0.0] * 50)
    rep[days[20]] = bad
    res = lpr.tracking_error_test(navs, rep, days)
    assert res["passes"] is None and days[20] in res["reason"]


# -- cost -------------------------------------------------------------------

def test_charged_cost_is_both_legs_plus_open_entry_fees():
    # Bought 10 at 100 ($1 fee), sold at 110 ($2 fee): booked P&L 97, so 3 was charged.
    closed = [{"symbol": "A", "qty": 10, "entry_price": 100, "exit_price": 110, "realized_pnl": 97.0}]
    assert lpr.charged_cost(closed, [0.5, 0.25]) == pytest.approx(3.75)


@pytest.mark.parametrize("closed,fees", [([], [None]), ([], [float("nan")]),
                                         ([{"symbol": "A", "qty": 1, "entry_price": None, "exit_price": 1, "realized_pnl": 0}], [])])
def test_unknown_fees_raise_instead_of_counting_as_zero(closed, fees):
    with pytest.raises(ValueError):
        lpr.charged_cost(closed, fees)


def test_the_estimate_is_what_the_replay_charges():
    model = TieredCostModel()
    orders = [order("A", "buy", 7.5, price=80.0), order("B", "sell", 3.0, price=40.0)]
    want = sum(lab_books._trade_bps(model, o["side"], o["filled_qty"] * o["price"], o["price"]) / 1e4 * o["filled_qty"] * o["price"]
               for o in orders)
    assert lpr.estimated_cost(orders, model) == pytest.approx(want, rel=1e-12)


def test_a_fill_at_the_real_bid_or_ask_has_no_spread_in_the_estimate():
    model = TieredCostModel()
    o = {**order("A", "sell", 10), "spread_paid": True}
    assert lpr.estimated_cost([o], model) == model.calculate_cost("sell", 10, 100.0, spread_paid=True)["total_dollars"]
    assert lpr.estimated_cost([o], model) < lpr.estimated_cost([order("A", "sell", 10)], model)


@pytest.mark.parametrize("charged,passes", [(0.49, False), (0.5, True), (1.5, True), (1.51, False)])
def test_cost_limits(charged, passes):
    assert lpr.cost_test(charged, 1.0, 5)["passes"] is passes


def test_cost_without_trades_or_estimate_is_not_measurable():
    assert lpr.cost_test(0.0, 0.0, 0)["passes"] is None
    assert lpr.cost_test(1.0, 0.0, 3)["passes"] is None
    assert lpr.cost_test(float("nan"), 1.0, 3)["passes"] is None


# -- the group --------------------------------------------------------------

def tests_for(**over):
    return {t: {"passes": over.get(t, True), "reason": "r"} for t in lpr.TESTS}


def test_every_sleeve_must_pass_every_test():
    assert lpr.group_verdict({"a": tests_for(), "b": tests_for()})["passes"] is True
    v = lpr.group_verdict({"a": tests_for(), "b": tests_for(cost=False)})
    assert v["passes"] is False and v["failed"] == ["b cost: r"]


def test_unmeasured_beats_failed_and_empty_never_passes():
    assert lpr.group_verdict({"a": tests_for(cost=False, overlap=None)})["passes"] is None
    assert lpr.group_verdict({})["passes"] is None
    assert lpr.group_verdict({"a": {}})["passes"] is None
