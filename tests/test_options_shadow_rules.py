"""Known-answer tests for the O1 rules (execution/options_shadow_rules.py)."""
from __future__ import annotations

from datetime import date

import pytest

from data.option_symbols import black_scholes_price
from execution import options_shadow_rules as r

TODAY = date(2027, 1, 4)
FEB = date(2027, 2, 19)  # third Friday, 46 DTE
JAN = date(2027, 1, 15)  # 11 DTE
RATE = 0.045
NAN = float("nan")


def q(expiry, strike, bid, ask, right="P"):
    return {"expiry": expiry, "strike": strike, "right": right, "bid": bid, "ask": ask}


def priced(expiry, strike, today=TODAY, spot=700.0, sigma=0.18, half=0.01):
    mid = black_scholes_price(spot, strike, (expiry - today).days / 365.0, sigma, "put", RATE)
    return q(expiry, strike, round(mid - half, 4), round(mid + half, 4))


def snap(quotes, spot=700.0, bid=699.9, ask=700.1):
    return {"id": 1, "underlying_price": spot, "underlying_bid": bid, "underlying_ask": ask,
            "quotes": list(quotes)}


@pytest.mark.parametrize("bid,ask,ok", [
    (1.0, 1.1, True), (1.0, 1.0, True), (0.0, 0.1, False), (1.0, 0.0, False), (1.2, 1.1, False),
    (NAN, 1.0, False), (1.0, NAN, False), (None, 1.0, False), (1.0, float("inf"), False), (-1.0, 1.0, False),
])
def test_usable_sell(bid, ask, ok):
    assert r.usable_sell(bid, ask) is ok


def test_buy_to_close_needs_only_an_ask():
    assert r.usable_buy_to_close(0.05)
    for bad in (0.0, -1.0, NAN, None):
        assert not r.usable_buy_to_close(bad)


@pytest.mark.parametrize("right", ["P", "C"])
def test_implied_delta_known_answer(right):
    # spot=strike=100, t=1, sigma=0.2, r=0: d1 = 0.1, N(0.1) = 0.539828
    mid = black_scholes_price(100, 100, 1.0, 0.2, "call" if right == "C" else "put", 0.0)
    got = r.implied_delta(100, 100, 1.0, mid, right, 0.0)
    assert got == pytest.approx(0.539828 if right == "C" else -0.460172, abs=1e-5)


def test_implied_delta_unsolvable_is_none():
    assert r.implied_delta(100, 150, 0.1, 1.0, "P", 0.0) is None  # below intrinsic
    assert r.implied_delta(100, 100, 0.0, 1.0, "P", 0.0) is None
    assert r.implied_delta(100, 100, 1.0, NAN, "P", 0.0) is None
    assert r.implied_delta(100, 100, 1.0, 200.0, "P", 0.0) is None


def test_monthly_expiry_including_a_holiday_third_friday():
    assert r.is_monthly_expiry(FEB)
    assert not r.is_monthly_expiry(date(2027, 2, 12))
    # 2025-04-18 (Good Friday) is the third Friday: the Thursday is the monthly.
    assert r.is_monthly_expiry(date(2025, 4, 17))
    assert not r.is_monthly_expiry(date(2025, 4, 18))
    # 2027-06-18 is the Juneteenth holiday observed.
    assert r.is_monthly_expiry(date(2027, 6, 17))


def test_pick_put_highest_strike_at_or_below_spot_nearest_30_dte():
    today = date(2027, 1, 20)  # Feb 19 = 30 DTE, Mar 19 = 58
    mar = date(2027, 3, 19)
    s = snap([priced(FEB, k, today) for k in (695.0, 700.0, 705.0)] + [priced(mar, 700.0, today),
             priced(date(2027, 2, 12), 700.0, today)])
    pick = r.pick_put(s, today, RATE)
    assert (pick.expiry, pick.short_strike) == (FEB, 700.0)
    assert pick.short_bid == s["quotes"][1]["bid"] and -0.6 < pick.short_delta < -0.35


def test_pick_put_refusals():
    assert r.pick_put(snap([priced(JAN, 700.0)]), TODAY, RATE).reason == "no_monthly_expiry"
    # 46 DTE is outside 21..45
    assert r.pick_put(snap([priced(FEB, 700.0)]), TODAY, RATE).reason == "no_monthly_expiry"
    day = date(2027, 1, 20)
    for bad in (q(FEB, 700.0, 0.0, 5.0), q(FEB, 700.0, 6.0, 5.0), q(FEB, 700.0, NAN, 5.0)):
        # no substitute strike is taken
        assert r.pick_put(snap([bad, priced(FEB, 695.0, day)]), day, RATE).reason == "unusable_short_quote"
    assert r.pick_put(snap([priced(FEB, 705.0, day)]), day, RATE).reason == "no_strike_at_or_below_spot"
    assert r.pick_put(snap([priced(FEB, 700.0, day)], bid=None), day, RATE).reason == "no_underlying_price"


def _chain(today):
    return [priced(FEB, float(k), today) for k in range(640, 705, 5)]


def test_pick_spread_short_near_30_delta_long_five_lower():
    day = date(2027, 1, 13)  # 37 DTE
    pick = r.pick_spread(snap(_chain(day)), day, RATE)
    assert pick.long_strike == pick.short_strike - 5.0
    assert 0.20 <= abs(pick.short_delta) <= 0.40
    by_strike = {x["strike"]: x for x in _chain(day)}
    assert pick.short_bid == by_strike[pick.short_strike]["bid"]
    assert pick.long_ask == by_strike[pick.long_strike]["ask"]
    assert pick.credit == pytest.approx(pick.short_bid - pick.long_ask) and pick.credit > 0
    assert pick.net_delta == pytest.approx(abs(pick.short_delta) - abs(pick.long_delta))
    others = [abs(abs(r.implied_delta(700, k, 37 / 365, (x["bid"] + x["ask"]) / 2, "P", RATE)) - 0.3)
              for k, x in by_strike.items()]
    assert abs(abs(pick.short_delta) - 0.3) == pytest.approx(min(others), abs=1e-6)


def test_pick_spread_refusals():
    day = date(2027, 1, 13)
    short = r.pick_spread(snap(_chain(day)), day, RATE).short_strike
    chain = [x for x in _chain(day) if x["strike"] != short - 5]
    assert r.pick_spread(snap(chain), day, RATE).reason == "long_strike_missing"
    # at spot 704 the short strike is just under 0.30, so the long leg does not bracket it
    at_704 = dict(spot=704.0, bid=703.9, ask=704.1)
    short_704 = r.pick_spread(snap(_chain(day), **at_704), day, RATE).short_strike
    chain = [dict(x, bid=0.0) if x["strike"] == short_704 - 5 else x for x in _chain(day)]
    assert r.pick_spread(snap(chain, **at_704), day, RATE).reason == "unusable_long_quote"
    wide = [dict(x, ask=x["ask"] + 50) if x["strike"] == short - 5 else x for x in _chain(day)]
    assert r.pick_spread(snap(wide), day, RATE).reason in {"no_credit_after_fees", "delta_unsolvable"}
    far = [priced(FEB, float(k), day) for k in (625, 630)]
    assert r.pick_spread(snap(far), day, RATE).reason == "no_short_delta_in_range"
    assert r.pick_spread(snap(_chain(TODAY)), TODAY, RATE).reason == "no_monthly_expiry"  # 46 DTE


def test_later_snapshots_never_change_an_earlier_pick():
    day = date(2027, 1, 13)
    s = snap(_chain(day))
    before = (r.pick_put(s, day, RATE), r.pick_spread(s, day, RATE))
    later = date(2027, 1, 14)
    mutated = snap([dict(x, bid=x["bid"] * 3, ask=x["ask"] * 3) for x in _chain(later)], spot=640.0)
    r.pick_put(mutated, later, RATE)
    r.pick_spread(mutated, later, RATE)
    assert (r.pick_put(s, day, RATE), r.pick_spread(s, day, RATE)) == before


def _put_trade(**over):
    return {"arm": "put", "entry_session": TODAY, "expiry": FEB, "short_strike": 700.0,
            "long_strike": None, "entry_credit": 5.0, "entry_fees": 0.65, "control_shares": 50.0,
            "control_entry_price": 700.0, **over}


def _spread_trade(**over):
    return _put_trade(arm="spread", short_strike=680.0, long_strike=675.0, entry_credit=1.2,
                      entry_fees=1.30, control_shares=8.0, **over)


@pytest.mark.parametrize("close,pnl", [(710.0, 499.35), (690.0, -500.65), (700.0, 499.35)])
def test_put_settlement(close, pnl):
    f = r.settle(_put_trade(), close, [])
    assert f["option_pnl"] == pytest.approx(pnl)
    assert f["control_pnl"] == pytest.approx(50 * (close - 700.0))
    assert f["option_pnl_pct"] == pytest.approx(100 * pnl / 70000)
    assert f["exit_fees"] == 0.0 and f["settle_close"] == close and f["exit_session"] == FEB


@pytest.mark.parametrize("close,pnl", [
    (690.0, 118.70),   # both out of the money
    (677.0, -181.30),  # only the short leg in the money
    (660.0, -381.30),  # both in: the full $5 width
])
def test_spread_settlement(close, pnl):
    f = r.settle(_spread_trade(), close, [])
    assert f["option_pnl"] == pytest.approx(pnl)
    assert f["option_pnl_pct"] == pytest.approx(100 * pnl / 500)


def test_settle_counts_dividends_only_after_entry_through_exit():
    divs = [(TODAY, 1.0), (date(2027, 1, 5), 2.0), (FEB, 3.0), (date(2027, 2, 22), 4.0)]
    f = r.settle(_put_trade(), 700.0, divs)
    assert f["dividends_per_share"] == 5.0 and f["dividends_cash"] == 250.0
    assert f["control_pnl"] == pytest.approx(250.0)


def _exit_snap(short_ask, long_bid, short_bid=None, long_ask=None, expiry=FEB):
    return snap([q(expiry, 680.0, NAN if short_bid is None else short_bid, short_ask),
                 q(expiry, 675.0, long_bid, long_bid + 0.05 if long_ask is None else long_ask)],
                bid=710.0, ask=710.2)


def test_spread_holds_then_takes_half_profit():
    assert r.spread_exit(_spread_trade(), _exit_snap(2.0, 1.0), date(2027, 1, 5)) is None  # debit 1.0
    fields = r.spread_exit(_spread_trade(), _exit_snap(1.6, 1.0), date(2027, 1, 5))([])  # debit 0.6
    assert fields["exit_reason"] == "profit_50"
    assert fields["option_pnl"] == pytest.approx((1.2 - 0.6) * 100 - 2.60)
    assert fields["control_exit_price"] == 710.0
    assert fields["control_pnl"] == pytest.approx(8 * 10.0)
    assert (fields["exit_short_ask"], fields["exit_long_bid"]) == (1.6, 1.0)


def test_spread_time_exit_at_21_dte_comes_first():
    day = date(2027, 1, 29)  # 21 DTE
    assert r.spread_exit(_spread_trade(), _exit_snap(1.6, 1.0), day)([])["exit_reason"] == "time_21dte"
    assert r.spread_exit(_spread_trade(), _exit_snap(3.0, 1.0), day)([])["exit_reason"] == "time_21dte"
    assert r.spread_exit(_spread_trade(), _exit_snap(3.0, 1.0), date(2027, 1, 28)) is None


@pytest.mark.parametrize("snapshot,reason", [
    (_exit_snap(NAN, 1.0), "unusable_short_quote"),
    (_exit_snap(0.0, 1.0), "unusable_short_quote"),
    (_exit_snap(1.6, 0.0), "unusable_long_quote"),
    (_exit_snap(1.6, 1.0, long_ask=0.5), "unusable_long_quote"),
    (_exit_snap(0.5, 1.0), "inverted_spread_quotes"),
    (snap([]), "held_leg_not_quoted"),
])
def test_spread_exit_unpriceable(snapshot, reason):
    assert r.spread_exit(_spread_trade(), snapshot, date(2027, 1, 29)).reason == reason


def test_build_trade_control_bought_at_the_ask():
    day = date(2027, 1, 13)
    s = snap(_chain(day))
    pick = r.pick_spread(s, day, RATE)
    row = r.build_trade(pick, s, day)
    assert row["control_entry_price"] == 700.1 and row["entry_fees"] == 1.30
    assert row["control_shares"] == pytest.approx(100 * pick.net_delta)
    assert r.build_trade(pick, dict(s, underlying_ask=None), day).reason == "unusable_underlying_quote"


# -- underlying quote ---------------------------------------------------------

def test_underlying_quote_accepts_a_tight_consistent_quote():
    assert r.underlying_quote_problem(700.0, 699.9, 700.1) is None
    assert r.underlying_quote_problem(700.0, 700.0, 700.0) is None
    assert r.underlying_quote_problem(700.0, 699.31, 700.69) is None  # spread just under 0.2%
    assert r.underlying_quote_problem(702.0, 699.9, 700.1) is None  # price just under 0.3% off


@pytest.mark.parametrize("price,bid,ask", [
    (700.0, 600.0, 760.0),  # the verified case that invented a control loss
    (700.0, 699.2, 700.8),  # spread over 0.2%
    (702.2, 699.9, 700.1),  # price over 0.3% from the mid
    (697.8, 699.9, 700.1),
    (700.0, 700.1, 699.9),  # crossed
    (NAN, 699.9, 700.1), (700.0, NAN, 700.1), (700.0, 699.9, float("inf")),
    (None, 699.9, 700.1), (0.0, 699.9, 700.1), (700.0, 0.0, 700.1), (700.0, 699.9, -1.0),
])
def test_underlying_quote_problem_refuses(price, bid, ask):
    assert isinstance(r.underlying_quote_problem(price, bid, ask), str)


# -- snapshot acceptance ------------------------------------------------------

SNAP_DAY = date(2027, 1, 13)  # Feb 19 is 37 DTE, inside both arms' windows


def test_snapshot_problem_accepts_a_complete_snapshot():
    assert r.snapshot_problem(snap(_chain(SNAP_DAY)), SNAP_DAY, [FEB]) is None
    # 2027-01-04: Jan 15 (11 DTE) and Feb 19 (46) are outside both windows.
    assert r.snapshot_problem(snap([priced(JAN, 700.0)]), TODAY, []) is None


def test_snapshot_problem_missing_held_expiry():
    s = snap(_chain(SNAP_DAY))
    assert r.snapshot_problem(s, SNAP_DAY, [date(2027, 3, 19)]) == "held_expiry_missing"
    # an expiry already past cannot be listed any more and never blocks
    assert r.snapshot_problem(s, SNAP_DAY, [date(2026, 12, 18)]) is None


def test_snapshot_problem_missing_monthly_expiry():
    weekly = date(2027, 2, 12)
    s = snap([priced(weekly, 700.0, SNAP_DAY)])
    assert r.snapshot_problem(s, SNAP_DAY, []) == "put_monthly_expiry_missing"
    # 2027-01-22: Feb 19 is 28 DTE (put window only); Mar 19 is 56 (neither).
    s = snap([priced(date(2027, 2, 12), 700.0, date(2027, 1, 22))])
    assert r.snapshot_problem(s, date(2027, 1, 22), []) == "put_monthly_expiry_missing"
    # 2027-02-03: Mar 19 is 44 DTE (both windows); Feb 19 is 16.
    assert r.snapshot_problem(snap([priced(FEB, 700.0, date(2027, 2, 3))]),
                              date(2027, 2, 3), []) == "put_monthly_expiry_missing"


def test_snapshot_problem_spread_window_missing_while_the_put_arm_is_served():
    # 2027-02-16: put window holds Mar 19 (31 DTE); move the put window's only
    # candidate out of the spread window: on 2027-02-23 Mar 19 is 24 DTE (put
    # only) and Apr 16 is 52 (neither), so only the put arm is required.
    day = date(2027, 2, 23)
    mar = date(2027, 3, 19)
    assert r.snapshot_problem(snap([priced(mar, 700.0, day)]), day, []) is None


@pytest.mark.parametrize("quotes", [
    [q(FEB, 700.0, 0.0, 5.0)],                            # not two-sided
    [q(FEB, 700.0, 6.0, 5.0)],                            # crossed
    [q(FEB, 685.0, 2.0, 2.1), q(FEB, 715.0, 20.0, 20.1)],  # both over 2% from spot
    [q(FEB, 700.0, 5.0, 5.1, right="C")],
])
def test_snapshot_problem_no_two_sided_put_near_spot(quotes):
    assert r.snapshot_problem(snap(quotes), SNAP_DAY, []) == "no_two_sided_put_near_spot"


def test_snapshot_problem_needs_an_underlying_price():
    assert r.snapshot_problem(snap(_chain(SNAP_DAY), ask=None), SNAP_DAY, []) == "no_underlying_price"


@pytest.mark.parametrize("last", [690.0, 700.0, 710.0, None])
def test_strike_and_delta_come_from_the_quote_mid_not_the_last_price(last):
    """Yahoo's option quotes and SPY bid/ask are delayed, the last price is live (measured 2026-12-29)."""
    day = date(2027, 1, 13)
    quotes = _chain(day) + [priced(FEB, 705.0, day)]
    same, moved = snap(quotes), snap(quotes, spot=last)
    assert r.pick_put(moved, day, RATE) == r.pick_put(same, day, RATE)
    assert r.pick_put(moved, day, RATE).short_strike == 700.0
    assert r.pick_spread(moved, day, RATE) == r.pick_spread(same, day, RATE)
    assert r.snapshot_problem(moved, day, []) == r.snapshot_problem(same, day, [])


def test_quote_spot_keeps_a_strike_equal_to_the_mid():
    assert r.quote_spot({"underlying_bid": 699.9, "underlying_ask": 700.1}) == pytest.approx(700.0)
    assert r.quote_spot({"underlying_bid": 700.2, "underlying_ask": 700.1}) is None
    day = date(2027, 1, 20)
    pick = r.pick_put(snap([priced(FEB, 700.0, day)], bid=699.9999999999, ask=699.9999999999), day, RATE)
    assert pick.short_strike == 700.0


# -- dividends ----------------------------------------------------------------

MAR_EX = date(2027, 3, 19)  # third Friday of March 2027


def test_dividends_listed_in_window():
    rows = [(TODAY, 9.0), (date(2027, 3, 19), 1.8), (date(2027, 6, 18), 7.0)]
    assert r.dividends_in_window(rows, TODAY, date(2027, 3, 22)) == ([(MAR_EX, 1.8)], None)
    assert r.dividends_in_window([], TODAY, FEB) == ([], None)


@pytest.mark.parametrize("amount", [None, NAN, float("inf"), 0.0, -1.0])
def test_dividend_amount_missing(amount):
    rows = [(MAR_EX, amount)]
    assert r.dividends_in_window(rows, TODAY, MAR_EX) == (None, "dividend_amount_missing")
    # outside the window it does not matter
    assert r.dividends_in_window(rows, TODAY, FEB) == ([], None)


def test_expected_dividend_must_be_listed():
    missing = (None, "expected_dividend_not_listed")
    assert r.dividends_in_window([], TODAY, MAR_EX) == missing
    assert r.dividends_in_window([(date(2027, 3, 11), 1.8)], TODAY, date(2027, 3, 22)) == missing  # 8 days off
    # a row within 7 days counts as listed, even outside the window
    assert r.dividends_in_window([(date(2027, 3, 26), 1.8)], TODAY, date(2027, 3, 22)) == ([], None)


NOT_LISTED = (None, "expected_dividend_not_listed")


@pytest.mark.parametrize("entry,exit_day,inside,outside", [
    # expected (Mar 19) one day after the exit
    (TODAY, date(2027, 3, 18), date(2027, 3, 18), date(2027, 3, 19)),
    # the mirror case: entered on the expected date, or one day after it
    (MAR_EX, date(2027, 4, 16), date(2027, 3, 22), MAR_EX),
    (date(2027, 3, 20), date(2027, 4, 16), date(2027, 3, 22), MAR_EX),
])
def test_an_expected_date_just_outside_the_window_waits_for_the_listing(entry, exit_day, inside, outside):
    assert r.dividends_in_window([], entry, exit_day) == NOT_LISTED
    assert r.dividends_in_window([(inside, 1.8)], entry, exit_day) == ([(inside, 1.8)], None)
    assert r.dividends_in_window([(outside, 1.8)], entry, exit_day) == ([], None)


def test_expected_dividend_tolerance_boundaries():
    assert r.dividends_in_window([], TODAY, date(2027, 3, 12)) == NOT_LISTED  # 7 days before
    assert r.dividends_in_window([], TODAY, date(2027, 3, 11)) == ([], None)
    assert r.dividends_in_window([], date(2027, 3, 25), date(2027, 4, 16)) == NOT_LISTED
    # entered 7 days after: the latest possible ex-date is the entry day itself
    assert r.dividends_in_window([], date(2027, 3, 26), date(2027, 4, 16)) == ([], None)


def test_a_trade_far_from_any_expected_date_needs_no_listing():
    assert r.dividends_in_window([], TODAY, FEB) == ([], None)
    assert r.dividends_in_window([], date(2027, 4, 1), date(2027, 5, 21)) == ([], None)


def test_expected_dividend_across_the_year_end():
    assert r.dividends_in_window([], date(2027, 12, 23), date(2028, 1, 21)) == NOT_LISTED  # Dec 17 2027
    assert r.dividends_in_window([], date(2027, 12, 24), date(2028, 1, 21)) == ([], None)
    assert r.dividends_in_window([], date(2027, 12, 27), date(2027, 12, 31)) == ([], None)
    assert r.dividends_in_window([], date(2027, 1, 1), date(2027, 1, 8)) == ([], None)


def test_expected_dividend_on_a_holiday_third_friday():
    # 2027-06-18 is a holiday: the expected ex-date is Thursday the 17th.
    entry = date(2027, 5, 20)
    assert r.dividends_in_window([], entry, date(2027, 6, 10)) == NOT_LISTED  # 7 days before the 17th
    assert r.dividends_in_window([], entry, date(2027, 6, 9)) == ([], None)
    assert r.dividends_in_window([], date(2027, 6, 23), date(2027, 7, 16)) == NOT_LISTED
    assert r.dividends_in_window([], date(2027, 6, 24), date(2027, 7, 16)) == ([], None)


# -- financing ----------------------------------------------------------------

def test_financing_charge():
    assert r.financing_charge(50.0, 700.0, 0.045, 365) == pytest.approx(1575.0)
    assert r.financing_charge(50.0, 700.0, 0.045, 73) == pytest.approx(315.0)
    assert r.financing_charge(50.0, 700.0, 0.045, 0) == 0.0


@pytest.mark.parametrize("index", range(4))
@pytest.mark.parametrize("bad", [None, NAN, float("inf")])
def test_financing_charge_missing_input(index, bad):
    args = [50.0, 700.0, 0.045, 30]
    args[index] = bad
    assert r.financing_charge(*args) is None


# -- spread leg choice and exits ---------------------------------------------

def test_spread_never_substitutes_a_strike_for_an_unusable_one():
    short = r.pick_spread(snap(_chain(SNAP_DAY)), SNAP_DAY, RATE).short_strike
    crossed = [dict(x, bid=x["ask"] + 0.5) if x["strike"] == short else x for x in _chain(SNAP_DAY)]
    assert r.pick_spread(snap(crossed), SNAP_DAY, RATE).reason == "unusable_short_quote"
    for neighbour in (short - 5.0, short + 5.0):
        deltas = {x["strike"]: abs(r.implied_delta(700, x["strike"], 37 / 365, (x["bid"] + x["ask"]) / 2,
                                                   "P", RATE)) for x in _chain(SNAP_DAY)}
        brackets = (deltas[short] <= 0.30) == (neighbour > short)
        if brackets:
            bad = [dict(x, bid=0.0) if x["strike"] == neighbour else x for x in _chain(SNAP_DAY)]
            assert r.pick_spread(snap(bad), SNAP_DAY, RATE).reason == "unusable_short_quote"


def test_spread_unusable_quote_far_from_30_delta_does_not_matter():
    chain = [dict(x, bid=0.0) if x["strike"] in (640.0, 700.0) else x for x in _chain(SNAP_DAY)]
    assert r.pick_spread(snap(chain), SNAP_DAY, RATE) == r.pick_spread(snap(_chain(SNAP_DAY)), SNAP_DAY, RATE)


def test_spread_nearest_strike_above_range_is_refused():
    chain = [priced(FEB, k, SNAP_DAY) for k in (699.0, 700.0)]  # about -0.45
    assert r.pick_spread(snap(chain), SNAP_DAY, RATE).reason == "no_short_delta_in_range"


@pytest.mark.parametrize("short_ask,long_bid,priced_ok", [
    (6.0, 1.0, True),    # exactly the width
    (6.01, 1.0, False),  # over the width
    (1.0, 1.0, True),    # zero
    (0.99, 1.0, False),
])
def test_spread_exit_debit_stays_between_zero_and_width(short_ask, long_bid, priced_ok):
    out = r.spread_exit(_spread_trade(), _exit_snap(short_ask, long_bid), date(2027, 1, 29))
    assert callable(out) if priced_ok else isinstance(out, r.Reason)
    if short_ask == 6.01:
        assert out.reason == "debit_above_width"


def test_profit_take_is_half_the_credit():
    day = date(2027, 1, 5)
    assert r.spread_exit(_spread_trade(), _exit_snap(1.65, 1.0), day) is None  # 0.65 > 0.60
    assert callable(r.spread_exit(_spread_trade(), _exit_snap(1.59, 1.0), day))


def test_dte_minimums_are_inclusive():
    put_day = date(2027, 1, 29)  # 21 DTE
    assert r.pick_put(snap(_chain(put_day)), put_day, RATE).expiry == FEB
    spread_day = date(2027, 1, 20)  # 30 DTE
    assert r.pick_spread(snap(_chain(spread_day)), spread_day, RATE).expiry == FEB


def test_put_needs_a_credit_after_fees():
    day = date(2027, 1, 20)
    assert r.pick_put(snap([q(FEB, 700.0, 0.0065, 0.0075)]), day, RATE).reason == "no_credit_after_fees"
    assert r.pick_put(snap([q(FEB, 700.0, 0.0075, 0.0085)]), day, RATE).short_strike == 700.0


def _with_long_quote(chain, strike, bid, ask):
    return [dict(x, bid=bid, ask=ask) if x["strike"] == strike else x for x in chain]


def test_spread_needs_a_credit_after_fees():
    base = r.pick_spread(snap(_chain(SNAP_DAY)), SNAP_DAY, RATE)
    long_ = next(x for x in _chain(SNAP_DAY) if x["strike"] == base.long_strike)
    mid = (long_["bid"] + long_["ask"]) / 2
    ask = base.short_bid - 0.01  # credit $1.00, fees $1.30; the long's mid is unchanged
    chain = _with_long_quote(_chain(SNAP_DAY), base.long_strike, 2 * mid - ask, ask)
    assert r.pick_spread(snap(chain), SNAP_DAY, RATE).reason == "no_credit_after_fees"


@pytest.mark.parametrize("extra", [0.0, 0.5])
def test_spread_credit_must_be_below_the_width(extra):
    chain = [priced(FEB, float(k), SNAP_DAY, sigma=0.5) for k in range(590, 705, 5)]
    base = r.pick_spread(snap(chain), SNAP_DAY, RATE)
    assert base.short_bid > 6
    ask = base.short_bid - (r.SPREAD_WIDTH + extra)
    chain = _with_long_quote(chain, base.long_strike, ask, ask)
    assert r.pick_spread(snap(chain), SNAP_DAY, RATE).reason == "credit_not_below_width"


def test_start_date_is_the_first_session_of_2027():
    assert r.START_DATE == date(2027, 1, 4)
