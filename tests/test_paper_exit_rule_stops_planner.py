"""``main_orchestrator._plan_exit_rule_stops``: the pure decision of rule study
S5's adoption keys on main_pipeline's live paper exits (study automation D2 S5
PR 3, plan section 5.3), against the S5 shadow ledger's own evaluator.

Pinned here:
* the live planner and the shadow (``rule_shadow.evaluate_exit_rules_leg``)
  run the same pure functions (``paper_entry_rules.evaluate_trailing_stop`` /
  ``time_stop_due``): on random price paths arm B's shadow leg and the live
  trailing stop close on the same cycle with the same close reason, and arm
  C's time stop on the same day;
* lookahead-free: changing every price after cycle t leaves every decision
  and every stored mark through t bit-identical; cycle t's trailing level is
  mark(t - 1) - k x ATR;
* fill price vs stop-check price: a stop-check bid may trigger the trailing
  stop but never raises the mark;
* the honest gaps (no entry time, no state row, the ATR stop failed, a
  closing position) place nothing and are counted;
* the close reasons equal the shadow's and fit ``paper_closed_trades``.
"""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta

import pytest

import main_orchestrator as mo
from execution import rule_shadow as rsh
from execution import trade_context as tc
from execution.broker_base import PositionSnapshot
from execution.paper_entry_rules import evaluate_atr_stop, time_stop_due
from execution.rule_studies import ExitArmProfile

ENTRY_TS = datetime(2026, 8, 3, 15, 0)  # a Monday regular session, naive UTC
DAY0 = date(2026, 8, 3)
K = 2.5
ATR = 2.0


def _pos(sym="X", qty=10.0, avg=100.0):
    return PositionSnapshot(symbol=sym, qty=qty, avg_entry_price=avg, market_value=qty * avg,
                            unrealized_pl=0.0, strategy_id="main_pipeline")


def _plan(st, px, *, eval_px=None, trailing=True, sessions=0, day=DAY0, exiting=(), entry_ts=ENTRY_TS,
          trailing_ok=True, info=True):
    fill = {"X": {"Price": px, "ATR": 9.9}}
    ev = {"X": {"Price": px if eval_px is None else eval_px, "ATR": 9.9}}
    state = {"X": {"entry_ts": entry_ts, "state": st}} if info else {}
    return mo._plan_exit_rule_stops(
        positions=[_pos()], state=state, fill_rows=fill, eval_rows=ev,
        entry_indicators={"X": {"atr_at_entry": ATR}}, atr_multiple=K, trailing_on=trailing,
        time_stop_sessions=sessions, exiting=set(exiting), session_date=day, trailing_ok=trailing_ok,
    )


def _apply(st, writes):
    """What ``apply_exit_state_cycle`` would store, in memory."""
    for seed in writes["seeds"]:
        st = {"high_water_price": seed["high_water_price"], "guard_skips": 0,
              "time_stop_sessions": seed["time_stop_sessions"], "time_stop_due_date": seed["time_stop_due_date"],
              "time_stop_wait_cycles": 0}
    for _s, _ts, n, due in writes["due_dates"]:
        st = {**st, "time_stop_sessions": n, "time_stop_due_date": due}
    for _s, _ts, px in writes["raises"]:
        if st["high_water_price"] is None or px > st["high_water_price"]:
            st = {**st, "high_water_price": px}
    for _ in writes["guard_skips"]:
        st = {**st, "guard_skips": st["guard_skips"] + 1}
    for _ in writes["waits"]:
        st = {**st, "time_stop_wait_cycles": st["time_stop_wait_cycles"] + 1}
    return st


def _live_path(prices, *, trailing=True, sessions=0, days=None):
    """The live path over a price path: the ATR stop first (as main_orchestrator),
    then the planner; returns (decisions per cycle, marks per cycle)."""
    st = None
    decisions, marks = [], []
    for t, px in enumerate(prices):
        day = days[t] if days else DAY0 + timedelta(days=t)
        atr, _ = evaluate_atr_stop(symbol="X", entry_price=100.0, price=px, entry_atr=ATR, current_atr=9.9,
                                   multiple=K)
        if atr is not None:
            decisions.append("stop_atr")
            marks.append(st["high_water_price"] if st else None)
            break
        stops, writes, _ = _plan(st, px, trailing=trailing, sessions=sessions, day=day)
        st = _apply(st, writes)
        marks.append(st["high_water_price"])
        if stops:
            decisions.append(stops["X"]["kind"])
            break
        decisions.append(None)
    return decisions, marks


def _shadow_path(prices, profile, *, days=None):
    leg = {"id": 1, "symbol": "X", "arm": "B", "source_entry_price": 100.0, "atr_multiple": K, "entry_atr": ATR,
           "high_water_price": 100.0,
           "time_stop_due_date": (time_stop_due(ENTRY_TS, profile.time_stop_sessions).isoformat()
                                  if profile.time_stop_sessions else None)}
    decisions, marks = [], []
    for t, px in enumerate(prices):
        day = days[t] if days else DAY0 + timedelta(days=t)
        ex, _why, _state = rsh.evaluate_exit_rules_leg(leg, {"Symbol": "X", "Action Signal": "HOLD", "Price": px,
                                                             "ATR": 9.9}, profile, session_date=day)
        if ex is not None:
            decisions.append(ex.close_reason)
            marks.append(leg["high_water_price"])
            break
        raise_ids, _skip = rsh._high_water_split([1], {1: 100.0}, rsh._positive_finite(px))
        if raise_ids and px > leg["high_water_price"]:
            leg = {**leg, "high_water_price": px}
        marks.append(leg["high_water_price"])
        decisions.append(None)
    return decisions, marks


def _random_path(rng, n=60):
    px, out = 100.0, []
    for _ in range(n):
        px *= 1.0 + rng.gauss(0.0, 0.025)
        if rng.random() < 0.03:
            px *= rng.choice([0.45, 2.2])  # a bad print, outside the guard
        out.append(round(px, 4))
    return out


def test_close_reasons_equal_the_shadows_and_fit_the_column():
    assert mo.EXIT_RULE_TRAILING == tc.STOP_TRAILING_CLOSE_REASON == rsh.STOP_TRAILING_CLOSE_REASON
    assert mo.EXIT_RULE_TIME_STOP == tc.TIME_STOP_CLOSE_REASON == rsh.TIME_STOP_CLOSE_REASON
    from data.paper_account_store import _CLOSE_REASON_RE

    assert all(_CLOSE_REASON_RE.fullmatch(r) for r in (mo.EXIT_RULE_TRAILING, mo.EXIT_RULE_TIME_STOP))


@pytest.mark.parametrize("seed", range(40))
def test_live_trailing_stop_matches_the_shadows_arm_b(seed):
    prices = _random_path(random.Random(seed))
    live, live_marks = _live_path(prices)
    shadow, shadow_marks = _shadow_path(prices, ExitArmProfile(trailing=True))
    assert live == shadow
    assert live_marks == shadow_marks


def test_live_time_stop_matches_the_shadows_arm_c():
    # Daily sessions from the entry: both close on the same (first due) day.
    days = [DAY0 + timedelta(days=i) for i in range(45)]
    prices = [101.0] * 45
    live, _ = _live_path(prices, trailing=False, sessions=20, days=days)
    shadow, _ = _shadow_path(prices, ExitArmProfile(time_stop_sessions=20), days=days)
    assert live == shadow and live[-1] == "time_stop"
    assert days[len(live) - 1] == time_stop_due(ENTRY_TS, 20)


@pytest.mark.parametrize("seed", range(10))
def test_lookahead_free_under_perturbation_of_the_future(seed):
    rng = random.Random(1000 + seed)
    prices = _random_path(rng, 40)
    t = rng.randrange(5, 30)
    perturbed = prices[: t + 1] + [round(p * rng.uniform(0.5, 1.8), 4) for p in prices[t + 1:]]
    a, ma = _live_path(prices)
    b, mb = _live_path(perturbed)
    n = min(len(a), t + 1)
    assert a[:n] == b[:n] and ma[:n] == mb[:n]


def test_the_level_uses_the_previous_cycles_mark():
    st = {"high_water_price": 120.0, "guard_skips": 0, "time_stop_sessions": None, "time_stop_due_date": None,
          "time_stop_wait_cycles": 0}
    stops, writes, _ = _plan(st, 115.0)  # level 120 - 5 = 115: triggers
    assert stops["X"]["decision"].stop_level == pytest.approx(115.0) and writes["raises"] == []
    stops, writes, _ = _plan(st, 125.0)  # a new high never sits at or below its own stop
    assert stops == {} and writes["raises"] == [("X", ENTRY_TS, 125.0)]


def test_a_stop_check_bid_may_trigger_but_never_raises_the_mark():
    st = {"high_water_price": 120.0, "guard_skips": 0, "time_stop_sessions": None, "time_stop_due_date": None,
          "time_stop_wait_cycles": 0}
    # No fill-usable bid; the stop-check bid 114 triggers.
    stops, writes, _ = _plan(st, float("nan"), eval_px=114.0)
    assert stops["X"]["kind"] == "stop_trailing" and writes["raises"] == []
    # A high stop-check bid with no fill price: no stop and no raise.
    stops, writes, _ = _plan(st, float("nan"), eval_px=150.0)
    assert stops == {} and writes["raises"] == [] and writes["guard_skips"] == []


def test_seed_at_entry_and_first_level_is_the_fixed_stop():
    stops, writes, counts = _plan(None, 96.0)  # above the fixed 95: no trailing stop on cycle 1
    assert stops == {} and counts["seeded"] == 1
    (seed,) = writes["seeds"]
    assert seed["high_water_price"] == 100.0 and seed["entry_ts"] == ENTRY_TS
    assert writes["raises"] == []  # 96 < 100


def test_time_stop_due_on_a_seed_and_a_recomputed_count():
    _, writes, _ = _plan(None, 101.0, trailing=False, sessions=20, day=DAY0)
    assert writes["seeds"][0]["time_stop_due_date"] == time_stop_due(ENTRY_TS, 20).isoformat()
    st = {"high_water_price": 100.0, "guard_skips": 0, "time_stop_sessions": 20,
          "time_stop_due_date": time_stop_due(ENTRY_TS, 20).isoformat(), "time_stop_wait_cycles": 0}
    _, writes, _ = _plan(st, 101.0, trailing=False, sessions=10, day=DAY0)  # the key changed to 10
    assert writes["due_dates"] == [("X", ENTRY_TS, 10, time_stop_due(ENTRY_TS, 10).isoformat())]


def test_unknown_calendar_means_no_time_stop_and_is_counted(monkeypatch):
    import execution.paper_entry_rules as per

    monkeypatch.setattr(per, "time_stop_due", lambda ts, n: None)
    stops, writes, counts = _plan(None, 101.0, trailing=False, sessions=20, day=DAY0 + timedelta(days=90))
    assert stops == {} and counts["time_stop_calendar_unavailable"] == 1
    assert writes["seeds"][0]["time_stop_due_date"] is None and writes["seeds"][0]["time_stop_sessions"] is None


@pytest.mark.parametrize("kw,count", [
    ({"entry_ts": None}, "entry_ts_unavailable"),
    ({"info": False}, "state_missing"),
    ({"exiting": {"X"}}, "closing_on_signal_or_atr_stop"),
])
def test_honest_gaps_place_nothing(kw, count):
    st = {"high_water_price": 130.0, "guard_skips": 0, "time_stop_sessions": None, "time_stop_due_date": None,
          "time_stop_wait_cycles": 0}
    stops, writes, counts = _plan(st, 110.0, sessions=20, day=DAY0 + timedelta(days=90), **kw)
    assert stops == {} and counts[count] == 1
    assert writes["raises"] == [] and writes["waits"] == []


def test_a_failed_atr_stop_withholds_the_trailing_stop_not_the_time_stop():
    st = {"high_water_price": 130.0, "guard_skips": 0, "time_stop_sessions": 20,
          "time_stop_due_date": time_stop_due(ENTRY_TS, 20).isoformat(), "time_stop_wait_cycles": 0}
    stops, _, _ = _plan(st, 110.0, trailing_ok=False)
    assert stops == {}
    stops, _, _ = _plan(st, 110.0, sessions=20, trailing_ok=False, day=DAY0 + timedelta(days=90))
    assert stops["X"]["kind"] == "time_stop"


def test_the_trailing_stop_wins_over_a_due_time_stop():
    st = {"high_water_price": 130.0, "guard_skips": 0, "time_stop_sessions": 20,
          "time_stop_due_date": time_stop_due(ENTRY_TS, 20).isoformat(), "time_stop_wait_cycles": 0}
    stops, _, _ = _plan(st, 110.0, sessions=20, day=DAY0 + timedelta(days=90))
    assert stops["X"]["kind"] == "stop_trailing"


def test_a_short_or_flat_position_is_ignored():
    for qty in (0.0, -5.0, float("nan")):
        stops, writes, counts = mo._plan_exit_rule_stops(
            positions=[_pos(qty=qty)], state={"X": {"entry_ts": ENTRY_TS, "state": None}},
            fill_rows={"X": {"Price": 50.0}}, eval_rows={}, entry_indicators={}, atr_multiple=K, trailing_on=True,
            time_stop_sessions=20, exiting=set(), session_date=DAY0 + timedelta(days=90))
        assert stops == {} and not any(writes.values()) and counts == {}


@pytest.mark.parametrize("trail,sessions,want", [
    (True, 0, (True, 0)), (False, 20, (False, 20)), ("yes", 20, (False, 20)), (1, True, (False, 0)),
    (False, -3, (False, 0)), (False, 2.5, (False, 0)), (None, None, (False, 0)),
])
def test_the_keys_read_only_as_their_types(monkeypatch, trail, sessions, want):
    monkeypatch.setattr(mo.settings, "PAPER_PIPELINE_TRAILING_STOP_ENABLED", trail, raising=False)
    monkeypatch.setattr(mo.settings, "PAPER_PIPELINE_TIME_STOP_SESSIONS", sessions, raising=False)
    assert mo._exit_rule_keys() == want
