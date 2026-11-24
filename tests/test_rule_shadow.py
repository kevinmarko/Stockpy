"""Tests for execution/rule_shadow.py (rule-study shadow ledger runner)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from data.rule_shadow_store import RuleShadowStore
from execution import rule_shadow as rsh
from execution.cost_model import TieredCostModel
from execution.rule_studies import get_study

# A Tuesday, 15:00 UTC = 10:00 ET (regular session), on/after the S2 start.
T0 = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
ENTRY_TS = datetime(2026, 11, 24, 14, 45)  # naive UTC, like paper_positions.entry_ts
S2 = get_study("s2_atr_stop")
LIVE = SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5)


class FakePaperStore:
    """Hand-written stand-in for PaperAccountStore's three DB-only readers."""

    def __init__(self, positions=None, entry_ts=None, indicators=None, indicators_error=None):
        self.positions = positions or []
        self.entry_ts = entry_ts or {}
        self.indicators = indicators or {}
        self.indicators_error = indicators_error
        self.writes = 0

    def open_positions_by_strategy(self, ids):
        return {"main_pipeline": list(self.positions)} if "main_pipeline" in ids and self.positions else {}

    def open_position_entry_ts_by_strategy(self, ids):
        return {("main_pipeline", s): ts for s, ts in self.entry_ts.items()}

    def open_position_entry_indicators(self, sid):
        if self.indicators_error:
            raise self.indicators_error
        return dict(self.indicators)

    def apply_fill(self, *a, **k):  # pragma: no cover - must never be called
        self.writes += 1
        raise AssertionError("the shadow ledger must never touch the paper account")


def _paper(sym="AAPL", price=100.0, atr=2.0, ts=ENTRY_TS, qty=3.0):
    return FakePaperStore(
        positions=[{"symbol": sym, "qty": qty, "avg_entry_price": price}],
        entry_ts={sym: ts},
        indicators={sym: {"atr_at_entry": atr} if atr is not None else None},
    )


def _df(*rows):
    return pd.DataFrame([{"Symbol": s, "Action Signal": sig, "Price": px, "ATR": atr, "Market Cap": 3e12}
                         for s, sig, px, atr in rows])


def _store(tmp_path):
    return RuleShadowStore(f"sqlite:///{tmp_path / 'rs.db'}")


def _run(store, paper, df, now=T0, may=lambda: True, market_open=True, settings_obj=LIVE, **kw):
    return rsh.run_rule_shadow(dashboard_df=df, store=store, paper_store=paper, now=now,
                               may_persist=may, market_open=market_open,
                               settings_obj=settings_obj, **kw)


def _legs(store):
    return store.read_frame().set_index("arm")


# -- constants pinned to their sources --------------------------------------

def test_exit_signals_equal_main_orchestrator():
    import main_orchestrator

    assert rsh.EXIT_SIGNALS == main_orchestrator.EXIT_SIGNALS


def test_close_reasons_equal_trade_context():
    from execution import trade_context as tc

    assert rsh.SIGNAL_CLOSE_REASONS == tc.EXIT_SIGNAL_CLOSE_REASONS
    assert rsh.STOP_ATR_CLOSE_REASON == tc.STOP_ATR_CLOSE_REASON
    assert rsh.PIPELINE_STRATEGY_ID == main_orchestrator_pipeline_id()


def main_orchestrator_pipeline_id():
    import main_orchestrator

    return main_orchestrator.PIPELINE_STRATEGY_ID


def test_paper_store_has_the_readers_the_runner_uses():
    from data.paper_account_store import PaperAccountStore

    for name in ("open_positions_by_strategy", "open_position_entry_ts_by_strategy",
                 "open_position_entry_indicators"):
        assert callable(getattr(PaperAccountStore, name))


# -- pure evaluation ---------------------------------------------------------

def test_rows_by_symbol_first_row_wins_and_upper_cases():
    rows = rsh.rows_by_symbol(_df(("aapl", "HOLD", 100.0, 2.0), ("AAPL", "SELL", 90.0, 2.0)))
    assert rows["AAPL"]["Action Signal"] == "HOLD"


@pytest.mark.parametrize("sig,reason", [("SELL", "signal_sell"), ("trim", "signal_trim"),
                                        ("risk reduce", "signal_risk_reduce"), ("Avoid", "signal_avoid"),
                                        ("HOLD", None), ("BUY", None), (None, None)])
def test_signal_exit_reason_parity(sig, reason):
    assert rsh.signal_exit_reason({"Action Signal": sig}) == reason


@pytest.mark.parametrize("mult,price,fires", [(2.0, 96.0, True), (2.0, 96.5, False),
                                              (2.5, 95.0, True), (2.5, 95.5, False),
                                              (3.5, 93.0, True), (3.5, 93.5, False)])
def test_stop_at_each_multiple(mult, price, fires):
    leg = {"symbol": "AAPL", "source_entry_price": 100.0, "entry_atr": 2.0, "atr_multiple": mult}
    ex, why = rsh.evaluate_leg_exit(leg, {"Action Signal": "HOLD", "Price": price, "ATR": 9.9})
    assert (ex is not None) == fires
    if fires:
        assert ex.close_reason == "stop_atr" and ex.exit_price == price
    else:
        assert why == "not_triggered"


def test_signal_exit_wins_over_stop():
    leg = {"symbol": "AAPL", "source_entry_price": 100.0, "entry_atr": 2.0, "atr_multiple": 2.0}
    ex, _ = rsh.evaluate_leg_exit(leg, {"Action Signal": "risk reduce", "Price": 80.0, "ATR": 2.0})
    assert ex.close_reason == "signal_risk_reduce"


def test_no_entry_atr_uses_current_row_atr_like_the_live_rule():
    leg = {"symbol": "AAPL", "source_entry_price": 100.0, "entry_atr": None, "atr_multiple": 2.0}
    ex, _ = rsh.evaluate_leg_exit(leg, {"Action Signal": "HOLD", "Price": 95.9, "ATR": 2.0})
    assert ex is not None and ex.close_reason == "stop_atr" and "atr_source=dashboard" in ex.detail
    ex, why = rsh.evaluate_leg_exit(leg, {"Action Signal": "HOLD", "Price": 96.5, "ATR": 2.0})
    assert ex is None and why == "not_triggered"
    ex, why = rsh.evaluate_leg_exit(leg, {"Action Signal": "HOLD", "Price": 50.1, "ATR": float("nan")})
    assert ex is None and why != "triggered"  # no ATR anywhere -> no stop guessed


def test_leg_returns_match_the_broker_cost_model():
    cm = TieredCostModel()
    gross, net = rsh.leg_returns(100.0, 110.0, qty=3.0, market_cap=3e12)
    buy = cm.calculate_cost("buy", 3.0, 100.0, "market", 3e12)["total_dollars"]
    sell = cm.calculate_cost("sell", 3.0, 110.0, "market", 3e12)["total_dollars"]
    assert gross == pytest.approx(0.10)
    assert net == pytest.approx((30.0 - buy - sell) / 300.0)
    assert net < gross
    assert rsh.leg_returns(100.0, None) == (None, None)
    assert rsh.leg_returns(0.0, 100.0) == (None, None)


# -- runner ------------------------------------------------------------------

def test_opens_one_leg_per_arm_anchored_on_main_pipeline(tmp_path):
    st = _store(tmp_path)
    s = _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.4)))
    assert s["error"] is None and s["opened"] == 3
    legs = _legs(st)
    assert sorted(legs.index) == ["A", "B", "C"]
    assert legs.loc["A", "atr_multiple"] == 2.5 and legs.loc["B", "atr_multiple"] == 2.0
    assert legs.loc["C", "atr_multiple"] == 3.5
    assert set(legs["source_entry_price"]) == {100.0}
    assert set(legs["entry_atr"]) == {2.0} and set(legs["atr_source"]) == {"entry_snapshot"}
    assert set(legs["qty"]) == {3.0}


def test_idempotent_rerun_of_the_same_cycle(tmp_path):
    st = _store(tmp_path)
    df = _df(("AAPL", "BUY", 101.0, 2.0))
    _run(st, _paper(), df)
    s2 = _run(st, _paper(), df)
    assert s2["opened"] == 0 and len(st.read_frame()) == 3
    # Same exit cycle twice: closes once.
    exit_df = _df(("AAPL", "SELL", 99.0, 2.0))
    later = T0 + timedelta(hours=1)
    a = _run(st, _paper(), exit_df, now=later)
    b = _run(st, _paper(), exit_df, now=later)
    assert a["closed"] == 3 and b["closed"] == 0
    # A closed leg is never reopened for the same entry.
    assert len(st.read_frame()) == 3


def test_signal_exit_closes_every_arm_at_row_price(tmp_path):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    s = _run(st, _paper(), _df(("AAPL", "risk reduce", 98.0, 2.0)), now=T0 + timedelta(days=1))
    assert s["closed"] == 3 and s["closed_by_reason"] == {"signal_risk_reduce": 3}
    legs = _legs(st)
    assert set(legs["status"]) == {"closed"} and set(legs["exit_price"]) == {98.0}
    assert legs["exit_cycle_id"].nunique() == 1
    assert legs.loc["A", "gross_ret"] == pytest.approx(-0.02)
    assert legs.loc["A", "net_ret"] < legs.loc["A", "gross_ret"]
    assert legs.loc["A", "holding_days"] == pytest.approx((T0 + timedelta(days=1) - ENTRY_TS.replace(
        tzinfo=timezone.utc)).total_seconds() / 86400)


def test_duplicate_rows_any_exit_signal_closes_like_live(tmp_path):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    s = _run(st, _paper(), _df(("AAPL", "HOLD", 100.0, 2.0), ("AAPL", "SELL", 99.0, 2.0)),
             now=T0 + timedelta(hours=1))
    assert s["closed"] == 3 and s["closed_by_reason"] == {"signal_sell": 3}


def test_duplicate_rows_without_exit_signal_stay_open(tmp_path):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    s = _run(st, _paper(), _df(("AAPL", "HOLD", 100.0, 2.0), ("AAPL", "BUY", 100.0, 2.0)),
             now=T0 + timedelta(hours=1))
    assert s["closed"] == 0


def test_stops_differ_by_arm_on_the_same_row(tmp_path):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    # 95.5: below B's 96 stop, above A's 95 and C's 93.
    s = _run(st, _paper(), _df(("AAPL", "HOLD", 95.5, 2.0)), now=T0 + timedelta(hours=1))
    assert s["closed_by_reason"] == {"stop_atr": 1}
    legs = _legs(st)
    assert legs.loc["B", "status"] == "closed" and legs.loc["B", "close_reason"] == "stop_atr"
    assert legs.loc["A", "status"] == "open" and legs.loc["C", "status"] == "open"
    assert legs.loc["A", "last_price"] == 95.5
    s = _run(st, _paper(), _df(("AAPL", "HOLD", 94.0, 2.0)), now=T0 + timedelta(hours=2))
    legs = _legs(st)
    assert legs.loc["A", "close_reason"] == "stop_atr" and legs.loc["C", "status"] == "open"


def test_exits_evaluated_before_new_legs_open(tmp_path):
    st = _store(tmp_path)
    # The row already says SELL in the cycle the entry is first seen: legs
    # open but are not evaluated until the next cycle (exit snapshot first).
    s = _run(st, _paper(), _df(("AAPL", "SELL", 90.0, 2.0)))
    assert s["opened"] == 3 and s["closed"] == 0 and s["legs_evaluated"] == 0
    assert set(st.read_frame()["status"]) == {"open"}
    s = _run(st, _paper(), _df(("AAPL", "SELL", 90.0, 2.0)), now=T0 + timedelta(minutes=15))
    assert s["closed"] == 3


def test_may_persist_false_writes_nothing(tmp_path):
    st = _store(tmp_path)
    s = _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)), may=lambda: False)
    assert s["persist_blocked"] is True and s["opened"] == 0
    assert st.read_frame().empty
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    s = _run(st, _paper(), _df(("AAPL", "SELL", 99.0, 2.0)), now=T0 + timedelta(hours=1), may=lambda: False)
    assert s["closed"] == 0 and set(st.read_frame()["status"]) == {"open"}


def test_may_persist_checked_before_every_write(tmp_path):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    calls = []

    def may():
        calls.append(1)
        return len(calls) <= 1  # first write allowed, then the cycle is abandoned

    s = _run(st, _paper(), _df(("AAPL", "SELL", 99.0, 2.0)), now=T0 + timedelta(hours=1), may=may)
    assert s["closed"] == 1 and s["persist_blocked"] is True
    assert (st.read_frame()["status"] == "closed").sum() == 1


def test_may_persist_raising_is_treated_as_false(tmp_path):
    st = _store(tmp_path)

    def boom():
        raise RuntimeError("ctx gone")

    s = _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)), may=boom)
    assert s["persist_blocked"] and s["error"] is None and st.read_frame().empty


def test_paused_study_opens_no_new_legs_but_exits_continue(tmp_path):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    changed = SimpleNamespace(PAPER_PIPELINE_ATR_STOP_MULTIPLE=3.0)
    paper = FakePaperStore(
        positions=[{"symbol": "AAPL", "qty": 3.0, "avg_entry_price": 100.0},
                   {"symbol": "MSFT", "qty": 1.0, "avg_entry_price": 400.0}],
        entry_ts={"AAPL": ENTRY_TS, "MSFT": ENTRY_TS + timedelta(minutes=30)},
        indicators={"AAPL": {"atr_at_entry": 2.0}, "MSFT": {"atr_at_entry": 5.0}},
    )
    s = _run(st, paper, _df(("AAPL", "SELL", 99.0, 2.0), ("MSFT", "BUY", 401.0, 5.0)),
             now=T0 + timedelta(hours=1), settings_obj=changed)
    assert s["studies"]["s2_atr_stop"]["paused"] is not None
    assert s["opened"] == 0 and s["closed"] == 3
    assert "MSFT" not in set(st.read_frame()["symbol"])


def test_paused_by_default_when_control_differs(tmp_path, monkeypatch):
    from settings import settings

    st = _store(tmp_path)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 0.0)
    s = rsh.run_rule_shadow(dashboard_df=_df(("AAPL", "BUY", 101.0, 2.0)), store=st, paper_store=_paper(),
                            now=T0, may_persist=lambda: True, market_open=True)
    assert s["opened"] == 0 and s["studies"]["s2_atr_stop"]["paused"]
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.5)
    s = rsh.run_rule_shadow(dashboard_df=_df(("AAPL", "BUY", 101.0, 2.0)), store=st, paper_store=_paper(),
                            now=T0, may_persist=lambda: True, market_open=True)
    assert s["opened"] == 3


def test_missing_row_becomes_row_lost_after_three_sessions(tmp_path):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    gone = FakePaperStore()  # main_pipeline closed the name
    other = _df(("MSFT", "HOLD", 400.0, 5.0))
    for day, n_cycles in ((1, 3), (2, 2)):
        for k in range(n_cycles):
            _run(st, gone, other, now=T0 + timedelta(days=day, minutes=15 * k))
    legs = st.read_frame()
    assert set(legs["status"]) == {"open"} and set(legs["rows_missing_sessions"]) == {2}
    s = _run(st, gone, other, now=T0 + timedelta(days=3))
    assert s["row_lost"] == 3
    assert set(st.read_frame()["status"]) == {"row_lost"}


def test_entry_atr_missing_leaves_entry_atr_none(tmp_path):
    st = _store(tmp_path)
    _run(st, _paper(atr=None), _df(("AAPL", "BUY", 101.0, 2.4)))
    legs = st.read_frame()
    assert legs["entry_atr"].isna().all() and set(legs["atr_source"]) == {rsh.ATR_SOURCE_UNAVAILABLE}


def test_entry_snapshots_unreadable_opens_legs_without_entry_atr(tmp_path):
    st = _store(tmp_path)
    paper = _paper()
    paper.indicators_error = RuntimeError("snapshots table locked")
    s = _run(st, paper, _df(("AAPL", "BUY", 101.0, 2.4)))
    assert s["opened"] == 3 and st.read_frame()["entry_atr"].isna().all()


def test_leg_without_snapshot_atr_stops_on_a_later_row_atr(tmp_path):
    st = _store(tmp_path)
    # No snapshot ATR and no row ATR at open.
    _run(st, _paper(atr=None), _df(("AAPL", "BUY", 101.0, float("nan"))))
    # Later cycle: row ATR 2.0, price 94.0 <= 100 - 2.5*2 (A) and 100 - 2*2 (B) and 100 - 3.5*2 (C = 93: no).
    s = _run(st, _paper(atr=None), _df(("AAPL", "HOLD", 94.0, 2.0)), now=T0 + timedelta(hours=1))
    assert s["closed_by_reason"] == {"stop_atr": 2}
    legs = _legs(st)
    assert legs.loc["A", "status"] == "closed" and legs.loc["B", "status"] == "closed"
    assert legs.loc["C", "status"] == "open"
    s = _run(st, _paper(atr=None), _df(("AAPL", "AVOID", 60.0, 2.0)), now=T0 + timedelta(hours=2))
    assert s["closed"] == 1


def test_entries_before_study_start_and_unknown_entry_ts_are_skipped(tmp_path):
    st = _store(tmp_path)
    s = _run(st, _paper(ts=datetime(2026, 11, 23, 15, 0)), _df(("AAPL", "BUY", 101.0, 2.0)))
    assert s["opened"] == 0
    paper = _paper()
    paper.entry_ts = {}
    s = _run(st, paper, _df(("AAPL", "BUY", 101.0, 2.0)))
    assert s["opened"] == 0
    assert s["studies"]["s2_atr_stop"]["skipped"] == {"AAPL": "entry_ts_unavailable"}


def test_market_closed_is_a_no_op(tmp_path):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    s = _run(st, _paper(), _df(("AAPL", "SELL", 99.0, 2.0)), now=T0 + timedelta(hours=1), market_open=False)
    assert s["ran"] is False and s["skipped_reason"] == "market_closed"
    assert set(st.read_frame()["status"]) == {"open"}
    st2 = RuleShadowStore(f"sqlite:///{tmp_path / 'other.db'}")
    _run(st2, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)), market_open=False)
    assert st2.read_frame().empty


def test_never_raises_on_a_broken_store(tmp_path):
    class BrokenStore:
        def open_legs_frame(self, **kw):
            raise RuntimeError("disk I/O error")

    s = _run(BrokenStore(), _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    assert s["error"] and "disk I/O error" in s["error"]


def test_never_raises_on_a_broken_paper_store(tmp_path):
    class BrokenPaper:
        def open_positions_by_strategy(self, ids):
            raise RuntimeError("paper db locked")

    s = _run(_store(tmp_path), BrokenPaper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    assert "paper db locked" in s["error"]


def test_never_raises_on_garbage_dashboard(tmp_path):
    s = _run(_store(tmp_path), _paper(), None)
    assert s["error"] is None
    s = _run(_store(tmp_path), _paper(), pd.DataFrame({"x": [1]}))
    assert s["error"] is None


def test_with_a_real_paper_store(tmp_path):
    from data.paper_account_store import PaperAccountStore, PaperEntrySnapshot, PaperPosition

    url = f"sqlite:///{tmp_path / 'paper.db'}"
    paper = PaperAccountStore(url)
    with paper.Session() as s:
        s.add(PaperEntrySnapshot(snapshot_id="snap1", symbol="AAPL", strategy_id="main_pipeline",
                                 entry_ts=ENTRY_TS, entry_price=100.0, side="buy", qty=3.0,
                                 key_indicators_json=json.dumps({"atr_at_entry": 2.0})))
        s.add(PaperPosition(symbol="AAPL", strategy_id="main_pipeline", qty=3.0, avg_entry_price=100.0,
                            entry_ts=ENTRY_TS, entry_snapshot_id="snap1"))
        s.add(PaperPosition(symbol="MSFT", strategy_id="module/momentum", qty=1.0, avg_entry_price=400.0,
                            entry_ts=ENTRY_TS))
        s.commit()
    st = _store(tmp_path)
    s = _run(st, PaperAccountStore(url, readonly=True), _df(("AAPL", "BUY", 101.0, 9.0), ("MSFT", "BUY", 1, 1)))
    assert s["error"] is None and s["opened"] == 3
    legs = st.read_frame()
    assert set(legs["symbol"]) == {"AAPL"} and set(legs["entry_atr"]) == {2.0}
    assert legs["source_entry_ts"].iloc[0] == pd.Timestamp(ENTRY_TS, tz="UTC")


def test_legs_open_only_in_the_entry_session(tmp_path):
    # The step was off/paused/failing on the entry day: next session the entry
    # is late_open and gets no legs (its arms may already have missed exits).
    st = _store(tmp_path)
    s = _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)), now=T0 + timedelta(days=1))
    assert s["opened"] == 0
    assert s["studies"]["s2_atr_stop"]["skipped"] == {"AAPL": "late_open"}
    assert st.read_frame().empty
    # The same entry, still in its own ET session, opens normally.
    s = _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)), now=T0 + timedelta(hours=5))
    assert s["opened"] == 3
