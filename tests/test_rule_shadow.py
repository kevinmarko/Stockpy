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

    def __init__(self, positions=None, entry_ts=None, indicators=None, indicators_error=None,
                 closed=None, closed_error=None):
        self.positions = positions or []
        self.entry_ts = entry_ts or {}
        self.indicators = indicators or {}
        self.indicators_error = indicators_error
        self.closed = closed or []  # get_full_closed_trades rows, most recent exit first
        self.closed_error = closed_error
        self.writes = 0

    def get_full_closed_trades(self, symbol=None, limit=100):
        if self.closed_error:
            raise self.closed_error
        rows = [r for r in self.closed if symbol is None or r["symbol"] == symbol.upper()]
        return rows[:limit]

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
                 "open_position_entry_indicators", "get_full_closed_trades"):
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


def test_the_runner_never_reads_the_whole_ledger(tmp_path, monkeypatch):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    calls = []
    real = st.read_frame

    def spy(study_id=None, status=None, **kw):
        calls.append((study_id, status))
        return real(study_id, status, **kw)

    monkeypatch.setattr(st, "read_frame", spy)
    _run(st, _paper(), _df(("AAPL", "HOLD", 101.0, 2.0)), now=T0 + timedelta(hours=1))
    assert all(status == "open" for _, status in calls)  # open legs only, never the full frame


def test_a_held_position_whose_legs_closed_long_ago_is_not_reported_late(tmp_path):
    # The exit study's legs closed weeks ago (shadow stop) while live still
    # holds the position: the bounded read keeps a held symbol's legs, so the
    # entry is recognised as already paired, not re-planned as late_open.
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    _run(st, _paper(), _df(("AAPL", "SELL", 90.0, 2.0)), now=T0 + timedelta(hours=1))
    s = _run(st, _paper(), _df(("AAPL", "HOLD", 95.0, 2.0)), now=T0 + timedelta(days=21))
    assert s["studies"]["s2_atr_stop"]["skipped"] == {} and s["opened"] == 0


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


# -- entry studies (S3): legs from the cycle's BUY candidates -----------------

def _entry_study(profiles):
    from datetime import date

    from execution.rule_studies import KIND_ENTRY, RuleStudy

    return RuleStudy(
        study_id="s3_entry_rules", title="test entry study", doc_path="docs/experiments/s3_entry_rules.md",
        start_date=date(2026, 11, 25), kind=KIND_ENTRY, arms={a: 2.5 for a in profiles},
        entry_profiles=profiles, planned_days=60, min_divergent_weeks=8, min_agreement_entries=30, max_row_lost_share=0.10, benchmark_symbol="SPY",
    )


def _capped_profiles():
    from execution.rule_studies import EntryArmProfile as P

    return {"A": P(3, 2, 0.10, 0.25, False), "B": P(None, None, 0.10, 0.25, False),
            "C": P(3, 2, None, 0.25, False), "D": P(3, 2, 0.10, 0.50, False),
            "E": P(3, 2, 0.10, 1.00, False), "F": P(3, 2, 0.10, 0.25, True)}


# A TEST-LOCAL entry study (arm A with every cap on, B-F one change each), so
# these runner tests do not depend on the registry's current arm values.
S3 = _entry_study(_capped_profiles())
# A Wednesday 15:00 UTC = 10:00 ET, on the S3 start date.
T3 = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
LIVE3 = SimpleNamespace(
    PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5, PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=3,
    PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=2, PAPER_PIPELINE_MAX_RUNUP_20D=0.10,
    HMM_BEAR_MIN_SIZE_MULTIPLIER=0.25, PAPER_PIPELINE_SKIP_REGIME_GATES=True,
    HMM_REGIME_GATE_MODE="size_down", MAX_POSITION_WEIGHT=0.10,
)


@pytest.fixture
def entry_pause(monkeypatch):
    """Entry-study pause verdict under test control (exit studies keep the
    real rule), so these tests pin the runner, not the pause vocabulary."""
    from execution import rule_studies

    real = rule_studies.pause_reason
    state = {"reason": None}

    def fake(study, settings_obj=None):
        if getattr(study, "kind", None) == rule_studies.KIND_ENTRY:
            return state["reason"]
        return real(study, settings_obj)

    monkeypatch.setattr(rule_studies, "pause_reason", fake)
    return state


def _cand3(sym, outcome="taken", reason="submitted", sector="Tech", price=100.0, ew=0.02, **kw):
    d = {"symbol": sym, "outcome": outcome, "reason": reason, "sector": sector,
         "decision_price": price, "effective_weight": ew, "kelly_target": ew,
         "regime_multiplier": 0.6, "hmm_risk_on_probability": 0.6, "roc_20": 0.01,
         "rule_regime": None}
    d.update(kw)
    return d


_MISSING = object()


def _ec(*cands, decided=T3, cycle="cyc-1", kill_switch_active=False, open_at_start=()):
    """The lead's entry_candidates contract; ``_MISSING`` leaves a key out."""
    ec = {"cycle_id": cycle, "decided_at": decided, "candidates": list(cands)}
    if kill_switch_active is not _MISSING:
        ec["kill_switch_active"] = kill_switch_active
    if open_at_start is not _MISSING:
        ec["open_at_start"] = [{"symbol": s, "entry_ts": None} if isinstance(s, str) else s
                               for s in open_at_start]
    return ec


def _run3(store, ec, now=T3, paper=None, df=None, studies=(S3,), **kw):
    if df is None:
        if ec:
            df = _df(*[(c["symbol"], "BUY", c["decision_price"] or 1.0, 2.0) for c in ec["candidates"]])
        else:
            df = _df(("AAPL", "HOLD", 100.0, 2.0))
    return _run(store, paper or FakePaperStore(), df, now=now, settings_obj=LIVE3,
                studies=list(studies), entry_candidates=ec, **kw)


def _s3(store):
    return store.read_frame("s3_entry_rules")


def test_entry_study_opens_no_exit_style_legs_from_main_pipeline_entries(tmp_path, entry_pause):
    st = _store(tmp_path)
    paper = _paper(ts=datetime(2026, 11, 25, 14, 45))
    s = _run(st, paper, _df(("AAPL", "BUY", 101.0, 2.0)), now=T3, settings_obj=LIVE3,
             studies=[get_study("s2_atr_stop"), S3])
    assert s["error"] is None
    assert s["studies"]["s2_atr_stop"]["opened"] == 3
    assert s["studies"]["s3_entry_rules"]["opened"] == 0
    assert s["studies"]["s3_entry_rules"]["entry"]["skipped_reason"] == "no_candidates"
    assert set(st.read_frame()["study_id"]) == {"s2_atr_stop"}
    assert rsh.plan_new_legs(S3, positions=paper.positions, entry_ts_by_symbol=paper.entry_ts,
                             entry_indicators_by_symbol={}, rows={}, existing_entries=set()) == ([], {})


def test_entry_candidates_open_one_leg_per_entering_arm(tmp_path, entry_pause):
    st = _store(tmp_path)
    s = _run3(st, _ec(_cand3("AAA"), _cand3("BBB", "skipped", "runup_20d_above_max", ew=None,
                                            kelly_target=0.03, roc_20=0.3)))
    assert s["error"] is None
    e = s["studies"]["s3_entry_rules"]["entry"]
    assert e["candidates"] == 2 and e["skipped_reason"] is None and e["error"] is None
    legs = _s3(st)
    # AAA in all six arms; BBB (run-up-skipped live) in C only.
    assert len(legs) == 7 and s["opened"] == 7
    assert sorted(legs[legs["symbol"] == "BBB"]["arm"]) == ["C"]
    assert e["arms"]["C"] == {"planned": 2, "opened": 2, "skipped": {}}
    assert e["arms"]["A"]["skipped"] == {"runup_20d_above_max": 1}
    assert legs[(legs["arm"] == "C") & (legs["symbol"] == "BBB")]["weight"].iloc[0] == pytest.approx(0.03)
    a = legs[(legs["arm"] == "A") & (legs["symbol"] == "AAA")].iloc[0]
    assert a["source_entry_ts"] == pd.Timestamp(T3) and a["source_entry_price"] == 100.0
    assert a["weight"] == pytest.approx(0.02) and a["atr_multiple"] == 2.5 and a["entry_atr"] == 2.0
    e_leg = legs[(legs["arm"] == "E") & (legs["symbol"] == "AAA")].iloc[0]
    assert e_leg["weight"] == pytest.approx(0.02 / 0.6)


def test_entry_legs_respect_may_persist(tmp_path, entry_pause):
    st = _store(tmp_path)
    s = _run3(st, _ec(_cand3("AAA")), may=lambda: False)
    assert s["persist_blocked"] is True and s["opened"] == 0
    assert st.read_frame().empty


@pytest.mark.parametrize("allowed", [0, 1, 2, 5])
def test_entry_legs_are_all_or_nothing_across_arms(tmp_path, entry_pause, monkeypatch, allowed):
    # may_persist flips False after `allowed` calls: the study's legs for this
    # cycle land for every arm or for none, never for some arms only.
    st = _store(tmp_path)
    calls = []

    def may():
        calls.append(1)
        return len(calls) <= allowed

    s = _run3(st, _ec(_cand3("AAA"), _cand3("BBB", sector="Health")), may=may)
    legs = _s3(st)
    assert len(legs) in (0, 12)
    if len(legs):
        assert sorted(set(legs["arm"])) == list(S3.arm_ids)
    else:
        assert s["persist_blocked"] is True and s["opened"] == 0


def test_entry_legs_are_one_store_write(tmp_path, entry_pause, monkeypatch):
    st = _store(tmp_path)
    calls = []
    real = st.open_legs_and_record_run

    def spy(legs, **kw):
        legs = list(legs)
        calls.append(sorted({leg["arm"] for leg in legs}))
        return real(legs, **kw)

    monkeypatch.setattr(st, "open_legs_and_record_run", spy)
    gates = []
    s = _run3(st, _ec(_cand3("AAA"), _cand3("BBB", "skipped", "runup_20d_above_max", ew=None,
                                            kelly_target=0.03, roc_20=0.3)),
              may=lambda: gates.append(1) or True)
    assert calls == [list(S3.arm_ids)] and len(gates) == 1
    arms = s["studies"]["s3_entry_rules"]["entry"]["arms"]
    assert {a: v["opened"] for a, v in arms.items()} == {"A": 1, "B": 1, "C": 2, "D": 1, "E": 1, "F": 1}
    # Re-running the cycle inserts nothing and every arm reports 0 opened.
    s = _run3(st, _ec(_cand3("AAA"), _cand3("BBB", "skipped", "runup_20d_above_max", ew=None,
                                            kelly_target=0.03, roc_20=0.3)))
    assert s["opened"] == 0
    assert all(v["opened"] == 0 for v in s["studies"]["s3_entry_rules"]["entry"]["arms"].values())


def _stop_arm_leg(st, arm, sym, when):
    legs = _s3(st)
    leg_id = int(legs[(legs["arm"] == arm) & (legs["symbol"] == sym)]["id"].iloc[0])
    st.close_leg(leg_id, exit_ts=when, exit_price=90.0, close_reason="stop_atr", exit_cycle_id="x",
                 gross_ret=-0.1, net_ret=-0.1, holding_days=0.1)


def test_arm_own_stop_blocks_reentry_through_the_live_cooldown_window(tmp_path, entry_pause):
    # X is run-up-skipped live, so only arm C holds it: no live stop record exists.
    st = _store(tmp_path)
    x = lambda: _cand3("X", "skipped", "runup_20d_above_max", ew=None, kelly_target=0.02, roc_20=0.3)  # noqa: E731
    _run3(st, _ec(x()))
    assert sorted(_s3(st)["arm"]) == ["C"]
    _stop_arm_leg(st, "C", "X", T3 + timedelta(minutes=30))
    # Cooldown 5 days: a stop on ET day D blocks re-entry through D + 5.
    cfg = SimpleNamespace(**{**vars(LIVE3), "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS": 5})
    for days in (0, 1, 5):
        now = T3 + timedelta(days=days, hours=1)
        s = _run(st, FakePaperStore(), _df(("X", "BUY", 100.0, 2.0)), now=now, settings_obj=cfg,
                 studies=[S3], entry_candidates=_ec(x(), decided=now, cycle=f"c{days}"))
        arms = s["studies"]["s3_entry_rules"]["entry"]["arms"]
        assert arms["C"]["planned"] == 0 and arms["C"]["skipped"] == {"stop_reentry_cooldown": 1}, days
    now = T3 + timedelta(days=6, hours=1)
    s = _run(st, FakePaperStore(), _df(("X", "BUY", 100.0, 2.0)), now=now, settings_obj=cfg,
             studies=[S3], entry_candidates=_ec(x(), decided=now, cycle="c6"))
    assert s["studies"]["s3_entry_rules"]["entry"]["arms"]["C"]["planned"] == 1


@pytest.mark.parametrize("override", [{"PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS": 0},
                                      {"PAPER_PIPELINE_ATR_STOP_MULTIPLE": 0.0}])
def test_no_arm_cooldown_when_the_live_cooldown_is_off(tmp_path, entry_pause, override):
    st = _store(tmp_path)
    x = lambda: _cand3("X", "skipped", "runup_20d_above_max", ew=None, kelly_target=0.02, roc_20=0.3)  # noqa: E731
    _run3(st, _ec(x()))
    _stop_arm_leg(st, "C", "X", T3 + timedelta(minutes=30))
    cfg = SimpleNamespace(**{**vars(LIVE3), "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS": 5, **override})
    now = T3 + timedelta(hours=2)
    s = _run(st, FakePaperStore(), _df(("X", "BUY", 100.0, 2.0)), now=now, settings_obj=cfg,
             studies=[S3], entry_candidates=_ec(x(), decided=now, cycle="c2"))
    assert s["studies"]["s3_entry_rules"]["entry"]["arms"]["C"]["planned"] == 1


def test_arm_cooldown_is_per_arm_and_ignores_signal_exits(tmp_path, entry_pause):
    st = _store(tmp_path)
    _run3(st, _ec(_cand3("X")))  # every arm holds X
    legs = _s3(st)
    for _, leg in legs.iterrows():
        reason = "stop_atr" if leg["arm"] == "B" else "signal_sell"
        st.close_leg(int(leg["id"]), exit_ts=T3 + timedelta(minutes=30), exit_price=95.0,
                     close_reason=reason, exit_cycle_id="x", gross_ret=-0.05, net_ret=-0.05,
                     holding_days=0.1)
    cfg = SimpleNamespace(**{**vars(LIVE3), "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS": 5})
    now = T3 + timedelta(hours=2)
    s = _run(st, FakePaperStore(), _df(("X", "BUY", 100.0, 2.0)), now=now, settings_obj=cfg,
             studies=[S3], entry_candidates=_ec(_cand3("X"), decided=now, cycle="c2"))
    arms = s["studies"]["s3_entry_rules"]["entry"]["arms"]
    assert arms["B"]["skipped"] == {"stop_reentry_cooldown": 1}
    assert all(arms[a]["planned"] == 1 for a in "ACDEF")


def test_entry_legs_need_the_market_open(tmp_path, entry_pause):
    st = _store(tmp_path)
    s = _run3(st, _ec(_cand3("AAA")), market_open=False)
    assert s["ran"] is False and st.read_frame().empty


def test_paused_entry_study_opens_nothing(tmp_path, entry_pause):
    st = _store(tmp_path)
    entry_pause["reason"] = "control_setting_changed:PAPER_PIPELINE_MAX_RUNUP_20D=0.2"
    s = _run3(st, _ec(_cand3("AAA")))
    assert s["studies"]["s3_entry_rules"]["paused"].startswith("control_setting_changed")
    assert s["opened"] == 0 and st.read_frame().empty


def test_entry_legs_are_idempotent_per_decision(tmp_path, entry_pause):
    st = _store(tmp_path)
    ec = _ec(_cand3("AAA"), _cand3("BBB", sector="Health"))
    assert _run3(st, ec)["opened"] == 12
    s = _run3(st, ec)
    assert s["opened"] == 0 and len(_s3(st)) == 12


def test_stale_and_pre_start_candidates_open_nothing(tmp_path, entry_pause):
    st = _store(tmp_path)
    s = _run3(st, _ec(_cand3("AAA"), decided=T3 - timedelta(days=1)))
    assert s["studies"]["s3_entry_rules"]["entry"]["skipped_reason"] == "before_study_start"
    s = _run3(st, _ec(_cand3("AAA")), now=T3 + timedelta(days=1))
    assert s["studies"]["s3_entry_rules"]["entry"]["skipped_reason"] == "late_open"
    assert st.read_frame().empty


@pytest.mark.parametrize("bad,why", [
    ({"candidates": "x", "decided_at": T3}, "candidates_malformed"),
    ({"candidates": [], "decided_at": T3}, "no_candidates"),
    ({"decided_at": "garbage", "candidates": [{}]}, "candidates_malformed"),
    ("not a mapping", "candidates_malformed"),
])
def test_malformed_candidates_are_reported_not_raised(tmp_path, entry_pause, bad, why):
    st = _store(tmp_path)
    s = _run(st, FakePaperStore(), _df(("AAA", "BUY", 1.0, 1.0)), now=T3, settings_obj=LIVE3,
             studies=[S3], entry_candidates=bad)
    assert s["error"] is None and s["opened"] == 0
    assert s["studies"]["s3_entry_rules"]["entry"]["skipped_reason"] == why


def test_entry_legs_exit_through_the_shared_loop(tmp_path, entry_pause):
    st = _store(tmp_path)
    _run3(st, _ec(_cand3("AAA")))
    s = _run3(st, None, now=T3 + timedelta(hours=1), df=_df(("AAA", "SELL", 98.0, 2.0)))
    assert s["closed"] == 6 and s["closed_by_reason"] == {"signal_sell": 6}
    legs = _s3(st)
    assert set(legs["status"]) == {"closed"} and set(legs["gross_ret"].round(6)) == {-0.02}


def test_entry_leg_atr_stop_uses_the_decision_row_atr(tmp_path, entry_pause):
    st = _store(tmp_path)
    _run3(st, _ec(_cand3("AAA")))  # row ATR 2.0 -> stop at 100 - 2.5 x 2 = 95
    s = _run3(st, None, now=T3 + timedelta(hours=1), df=_df(("AAA", "HOLD", 95.5, 9.0)))
    assert s["closed"] == 0
    s = _run3(st, None, now=T3 + timedelta(hours=2), df=_df(("AAA", "HOLD", 95.0, 9.0)))
    assert s["closed_by_reason"] == {"stop_atr": 6}


def test_daily_cap_counts_the_arms_earlier_legs_this_session(tmp_path, entry_pause):
    st = _store(tmp_path)
    _run3(st, _ec(_cand3("X1", sector="S1"), _cand3("X2", sector="S2")))
    later = T3 + timedelta(minutes=15)
    s = _run3(st, _ec(_cand3("Y1", sector="S3"), _cand3("Y2", sector="S4"), decided=later, cycle="cyc-2"),
              now=later)
    arms = s["studies"]["s3_entry_rules"]["entry"]["arms"]
    assert arms["A"]["planned"] == 1 and arms["A"]["skipped"] == {"daily_entry_cap": 1}
    assert arms["B"]["planned"] == 2
    # Next session the daily count starts again.
    nxt = T3 + timedelta(days=1)
    s = _run3(st, _ec(_cand3("Z1", sector="S5"), decided=nxt, cycle="cyc-3"), now=nxt)
    assert s["studies"]["s3_entry_rules"]["entry"]["arms"]["A"]["planned"] == 1


def test_pre_study_positions_count_toward_the_sector_cap(tmp_path, entry_pause):
    st = _store(tmp_path)
    paper = FakePaperStore(
        positions=[{"symbol": "OLD1", "qty": 1.0, "avg_entry_price": 10.0},
                   {"symbol": "NEW1", "qty": 1.0, "avg_entry_price": 10.0}],
        entry_ts={"OLD1": datetime(2026, 11, 20, 15, 0), "NEW1": datetime(2026, 11, 25, 14, 0)},
    )
    df = _df(("OLD1", "HOLD", 10.0, 1.0), ("NEW1", "HOLD", 10.0, 1.0),
             ("T1", "BUY", 100.0, 2.0), ("T2", "BUY", 100.0, 2.0)).assign(sector="Tech")
    _seed_leg(st, "NEW1", arms="A")  # S3 took NEW1 in its entry cycle (arm A only, here)
    s = _run3(st, _ec(_cand3("T1"), _cand3("T2"), open_at_start=["OLD1", "NEW1"]), paper=paper, df=df)
    e = s["studies"]["s3_entry_rules"]["entry"]
    arms = e["arms"]
    # OLD1 (pre-study, Tech) + T1 fill Tech's two slots in arm C; NEW1 is
    # post-start with an arm-A leg (the arms' own legs stand for it), so it
    # is not counted again as a holding.
    assert arms["C"]["planned"] == 1 and arms["C"]["skipped"] == {"sector_cap": 1}
    assert arms["B"]["planned"] == 2
    assert e["pre_study_source"] == "open_at_start" and e["pre_study_unresolved"] == 0
    assert e["pre_study_exogenous_post_start"] == 0


def _seed_leg(st, sym, arms="ABCDEF", ts=datetime(2026, 11, 25, 14, 0, tzinfo=timezone.utc)):
    """Legs the study opened for ``sym`` in an earlier cycle (decision time ``ts``)."""
    st.open_legs([{"study_id": "s3_entry_rules", "arm": a, "symbol": sym, "source_entry_ts": ts,
                   "source_entry_price": 10.0, "atr_multiple": 2.5, "entry_atr": 1.0,
                   "atr_source": "decision_row", "weight": 0.02} for a in arms],
                 opened_at=ts, opened_cycle_id="earlier")


def test_live_position_the_study_missed_counts_like_a_pre_study_holding(tmp_path, entry_pause):
    # NEW1 was bought live after the start in a cycle where S3 opened no legs
    # (timeout / error / pause): no arm-A leg. Live then takes T1 and skips T2
    # at sector_cap (NEW1 + T1 fill Tech); arm A must skip T2 exactly so.
    st = _store(tmp_path)
    paper = FakePaperStore(positions=[{"symbol": "NEW1", "qty": 1.0, "avg_entry_price": 10.0}],
                           entry_ts={"NEW1": datetime(2026, 11, 25, 14, 0)})
    ec = _ec(_cand3("T1"), _cand3("T2", "skipped", "sector_cap"), open_at_start=["NEW1"])
    s = _run3(st, ec, paper=paper, df=_tech_df("NEW1"))
    e = s["studies"]["s3_entry_rules"]["entry"]
    assert e["pre_study_exogenous_post_start"] == 1
    legs = _s3(st)
    assert sorted(legs[legs["arm"] == "A"]["symbol"]) == ["T1"]
    assert e["arms"]["A"]["skipped"] == {"sector_cap": 1}
    assert sorted(legs[legs["arm"] == "B"]["symbol"]) == ["T1", "T2"]  # no sector cap


def test_a_missed_live_entry_today_counts_toward_the_daily_cap(tmp_path, entry_pause):
    # Arm A's daily cap is 3; NEW1 (bought live at 09:00 ET today, no A leg)
    # uses one slot, so only two of three candidates enter.
    st = _store(tmp_path)
    paper = FakePaperStore(positions=[{"symbol": "NEW1", "qty": 1.0, "avg_entry_price": 10.0}],
                           entry_ts={"NEW1": datetime(2026, 11, 25, 14, 0)})
    ec = _ec(*[_cand3(f"X{i}", sector=f"S{i}") for i in range(3)], open_at_start=["NEW1"])
    s = _run3(st, ec, paper=paper)
    arms = s["studies"]["s3_entry_rules"]["entry"]["arms"]
    assert arms["A"]["planned"] == 2 and arms["A"]["skipped"] == {"daily_entry_cap": 1}
    assert arms["B"]["planned"] == 3  # no daily cap


def test_a_live_entry_the_arm_already_made_today_is_not_counted_twice(tmp_path, entry_pause):
    # Every arm took NEW1 earlier today (its own leg counts it): no double count.
    st = _store(tmp_path)
    _seed_leg(st, "NEW1")
    paper = FakePaperStore(positions=[{"symbol": "NEW1", "qty": 1.0, "avg_entry_price": 10.0}],
                           entry_ts={"NEW1": datetime(2026, 11, 25, 14, 0)})
    ec = _ec(*[_cand3(f"X{i}", sector=f"S{i}") for i in range(3)], open_at_start=["NEW1"])
    s = _run3(st, ec, paper=paper)
    e = s["studies"]["s3_entry_rules"]["entry"]
    assert e["pre_study_exogenous_post_start"] == 0
    assert e["arms"]["A"]["planned"] == 2  # 3 - its own NEW1 leg


def _tech_df(*held):
    """T1/T2 BUY rows plus a HOLD row (sector Tech) for each held symbol."""
    rows = [(s, "HOLD", 10.0, 1.0) for s in held] + [("T1", "BUY", 100.0, 2.0), ("T2", "BUY", 100.0, 2.0)]
    return _df(*rows).assign(sector="Tech")


def _sector_planned(s):
    return s["studies"]["s3_entry_rules"]["entry"]["arms"]["A"]["planned"]


def test_pre_study_holding_sold_this_cycle_still_counts(tmp_path, entry_pause):
    # OLD1 was open at cycle start and sold by this cycle's exits: the paper
    # store no longer holds it, its closed row (this session) gives the entry.
    st = _store(tmp_path)
    paper = FakePaperStore(closed=[{
        "symbol": "OLD1", "strategy_id": "main_pipeline", "entry_ts": "2026-11-20T15:00:00+00:00",
        "exit_ts": (T3 - timedelta(minutes=1)).isoformat(),
    }])
    s = _run3(st, _ec(_cand3("T1"), _cand3("T2"), open_at_start=["OLD1"]), paper=paper,
              df=_tech_df("OLD1"))
    assert _sector_planned(s) == 1  # OLD1 + T1 fill Tech
    assert s["studies"]["s3_entry_rules"]["entry"]["pre_study_unresolved"] == 0


def test_post_study_holding_sold_this_cycle_does_not_count(tmp_path, entry_pause):
    st = _store(tmp_path)
    paper = FakePaperStore(closed=[
        {"symbol": "NEW1", "strategy_id": "main_pipeline", "entry_ts": "2026-11-25T14:00:00+00:00",
         "exit_ts": (T3 - timedelta(minutes=1)).isoformat()},
        # An older close of the same symbol in another session, and a sleeve's: ignored.
        {"symbol": "NEW1", "strategy_id": "main_pipeline", "entry_ts": "2026-11-01T14:00:00+00:00",
         "exit_ts": "2026-11-10T15:00:00+00:00"},
    ])
    _seed_leg(st, "NEW1", arms="A")
    s = _run3(st, _ec(_cand3("T1"), _cand3("T2"), open_at_start=["NEW1"]), paper=paper,
              df=_tech_df("NEW1"))
    # Post-start with an arm-A leg: arm C (no NEW1 leg of its own) does not count it.
    assert s["studies"]["s3_entry_rules"]["entry"]["arms"]["C"]["planned"] == 2
    assert s["studies"]["s3_entry_rules"]["entry"]["pre_study_exogenous_post_start"] == 0


def test_unresolved_open_at_start_entry_counts_as_pre_study(tmp_path, entry_pause):
    st = _store(tmp_path)
    paper = FakePaperStore(closed=[  # a close in another session, or by a sleeve: no match
        {"symbol": "GONE", "strategy_id": "module/x", "entry_ts": "2026-11-25T14:00:00+00:00",
         "exit_ts": (T3 - timedelta(minutes=1)).isoformat()},
        {"symbol": "GONE", "strategy_id": "main_pipeline", "entry_ts": "2026-11-25T14:00:00+00:00",
         "exit_ts": "2026-11-24T15:00:00+00:00"},
    ])
    s = _run3(st, _ec(_cand3("T1"), _cand3("T2"), open_at_start=["GONE"]), paper=paper,
              df=_tech_df("GONE"))
    e = s["studies"]["s3_entry_rules"]["entry"]
    assert _sector_planned(s) == 1 and e["pre_study_unresolved"] == 1


def test_closed_trades_read_failure_is_unresolved_not_a_raise(tmp_path, entry_pause):
    st = _store(tmp_path)
    paper = FakePaperStore(closed_error=RuntimeError("db locked"))
    s = _run3(st, _ec(_cand3("T1"), _cand3("T2"), open_at_start=["GONE"]), paper=paper,
              df=_tech_df("GONE"))
    assert s["error"] is None and _sector_planned(s) == 1
    assert s["studies"]["s3_entry_rules"]["entry"]["pre_study_unresolved"] == 1


def test_open_at_start_entry_ts_is_used_when_given(tmp_path, entry_pause):
    st = _store(tmp_path)
    ec = _ec(_cand3("T1"), _cand3("T2"),
             open_at_start=[{"symbol": "OLD1", "entry_ts": "2026-11-20T15:00:00+00:00"},
                            {"symbol": "NEW1", "entry_ts": "2026-11-25T14:00:00+00:00"}])
    _seed_leg(st, "NEW1", arms="A")
    s = _run3(st, ec, df=_tech_df("OLD1", "NEW1"))
    assert s["studies"]["s3_entry_rules"]["entry"]["arms"]["C"]["planned"] == 1  # OLD1 + T1


def test_an_open_position_bought_this_cycle_is_resolved_from_its_earlier_close(tmp_path, entry_pause):
    # OLD1 open at start (pre-study), sold and re-bought this cycle: the open
    # row's entry is at/after the decision, so the closed row decides.
    st = _store(tmp_path)
    paper = FakePaperStore(
        positions=[{"symbol": "OLD1", "qty": 1.0, "avg_entry_price": 10.0}],
        entry_ts={"OLD1": datetime(2026, 11, 25, 15, 0, 30)},
        closed=[{"symbol": "OLD1", "strategy_id": "main_pipeline", "entry_ts": "2026-11-20T15:00:00+00:00",
                 "exit_ts": (T3 + timedelta(seconds=10)).isoformat()}],
    )
    s = _run3(st, _ec(_cand3("T1"), _cand3("T2"), open_at_start=["OLD1"]), paper=paper,
              df=_tech_df("OLD1"))
    assert _sector_planned(s) == 1


def test_missing_open_at_start_falls_back_to_the_paper_store_with_a_warning(tmp_path, entry_pause, caplog):
    import logging

    st = _store(tmp_path)
    paper = FakePaperStore(positions=[{"symbol": "OLD1", "qty": 1.0, "avg_entry_price": 10.0}],
                           entry_ts={"OLD1": datetime(2026, 11, 20, 15, 0)})
    with caplog.at_level(logging.WARNING, logger=rsh.logger.name):
        s = _run3(st, _ec(_cand3("T1"), _cand3("T2"), open_at_start=_MISSING), paper=paper,
                  df=_tech_df("OLD1"))
    assert _sector_planned(s) == 1
    assert s["studies"]["s3_entry_rules"]["entry"]["pre_study_source"] == "paper_store_fallback"
    assert any("open_at_start" in r.getMessage() for r in caplog.records)


# -- cycle-wide blocks through the runner --------------------------------------

def _arm_only_ec(**kw):
    return _ec(_cand3("T1"), _cand3("RUN", "skipped", "runup_20d_above_max", ew=None,
                                     kelly_target=0.03, roc_20=0.3, sector="Health"), **kw)


@pytest.mark.parametrize("ks,cause", [(True, "kill_switch_active"), (None, "kill_switch_unknown"),
                                      (_MISSING, "kill_switch_unknown")])
def test_kill_switch_state_withholds_arm_only_entries(tmp_path, entry_pause, ks, cause):
    st = _store(tmp_path)
    s = _run3(st, _arm_only_ec(kill_switch_active=ks))
    e = s["studies"]["s3_entry_rules"]["entry"]
    assert e["cycle_block"] == cause
    legs = _s3(st)
    assert set(legs["symbol"]) == {"T1"} and len(legs) == 6  # live's own entry, every arm
    assert e["arms"]["C"]["skipped"] == {f"cycle_blocked:{cause}": 1}
    assert e["run_recorded"] is True  # the session was still observed


def test_kill_switch_off_lets_arm_only_entries_open(tmp_path, entry_pause):
    st = _store(tmp_path)
    s = _run3(st, _arm_only_ec())
    assert s["studies"]["s3_entry_rules"]["entry"]["cycle_block"] is None
    legs = _s3(st)
    assert sorted(legs[legs["symbol"] == "RUN"]["arm"]) == ["C"]


def test_account_level_risk_gate_reason_withholds_arm_only_entries(tmp_path, entry_pause):
    st = _store(tmp_path)
    ec = _ec(_cand3("T1"), _cand3("RUN", "skipped", "runup_20d_above_max", ew=None,
                                  kelly_target=0.03, roc_20=0.3, sector="Health"),
             _cand3("L", "skipped", "risk_gate:daily_loss_limit", sector="Energy"))
    s = _run3(st, ec)
    assert s["studies"]["s3_entry_rules"]["entry"]["cycle_block"] == "live:risk_gate:daily_loss_limit"
    assert set(_s3(st)["symbol"]) == {"T1"}


# -- the rule_study_runs marker ------------------------------------------------

def test_marker_recorded_once_per_cycle_and_idempotent(tmp_path, entry_pause):
    st = _store(tmp_path)
    s = _run3(st, _ec(_cand3("AAA")), cycle_id="cyc-1")
    assert s["studies"]["s3_entry_rules"]["entry"]["run_recorded"] is True
    _run3(st, _ec(_cand3("AAA")), cycle_id="cyc-1")  # same cycle again
    later = T3 + timedelta(minutes=15)
    _run3(st, _ec(_cand3("AAA"), decided=later, cycle="cyc-2"), now=later, cycle_id="cyc-2")
    assert st.observed_sessions("s3_entry_rules") == {"2026-11-25"}
    with st.engine.connect() as conn:
        from sqlalchemy import text

        n = conn.execute(text("SELECT COUNT(*) FROM rule_study_runs")).scalar()
    assert n == 2


def test_marker_recorded_for_a_session_with_no_candidates(tmp_path, entry_pause):
    st = _store(tmp_path)
    s = _run3(st, _ec(), df=_df(("AAPL", "HOLD", 100.0, 2.0)))
    e = s["studies"]["s3_entry_rules"]["entry"]
    assert e["skipped_reason"] == "no_candidates" and e["run_recorded"] is True
    assert st.observed_sessions("s3_entry_rules") == {"2026-11-25"}


@pytest.mark.parametrize("case", ["paused", "closed", "persist_blocked", "errored", "not_published",
                                  "late", "malformed"])
def test_no_marker_when_the_entry_phase_did_not_run(tmp_path, entry_pause, monkeypatch, case):
    st = _store(tmp_path)
    kw = {}
    ec = _ec(_cand3("AAA"))
    if case == "paused":
        entry_pause["reason"] = "entry_control_changed:x"
    elif case == "closed":
        kw["market_open"] = False
    elif case == "persist_blocked":
        kw["may"] = lambda: False
    elif case == "errored":
        from execution import entry_rule_arms

        monkeypatch.setattr(entry_rule_arms, "plan_entry_arm_legs",
                            lambda *a, **k: entry_rule_arms.EntryArmPlan(error="boom"))
    elif case == "not_published":
        ec = None
    elif case == "late":
        kw["now"] = T3 + timedelta(days=1)
    elif case == "malformed":
        ec = {"candidates": "x", "decided_at": T3}
    _run3(st, ec, df=_df(("AAA", "BUY", 100.0, 2.0)), **kw)
    assert st.observed_sessions("s3_entry_rules") == set()


def test_marker_write_failure_is_an_entry_error(tmp_path, entry_pause, monkeypatch):
    st = _store(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("runs table locked")

    # The marker insert fails inside the one transaction: the legs roll back too.
    monkeypatch.setattr(st, "_insert_run", boom)
    s = _run3(st, _ec(_cand3("AAA")))
    e = s["studies"]["s3_entry_rules"]["entry"]
    assert s["error"] is None and "runs table locked" in e["error"] and e["run_recorded"] is False
    assert _s3(st).empty and s["opened"] == 0
    assert st.observed_sessions("s3_entry_rules") == set()


def _run_statuses(st):
    from sqlalchemy import text

    with st.engine.connect() as conn:
        return [r[0] for r in conn.execute(text("SELECT status FROM rule_study_runs ORDER BY id"))]


@pytest.mark.parametrize("ks,status", [(None, "unmeasured:kill_switch_unknown"),
                                       (_MISSING, "unmeasured:kill_switch_unknown"),
                                       (True, "ok"), (False, "ok")])
def test_marker_status_marks_an_unknown_kill_switch_unmeasured(tmp_path, entry_pause, ks, status):
    st = _store(tmp_path)
    s = _run3(st, _ec(_cand3("AAA"), kill_switch_active=ks))
    assert s["studies"]["s3_entry_rules"]["entry"]["run_status"] == status
    assert _run_statuses(st) == [status]
    assert st.observed_sessions("s3_entry_rules") == (set() if status != "ok" else {"2026-11-25"})


def test_marker_status_marks_an_unavailable_entry_count_unmeasured(tmp_path, entry_pause):
    st = _store(tmp_path)
    s = _run3(st, _ec(_cand3("AAA"), _cand3("BBB", "skipped", "entry_count_unavailable", sector="Health")))
    assert s["studies"]["s3_entry_rules"]["entry"]["run_status"] == "unmeasured:entry_count_unavailable"
    assert st.observed_sessions("s3_entry_rules") == set()


def test_gate_is_checked_right_before_the_single_write(tmp_path, entry_pause, monkeypatch):
    st = _store(tmp_path)
    order = []
    real = st.open_legs_and_record_run
    monkeypatch.setattr(st, "open_legs_and_record_run",
                        lambda legs, **kw: order.append("write") or real(legs, **kw))
    _run3(st, _ec(_cand3("AAA")), may=lambda: order.append("gate") or True)
    assert order == ["gate", "write"]


def test_taken_candidate_legs_anchor_on_the_live_fill(tmp_path, entry_pause):
    # Live bought AAA at 100.4 (decision quote 100.0); RUN is arm-only (C).
    st = _store(tmp_path)
    _run3(st, _ec(_cand3("AAA", fill_price=100.4),
                  _cand3("RUN", "skipped", "runup_20d_above_max", ew=None, kelly_target=0.03,
                         roc_20=0.3, sector="Health", price=50.0)))
    legs = _s3(st)
    assert set(legs[legs["symbol"] == "AAA"]["source_entry_price"]) == {100.4}
    assert set(legs[legs["symbol"] == "RUN"]["source_entry_price"]) == {50.0}


# -- pauses are logged -----------------------------------------------------------

def test_pause_is_logged_once_per_cycle_and_in_the_summary(tmp_path, entry_pause, caplog):
    import logging

    st = _store(tmp_path)
    entry_pause["reason"] = "entry_control_changed:PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=3 != arm A 2"
    with caplog.at_level(logging.WARNING, logger=rsh.logger.name):
        s = _run3(st, _ec(_cand3("AAA")))
    assert s["paused"] == {"s3_entry_rules": entry_pause["reason"]}
    recs = [r for r in caplog.records if "paused" in r.getMessage()]
    assert len(recs) == 1 and entry_pause["reason"] in recs[0].getMessage()
    assert recs[0].levelno == logging.WARNING


def test_unpaused_cycle_has_an_empty_paused_map(tmp_path, entry_pause):
    s = _run3(_store(tmp_path), _ec(_cand3("AAA")))
    assert s["paused"] == {}


def test_entry_study_failure_does_not_stop_exit_studies(tmp_path, entry_pause, monkeypatch):
    from execution import entry_rule_arms

    def boom(*a, **k):
        raise RuntimeError("arm state broke")

    monkeypatch.setattr(entry_rule_arms, "arm_states_from_legs", boom)
    st = _store(tmp_path)
    paper = _paper(ts=datetime(2026, 11, 25, 14, 45))
    s = _run(st, paper, _df(("AAPL", "BUY", 101.0, 2.0)), now=T3, settings_obj=LIVE3,
             studies=[S3, get_study("s2_atr_stop")], entry_candidates=_ec(_cand3("AAPL")))
    assert s["error"] is None
    assert "arm state broke" in s["studies"]["s3_entry_rules"]["entry"]["error"]
    assert s["studies"]["s2_atr_stop"]["opened"] == 3


def test_entry_legs_never_touch_the_paper_account(tmp_path, entry_pause):
    paper = FakePaperStore()
    _run3(_store(tmp_path), _ec(_cand3("AAA")), paper=paper)
    assert paper.writes == 0


# -- F3 (execution sweep P7): the stop guard's blocked stops are recorded ------------

def test_guard_skip_reason_equals_paper_entry_rules():
    from execution import paper_entry_rules as per

    assert rsh.STOP_SKIP_IMPLAUSIBLE_PRICE_RATIO == per.STOP_SKIP_IMPLAUSIBLE_PRICE_RATIO


@pytest.mark.parametrize("leg_over,row_over,expected", [
    ({}, {"Price": 40.0}, 0.4),                       # gap below 50%: the stop would have fired
    ({"entry_atr": None}, {"Price": 40.0, "ATR": 2.0}, 0.4),  # current row ATR, like the live rule
    ({"entry_atr": None}, {"Price": 40.0, "ATR": float("nan")}, None),  # no ATR: no stop either way
    ({}, {"Price": 50.0}, None),                      # ratio 0.5 is inside the guard band
    ({}, {"Price": 250.0}, None),                     # upper band: a long above 2x is never stopped
    ({"atr_multiple": None}, {"Price": 40.0}, None),
    ({"atr_multiple": 40.0}, {"Price": 40.0}, None),  # stop level 20: not crossed at 40
    ({}, {"Price": 40.0, "Action Signal": "SELL"}, None),  # a signal exit is not a blocked stop
    ({"source_entry_price": None}, {"Price": 40.0}, None),
])
def test_guard_blocked_stop(leg_over, row_over, expected):
    leg = {"symbol": "AAPL", "source_entry_price": 100.0, "entry_atr": 2.0, "atr_multiple": 2.5, **leg_over}
    row = {"Action Signal": "HOLD", "ATR": 9.9, **row_over}
    got = rsh.guard_blocked_stop(leg, row)
    assert got == (pytest.approx(expected) if expected is not None else None)
    # The live decision is untouched: no stop fires below the guard.
    ex, why = rsh.evaluate_leg_exit(leg, row)
    if expected is not None:
        assert ex is None and why == rsh.STOP_SKIP_IMPLAUSIBLE_PRICE_RATIO


def test_a_guard_blocked_stop_is_recorded_and_the_leg_stays_open(tmp_path):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    # A gap from 100 to 40: every arm's stop level is crossed, the guard blocks all three.
    s = _run(st, _paper(), _df(("AAPL", "HOLD", 40.0, 2.0)), now=T0 + timedelta(hours=1))
    assert s["guard_blocked"] == 3 and s["closed"] == 0
    legs = _legs(st)
    assert (legs["status"] == "open").all() and legs["close_reason"].isna().all()
    assert (legs["guard_blocked_cycles"] == 1).all()
    assert legs["guard_min_price_ratio"].tolist() == pytest.approx([0.4, 0.4, 0.4])
    assert (legs["last_price"] == 40.0).all()  # still seen, marked at the row price
    # Deeper the next cycle: counted again, the lowest ratio kept.
    s = _run(st, _paper(), _df(("AAPL", "HOLD", 30.0, 2.0)), now=T0 + timedelta(hours=2))
    legs = _legs(st)
    assert s["guard_blocked"] == 3 and (legs["guard_blocked_cycles"] == 2).all()
    assert legs["guard_min_price_ratio"].tolist() == pytest.approx([0.3, 0.3, 0.3])
    # It later exits on its signal, with its real return: the block stays on the leg.
    s = _run(st, _paper(), _df(("AAPL", "SELL", 35.0, 2.0)), now=T0 + timedelta(hours=3))
    legs = _legs(st)
    assert s["closed_by_reason"] == {"signal_sell": 3}
    assert (legs["close_reason"] == "signal_sell").all() and (legs["guard_blocked_cycles"] == 2).all()


def test_an_ordinary_cycle_records_no_guard_block(tmp_path):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    s = _run(st, _paper(), _df(("AAPL", "HOLD", 99.0, 2.0)), now=T0 + timedelta(hours=1))
    assert s["guard_blocked"] == 0 and _legs(st)["guard_blocked_cycles"].isna().all()


def test_a_failed_guard_record_never_stops_the_cycle(tmp_path, monkeypatch):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))

    def boom(*a, **k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(st, "mark_guard_blocked", boom)
    s = _run(st, _paper(), _df(("AAPL", "HOLD", 40.0, 2.0)), now=T0 + timedelta(hours=1))
    assert s["error"] is None and s["guard_blocked"] == 0 and s["seen"] == 3


def test_may_persist_false_records_no_guard_block(tmp_path):
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    s = _run(st, _paper(), _df(("AAPL", "HOLD", 40.0, 2.0)), now=T0 + timedelta(hours=1), may=lambda: False)
    assert s["persist_blocked"] and _legs(st)["guard_blocked_cycles"].isna().all()


# -- the queue (D1 PR 2): settling, activated studies, unsupported kinds ----

def test_a_study_whose_read_is_frozen_opens_no_new_legs_but_exits_continue(tmp_path, monkeypatch):
    from settings import settings
    from tests.test_rule_study_queue import write_frozen

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "out"))
    st = _store(tmp_path)
    _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)), studies=[S2])
    write_frozen(S2)
    paper = FakePaperStore(
        positions=[{"symbol": "AAPL", "qty": 3.0, "avg_entry_price": 100.0},
                   {"symbol": "MSFT", "qty": 1.0, "avg_entry_price": 400.0}],
        entry_ts={"AAPL": ENTRY_TS, "MSFT": ENTRY_TS + timedelta(minutes=30)},
        indicators={"AAPL": {"atr_at_entry": 2.0}, "MSFT": {"atr_at_entry": 5.0}},
    )
    s = _run(st, paper, _df(("AAPL", "SELL", 99.0, 2.0), ("MSFT", "BUY", 401.0, 5.0)),
             now=T0 + timedelta(hours=1), studies=[S2])
    assert s["settling"] == {"s2_atr_stop": rsh.SETTLING_READ_FROZEN}
    assert s["studies"]["s2_atr_stop"]["settling"] == rsh.SETTLING_READ_FROZEN
    assert s["opened"] == 0 and s["closed"] == 3  # the open legs still exit
    assert "MSFT" not in set(st.read_frame()["symbol"])


def test_an_unreadable_frozen_read_keeps_the_study_collecting(tmp_path, monkeypatch):
    from settings import settings
    from tests.test_rule_study_queue import write_frozen

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "out"))
    write_frozen(S2).write_text("{not json")
    st = _store(tmp_path)
    s = _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)), studies=[S2])
    assert s["settling"] == {} and s["opened"] == 3


def test_an_activated_queued_study_collects_from_its_activation_start(tmp_path, monkeypatch):
    from dataclasses import replace

    from execution import rule_studies as rs
    from settings import settings

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "out"))
    q = sorted(rs.STUDY_QUEUE, key=lambda x: x.position)
    defn = replace(S2, study_id=q[0].study_id, status=rs.STATUS_QUEUED, start_date=None)
    monkeypatch.setattr(rs, "STUDY_QUEUE", (replace(q[0], definition=defn),) + tuple(q[1:]))
    path = rs.activation_path(defn.study_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"study_id": defn.study_id, "start_date": "2026-11-25",
                                "definition_identity": rs.definition_identity(defn)}))
    st = _store(tmp_path)
    # An entry on 2026-11-24 (before the activation start): S2 opens legs, the queued study none.
    s = _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)))
    assert s["studies"][defn.study_id]["opened"] == 0
    assert s["studies"]["s2_atr_stop"]["opened"] == 3
    later = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
    paper = _paper(sym="MSFT", price=400.0, ts=datetime(2026, 11, 25, 14, 45))
    s = _run(st, paper, _df(("MSFT", "BUY", 401.0, 5.0)), now=later)
    assert s["studies"][defn.study_id]["opened"] == 3
    legs = st.read_frame()
    assert set(legs.loc[legs["study_id"] == defn.study_id, "symbol"]) == {"MSFT"}


def test_a_study_of_an_unsupported_kind_is_skipped(tmp_path):
    from dataclasses import replace

    odd = replace(S2, study_id="s9_odd", kind="deferred_entry")
    st = _store(tmp_path)
    s = _run(st, _paper(), _df(("AAPL", "BUY", 101.0, 2.0)), studies=[odd, S2])
    assert s["unsupported"] == {"s9_odd": "deferred_entry"}
    assert "s9_odd" not in s["studies"]
    assert set(st.read_frame()["study_id"]) == {"s2_atr_stop"}


# -- rule study S5 (D2 S5 PR 1): the S2 path is unchanged ------------------------

class _RecordingStore:
    """A real store that records the keyword names of each write call."""

    def __init__(self, inner):
        self._inner = inner
        self.calls = []

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name in ("mark_seen", "close_leg", "bump_missing", "open_legs", "bump_time_stop_wait",
                    "set_time_stop_due"):
            def wrapped(*a, **kw):
                self.calls.append((name, tuple(sorted(kw))))
                return attr(*a, **kw)
            return wrapped
        return attr


def test_an_exit_study_cycle_makes_the_same_store_calls_as_before_s5(tmp_path):
    """S2's writes carry exactly the keywords they did before S5: no high-water
    or wait ids, no exit_session, and its legs keep every S5 column NULL."""
    st = _RecordingStore(_store(tmp_path))
    paper = _paper()
    _run(st, paper, _df(("AAPL", "BUY", 100.0, 2.0)), studies=[S2])
    _run(st, paper, _df(("AAPL", "HOLD", 104.0, 2.0)), now=T0 + timedelta(hours=1), studies=[S2])
    _run(st, paper, _df(("AAPL", "SELL", 103.0, 2.0)), now=T0 + timedelta(hours=2), studies=[S2])
    names = {n for n, _ in st.calls}
    assert names == {"open_legs", "mark_seen", "close_leg"}
    assert set(kw for n, kw in st.calls if n == "mark_seen") == {("price", "seen_at")}
    assert set(kw for n, kw in st.calls if n == "close_leg") == {
        ("close_reason", "exit_cycle_id", "exit_price", "exit_ts", "gross_ret", "holding_days", "net_ret")}
    legs = st.read_frame()
    for c in ("high_water_price", "high_water_at", "high_water_guard_skips", "time_stop_due_date",
              "time_stop_wait_cycles", "exit_session"):
        assert legs[c].isna().all(), c


def test_plan_new_legs_gives_exit_studies_no_s5_state():
    paper = _paper()
    legs, _ = rsh.plan_new_legs(S2, positions=paper.positions, entry_ts_by_symbol=paper.entry_ts,
                                entry_indicators_by_symbol=paper.indicators, rows={}, existing_entries=set(),
                                now=T0)
    assert len(legs) == 3
    for leg in legs:
        assert set(leg) == {"study_id", "arm", "symbol", "source_entry_ts", "source_entry_price", "qty",
                            "market_cap", "atr_multiple", "entry_atr", "atr_source"}
