"""``paper_position_exit_state`` on ``PaperAccountStore``: the per-entry state
of rule study S5's two adoption keys on main_pipeline's live paper exits
(study automation D2 S5 PR 3, ``.claude/study_automation_d2_s5_implementation_plan.md``
section 5.3).

Pinned here:
* keyed on ``(strategy_id, symbol, entry_ts)``: a reopened position starts
  fresh, a legacy position (no entry time) never has a row;
* every write is idempotent: seeds insert-or-ignore, the mark only rises, a
  due date is set only while missing (or computed for another session count);
* ``apply_exit_state_cycle`` writes one cycle in ONE transaction (a failure
  writes none of it);
* a read-only store refuses writes and reads a missing table as "no state";
* a stock split moves the mark to the new share basis (and, the PR 1 gap this
  PR closes, an S5 shadow leg's mark too).

Real SQLite files under a per-test temp dir.
"""
from __future__ import annotations

import os
import tempfile
from datetime import datetime

import pytest
from sqlalchemy import text

from data.paper_account_store import PaperAccountStore, PaperPosition, PaperPositionExitState
from db_config import session_scope

SID = "main_pipeline"
ENTRY = datetime(2026, 1, 5, 15, 0)  # naive UTC, a Monday regular session
LATER = datetime(2026, 1, 20, 15, 0)
NOW = datetime(2026, 1, 21, 15, 0)


@pytest.fixture(autouse=True)
def _no_bridge(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False, raising=False)


def _url() -> str:
    return "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="exit_state_"), "paper.db")


def _store(url=None) -> PaperAccountStore:
    return PaperAccountStore(db_url=url or _url())


def _hold(store, sym="X", qty=10.0, avg=100.0, ts=ENTRY, sid=SID) -> None:
    with session_scope(store.Session) as s:
        s.query(PaperPosition).filter_by(symbol=sym, strategy_id=sid).delete()
        s.add(PaperPosition(symbol=sym, strategy_id=sid, qty=qty, avg_entry_price=avg, entry_ts=ts))


def _seed(sym="X", ts=ENTRY, px=100.0, sessions=None, due=None):
    return {"symbol": sym, "entry_ts": ts, "high_water_price": px, "time_stop_sessions": sessions,
            "time_stop_due_date": due}


def _rows(store):
    with store.engine.connect() as c:
        return [dict(r._mapping) for r in c.execute(text(
            "SELECT symbol, entry_ts, high_water_price, guard_skips, time_stop_sessions, time_stop_due_date, "
            "time_stop_wait_cycles FROM paper_position_exit_state ORDER BY symbol, entry_ts"))]


def test_the_table_is_created_in_write_mode_with_its_unique_key():
    store = _store()
    from sqlalchemy import inspect

    insp = inspect(store.engine)
    assert insp.has_table("paper_position_exit_state")
    uqs = [set(u["column_names"]) for u in insp.get_unique_constraints("paper_position_exit_state")]
    assert {"strategy_id", "symbol", "entry_ts"} in uqs
    assert PaperPositionExitState.__tablename__ == "paper_position_exit_state"


def test_exit_state_lists_open_positions_with_state_none_before_a_seed():
    store = _store()
    _hold(store, "X")
    _hold(store, "Y", ts=None)  # legacy: entry time unknown
    _hold(store, "Z", sid="module/momentum")  # another strategy: never listed
    st = store.exit_state(SID)
    assert set(st) == {"X", "Y"}
    assert st["X"] == {"entry_ts": ENTRY, "avg_entry_price": 100.0, "qty": 10.0, "state": None}
    assert st["Y"]["entry_ts"] is None and st["Y"]["state"] is None


def test_seed_is_insert_or_ignore_and_skips_unusable_rows():
    store = _store()
    _hold(store, "X")
    assert store.seed_exit_state(SID, [_seed(), _seed(px=float("nan"), sym="Y"), _seed(ts=None, sym="Z")],
                                 now=NOW) == 1
    assert store.seed_exit_state(SID, [_seed(px=150.0)], now=NOW) == 0  # existing row kept
    st = store.exit_state(SID)["X"]["state"]
    assert st["high_water_price"] == 100.0 and st["guard_skips"] == 0 and st["time_stop_wait_cycles"] == 0
    # The seed's mark time is the entry time, not the write time (batch review #12, F2).
    assert st["time_stop_due_date"] is None and st["high_water_at"] == ENTRY


def test_the_mark_only_rises_and_a_rerun_is_a_no_op():
    store = _store()
    _hold(store, "X")
    store.seed_exit_state(SID, [_seed()], now=NOW)
    assert store.raise_high_water(SID, [("X", ENTRY, 110.0)], now=NOW) == 1
    assert store.raise_high_water(SID, [("X", ENTRY, 110.0)], now=NOW) == 0  # same value: no-op
    assert store.raise_high_water(SID, [("X", ENTRY, 105.0)], now=NOW) == 0  # never falls
    assert store.raise_high_water(SID, [("X", ENTRY, float("nan"))], now=NOW) == 0
    assert store.raise_high_water(SID, [("X", ENTRY, -1.0)], now=NOW) == 0
    assert store.exit_state(SID)["X"]["state"]["high_water_price"] == 110.0


def test_a_reopened_position_starts_fresh():
    store = _store()
    _hold(store, "X", ts=ENTRY)
    store.seed_exit_state(SID, [_seed()], now=NOW)
    store.raise_high_water(SID, [("X", ENTRY, 130.0)], now=NOW)
    _hold(store, "X", avg=90.0, ts=LATER)  # closed, then re-bought: a new entry_ts
    st = store.exit_state(SID)["X"]
    assert st["entry_ts"] == LATER and st["state"] is None  # the old entry's mark never matches
    store.seed_exit_state(SID, [_seed(ts=LATER, px=90.0)], now=NOW)
    assert store.exit_state(SID)["X"]["state"]["high_water_price"] == 90.0
    assert [r["high_water_price"] for r in _rows(store)] == [130.0, 90.0]


def test_due_date_set_only_while_missing_or_for_another_count():
    store = _store()
    _hold(store, "X")
    store.seed_exit_state(SID, [_seed()], now=NOW)
    assert store.set_time_stop_due(SID, [("X", ENTRY, 20, None)], now=NOW) == 0  # unknown calendar: NULL stays
    assert store.set_time_stop_due(SID, [("X", ENTRY, 20, "2026-02-03")], now=NOW) == 1
    assert store.set_time_stop_due(SID, [("X", ENTRY, 20, "2026-02-09")], now=NOW) == 0  # set: kept
    assert store.set_time_stop_due(SID, [("X", ENTRY, 10, "2026-01-20")], now=NOW) == 1  # another count
    st = store.exit_state(SID)["X"]["state"]
    assert (st["time_stop_sessions"], st["time_stop_due_date"]) == (10, "2026-01-20")


def test_counters_bump_by_one_per_call():
    store = _store()
    _hold(store, "X")
    store.seed_exit_state(SID, [_seed()], now=NOW)
    assert store.bump_time_stop_wait(SID, [("X", ENTRY)], now=NOW) == 1
    assert store.bump_time_stop_wait(SID, [("X", ENTRY)], now=NOW) == 1
    assert store.bump_exit_guard_skips(SID, [("X", ENTRY), ("NOPE", ENTRY)], now=NOW) == 1
    st = store.exit_state(SID)["X"]["state"]
    assert st["time_stop_wait_cycles"] == 2 and st["guard_skips"] == 1


def test_apply_exit_state_cycle_writes_in_order_in_one_transaction():
    store = _store()
    _hold(store, "X")
    _hold(store, "Y")
    out = store.apply_exit_state_cycle(
        SID, seeds=[_seed("X"), _seed("Y")], due_dates=[("X", ENTRY, 20, "2026-02-03")],
        raises=[("Y", ENTRY, 120.0)], guard_skips=[("X", ENTRY)], waits=[("X", ENTRY)], now=NOW)
    assert out == {"seeded": 2, "due_set": 1, "raised": 1, "guard_skips": 1, "waits": 1}
    st = store.exit_state(SID)
    assert st["X"]["state"]["time_stop_due_date"] == "2026-02-03"
    assert st["X"]["state"]["guard_skips"] == 1 and st["X"]["state"]["time_stop_wait_cycles"] == 1
    assert st["Y"]["state"]["high_water_price"] == 120.0


def test_apply_exit_state_cycle_failure_writes_nothing(monkeypatch):
    store = _store()
    _hold(store, "X")

    def _boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "_raise_high_water", _boom)
    with pytest.raises(RuntimeError):
        store.apply_exit_state_cycle(SID, seeds=[_seed()], raises=[("X", ENTRY, 120.0)], now=NOW)
    assert _rows(store) == []  # the seed rolled back with it


def test_readonly_refuses_writes_and_reads_a_missing_table_as_no_state():
    url = _url()
    writer = _store(url)
    _hold(writer, "X")
    with writer.engine.begin() as c:
        c.execute(text("DROP TABLE paper_position_exit_state"))
    ro = PaperAccountStore(db_url=url, readonly=True)
    assert ro.exit_state(SID)["X"]["state"] is None
    for call in (lambda: ro.seed_exit_state(SID, [_seed()]), lambda: ro.raise_high_water(SID, []),
                 lambda: ro.apply_exit_state_cycle(SID)):
        with pytest.raises(RuntimeError, match="readonly"):
            call()


def test_exit_state_raises_on_a_database_error(monkeypatch):
    store = _store()
    _hold(store, "X")
    store.engine.dispose()
    with store.engine.begin() as c:
        c.execute(text("DROP TABLE paper_positions"))
        c.execute(text("CREATE TABLE paper_positions (symbol TEXT)"))  # a broken schema
    with pytest.raises(Exception):
        store.exit_state(SID)


def test_split_moves_the_mark_to_the_new_basis():
    store = _store()
    store.reset_account(1_000_000.0)
    assert store.apply_fill("open-X", "X", "buy", 100.0, 100.0, 0.0, strategy_id=SID)
    with session_scope(store.Session) as s:
        s.query(PaperPosition).filter_by(symbol="X", strategy_id=SID).update({"entry_ts": ENTRY})
        from data.paper_account_store import PaperOrder

        s.query(PaperOrder).filter_by(client_order_id="open-X").update({"timestamp": ENTRY})
    store.seed_exit_state(SID, [_seed()], now=ENTRY)
    store.raise_high_water(SID, [("X", ENTRY, 120.0)], now=datetime(2026, 2, 1, 15, 0))
    res = store.apply_split("X", "2026-03-02", 4, 1)
    assert res["status"] == "applied" and res["exit_state_rows"] == 1
    st = store.exit_state(SID)["X"]
    assert st["avg_entry_price"] == pytest.approx(25.0)
    assert st["state"]["high_water_price"] == pytest.approx(30.0)
    # The trailing stop on the new basis: mark 30 - 2.5 x ATR 1 = 27.5; 28 holds.
    from execution.paper_entry_rules import evaluate_trailing_stop

    d, why = evaluate_trailing_stop(symbol="X", entry_price=st["avg_entry_price"],
                                    high_water=st["state"]["high_water_price"], price=28.0, entry_atr=1.0,
                                    current_atr=None, multiple=2.5)
    assert d is None and why == "not_triggered"


def test_split_moves_an_s5_shadow_legs_mark_too():
    from data.rule_shadow_store import RuleShadowStore

    store = _store()
    store.reset_account(1_000_000.0)
    assert store.apply_fill("open-X", "X", "buy", 100.0, 100.0, 0.0, strategy_id=SID)
    with session_scope(store.Session) as s:
        s.query(PaperPosition).filter_by(symbol="X", strategy_id=SID).update({"entry_ts": ENTRY})
        from data.paper_account_store import PaperOrder

        s.query(PaperOrder).filter_by(client_order_id="open-X").update({"timestamp": ENTRY})
    shadow = RuleShadowStore(db_url=str(store.engine.url))
    shadow.open_legs([{"study_id": "s5_exit_rules", "arm": "B", "symbol": "X", "source_entry_ts": ENTRY,
                       "source_entry_price": 100.0, "qty": 100.0, "atr_multiple": 2.5, "entry_atr": 4.0,
                       "high_water_price": 100.0, "high_water_guard_skips": 0}], opened_at=ENTRY)
    with store.engine.begin() as c:
        c.execute(text("UPDATE rule_shadow_legs SET high_water_price = 120.0, high_water_at = :t"),
                  {"t": "2026-02-01 15:00:00.000000"})
    assert store.apply_split("X", "2026-03-02", 4, 1)["shadow_legs"] == 1
    with store.engine.connect() as c:
        hw, px = c.execute(text("SELECT high_water_price, source_entry_price FROM rule_shadow_legs")).one()
    assert (hw, px) == (pytest.approx(30.0), pytest.approx(25.0))


# -- batch review #12: split adjustment edge cases (F2, F3, F3b) -------------------

PRE_EX = datetime(2026, 2, 27, 20, 0)  # held at the 2026-03-02 ex-date's prior close
EX_DAY_CYCLE = datetime(2026, 3, 2, 15, 0)  # the ex-date's cycle, split not applied yet (FMP late)


def _held_x(store=None, sym="X", sid=SID, ts=PRE_EX):
    from data.paper_account_store import PaperOrder

    if store is None:
        store = _store()
        store.reset_account(1_000_000.0)
    assert store.apply_fill(f"open-{sym}-{sid}", sym, "buy", 100.0, 100.0, 0.0, strategy_id=sid)
    with session_scope(store.Session) as s:
        s.query(PaperPosition).filter_by(symbol=sym, strategy_id=sid).update({"entry_ts": ts})
        s.query(PaperOrder).filter_by(client_order_id=f"open-{sym}-{sid}").update({"timestamp": ts})
    return store


def _plan_x(store, price):
    from datetime import date
    from types import SimpleNamespace

    import main_orchestrator as mo

    xs = store.exit_state(SID)
    info = xs["X"]
    pos = SimpleNamespace(symbol="X", qty=info["qty"], avg_entry_price=info["avg_entry_price"])
    row = {"Price": price, "ATR": 1.0}
    return mo._plan_exit_rule_stops(positions=[pos], state=xs, fill_rows={"X": row}, eval_rows={"X": row},
                                    entry_indicators={}, atr_multiple=2.5, trailing_on=True,
                                    time_stop_sessions=0, exiting=set(), session_date=date(2026, 3, 3))


def test_a_seed_written_after_the_ex_date_before_the_split_moves_with_the_split():
    """F2: a pre-ex position first seeded on the ex-date (split not applied
    yet) carries its mark as of entry, so the split divides it with the
    position's avg; left at ``now`` it kept 100 against an avg of 25 and the
    next cycle closed it on a false trailing stop."""
    store = _held_x()
    stops, writes, _ = _plan_x(store, 25.0)  # post-split price on the old basis: guard skip
    assert not stops
    assert writes["seeds"] and writes["seeds"][0]["high_water_at"] == PRE_EX
    store.apply_exit_state_cycle(SID, now=EX_DAY_CYCLE, **writes)
    res = store.apply_split("X", "2026-03-02", 4, 1)
    assert res["status"] == "applied" and res["exit_state_rows"] == 1
    st = store.exit_state(SID)["X"]
    assert st["avg_entry_price"] == pytest.approx(25.0)
    assert st["state"]["high_water_price"] == pytest.approx(25.0)
    stops, _, _ = _plan_x(store, 25.0)  # flat on the new basis
    assert "X" not in stops


def test_a_seed_with_no_high_water_at_defaults_to_its_entry_time_not_now():
    store = _store()
    _hold(store, ts=PRE_EX)
    store.seed_exit_state(SID, [_seed(ts=PRE_EX)], now=EX_DAY_CYCLE)
    with store.engine.connect() as c:
        at = c.execute(text("SELECT high_water_at FROM paper_position_exit_state")).scalar()
    assert str(at).startswith("2026-02-27 20:00:00")


def test_a_seed_written_after_the_split_is_applied_is_not_divided_twice():
    store = _held_x()
    assert store.apply_split("X", "2026-03-02", 4, 1)["status"] == "applied"
    stops, writes, _ = _plan_x(store, 25.0)  # seeded at the new-basis avg 25, stamped at entry (pre-ex)
    store.apply_exit_state_cycle(SID, now=EX_DAY_CYCLE, **writes)
    again = store.apply_split("X", "2026-03-02", 4, 1)
    assert again["status"] == "already_applied"
    assert store.exit_state(SID)["X"]["state"]["high_water_price"] == pytest.approx(25.0)


def test_a_spin_off_moves_neither_the_position_nor_its_mark():
    """F3: a not-a-split event leaves the position alone (``not_a_split``),
    so its exit-state mark stays on the same basis too."""
    store = _held_x()
    store.seed_exit_state(SID, [_seed(ts=PRE_EX)], now=PRE_EX)
    store.raise_high_water(SID, [("X", PRE_EX, 130.0)], now=datetime(2026, 2, 28, 15, 0))
    res = store.apply_split("X", "2026-03-02", 1333, 200, split_type="spin-off")
    assert res["skipped"] and res["skipped"][0]["reason"] == "not_a_split:spin-off"
    assert res["exit_state_rows"] == 0
    st = store.exit_state(SID)["X"]
    assert st["avg_entry_price"] == pytest.approx(100.0)
    assert st["state"]["high_water_price"] == pytest.approx(130.0)


def test_only_the_strategies_the_split_applied_to_get_their_marks_moved(monkeypatch):
    """F3: a strategy whose position the split skipped (FILLED orders after
    the ex-date start that cannot be replayed) keeps its mark on its
    unadjusted basis."""
    from data.paper_account_store import PaperOrder

    store = _held_x()
    monkeypatch.setattr(store, "_replay_split", lambda *a, **k: None)  # unreconstructable
    other = "module/momentum"
    _held_x(store, sid=other)
    # The other strategy traded after the ex-date start: the split skips it.
    assert store.apply_fill("add-X-other", "X", "buy", 1.0, 26.0, 0.0, strategy_id=other)
    with session_scope(store.Session) as s:
        s.query(PaperOrder).filter_by(client_order_id="add-X-other").update(
            {"timestamp": datetime(2026, 3, 2, 16, 0)})
    store.seed_exit_state(SID, [_seed(ts=PRE_EX)], now=PRE_EX)
    store.seed_exit_state(other, [_seed(ts=PRE_EX)], now=PRE_EX)
    res = store.apply_split("X", "2026-03-02", 4, 1)
    assert [a["strategy_id"] for a in res["applied"]] == [SID]
    assert [k["strategy_id"] for k in res["skipped"]] == [other]
    assert res["exit_state_rows"] == 1
    with store.engine.connect() as c:
        marks = dict(c.execute(text("SELECT strategy_id, high_water_price FROM paper_position_exit_state")).all())
    assert marks == {SID: pytest.approx(25.0), other: pytest.approx(100.0)}


def test_a_spin_off_leaves_open_shadow_legs_alone():
    """F3b: a not-a-split event never moves the rule-shadow legs either (it
    used to divide their anchor, ATR, last price and mark by the factor)."""
    from data.rule_shadow_store import RuleShadowStore

    store = _held_x()
    shadow = RuleShadowStore(db_url=str(store.engine.url))
    shadow.open_legs([{"study_id": "s5_exit_rules", "arm": "B", "symbol": "X", "source_entry_ts": PRE_EX,
                       "source_entry_price": 100.0, "qty": 100.0, "atr_multiple": 2.5, "entry_atr": 4.0,
                       "high_water_price": 100.0, "high_water_guard_skips": 0}], opened_at=PRE_EX)
    res = store.apply_split("X", "2026-03-02", 1333, 200, split_type="spin-off")
    assert res["shadow_legs"] == 0
    with store.engine.connect() as c:
        row = c.execute(text("SELECT source_entry_price, entry_atr, qty, high_water_price FROM rule_shadow_legs")).one()
    assert tuple(row) == (pytest.approx(100.0), pytest.approx(4.0), pytest.approx(100.0), pytest.approx(100.0))
    # A real split still moves them.
    store2 = _held_x()
    shadow2 = RuleShadowStore(db_url=str(store2.engine.url))
    shadow2.open_legs([{"study_id": "s5_exit_rules", "arm": "B", "symbol": "X", "source_entry_ts": PRE_EX,
                        "source_entry_price": 100.0, "qty": 100.0, "atr_multiple": 2.5, "entry_atr": 4.0,
                        "high_water_price": 100.0, "high_water_guard_skips": 0}], opened_at=PRE_EX)
    assert store2.apply_split("X", "2026-03-02", 4, 1)["shadow_legs"] == 1
