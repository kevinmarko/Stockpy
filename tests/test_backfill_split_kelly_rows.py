"""scripts/backfill_split_kelly_rows.py: the one-off correction of Kelly ledger
rows a late split left on the old share basis before PR #1484.

The pre-#1484 state is built by running a late split with today's code (which
corrects the row) and then putting the trades row, the audit and the split's
records back the way the old code left them. Fixture prices are illustrative.
"""
import json
import os
import tempfile
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from data.paper_account_store import (
    PaperAccountStore,
    PaperClosedTrade,
    PaperCorporateAction,
    PaperCorporateActionEffect,
    PaperOrder,
    PaperPosition,
)
from db_config import session_scope
from scripts import backfill_split_kelly_rows as bf

ENTRY = datetime(2026, 1, 5, 15, 0)
EX = "2026-03-02"


@pytest.fixture(autouse=True)
def _bridge_on(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True, raising=False)
    monkeypatch.setattr("settings.settings.KELLY_SAMPLE_START_DATE", "", raising=False)
    monkeypatch.setattr("alerting.notify", lambda *a, **k: True)


def _pre_1484_state():
    """100 sh @ $100, 40 sold @ $25 before a late 4:1 was applied; the paper
    close is re-booked to $25 but its trades row still says entry $100."""
    url = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="bf_kelly_"), "paper.db")
    store = PaperAccountStore(db_url=url)
    store.reset_account(100_000.0)
    assert store.apply_fill("open", "X", "buy", 100.0, 100.0, 0.0, strategy_id="main_pipeline")
    with session_scope(store.Session) as s:
        s.query(PaperPosition).update({"entry_ts": ENTRY})
        s.query(PaperOrder).filter_by(client_order_id="open").update({"timestamp": ENTRY})
    assert store.apply_fill("cut", "X", "sell", 40.0, 25.0, 0.0, strategy_id="main_pipeline")
    store.apply_split("X", EX, 4, 1)
    with session_scope(store.Session) as s:
        close = s.query(PaperClosedTrade).one()
        tid, pid = close.bridged_trade_id, close.trade_id
        ev = s.get(PaperCorporateAction, ("X", EX, "split"))
        detail = json.loads(ev.detail_json)
        for c in detail["closed_trades_corrected"]:
            c.pop("kelly_row_corrected", None)
            c["kelly_row_not_corrected"] = tid
        ev.detail_json = json.dumps(detail)
        for e in s.query(PaperCorporateActionEffect).filter_by(action_type="split"):
            e.reason = e.reason.replace("kelly_ledger_rows_corrected", "kelly_ledger_rows_not_corrected")
    with store.engine.begin() as c:
        c.execute(text("UPDATE trades SET entry_price = 100.0 WHERE trade_id = :t"), {"t": tid})
        c.execute(text("DELETE FROM trade_corrections"))
    return url, store, tid, pid


def _trade(store, tid):
    with store.engine.connect() as c:
        return dict(c.execute(text("SELECT * FROM trades WHERE trade_id = :t"), {"t": tid}).one()._mapping)


def _kelly_returns(store):
    from sizing.kelly import _clean_trade_returns, _per_strategy_model_sample
    sample = _per_strategy_model_sample(store._transactions_store.closed_trades_df(), "main_pipeline")
    return list(_clean_trade_returns(sample)[1])


def test_dry_run_reports_and_writes_nothing(capsys):
    url, store, tid, _pid = _pre_1484_state()
    before = _trade(store, tid)
    assert bf.main(["--db-url", url]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and f"would correct trades #{tid}" in out and "entry 100 -> 25" in out
    assert _trade(store, tid) == before
    assert store.corporate_action_attention()  # still flagged


def test_apply_corrects_the_row_audits_it_and_clears_attention():
    url, store, tid, _pid = _pre_1484_state()
    assert _kelly_returns(store) == [pytest.approx(-0.75)]
    assert store.corporate_action_attention()
    res = bf.run(url, apply=True)
    assert [c["trades_id"] for c in res["corrected"]] == [tid] and res["problems"] == []
    assert res["effects_marked"] == 1
    row = _trade(store, tid)
    assert (row["entry_price"], row["exit_price"], row["shares"]) == \
        (pytest.approx(25.0), pytest.approx(25.0), pytest.approx(40.0))
    assert _kelly_returns(store) == [pytest.approx(0.0)]
    with store.engine.connect() as c:
        audit = [dict(a._mapping) for a in c.execute(text("SELECT * FROM trade_corrections"))]
    assert [(a["trade_id"], a["field"], a["old_value"], a["new_value"]) for a in audit] == \
        [(tid, "entry_price", 100.0, 25.0)]
    assert "one-off backfill" in audit[0]["reason"]
    assert store.corporate_action_attention() == []
    with session_scope(store.Session) as s:
        reason = s.query(PaperCorporateActionEffect).filter_by(action_type="split").one().reason
    assert "kelly_ledger_rows_backfilled=1" in reason and "not_corrected" not in reason


def test_second_run_finds_it_already_corrected():
    url, store, tid, _pid = _pre_1484_state()
    bf.run(url, apply=True)
    snap = _trade(store, tid)
    res = bf.run(url, apply=True)
    assert res["corrected"] == [] and [c["trades_id"] for c in res["already_corrected"]] == [tid]
    assert _trade(store, tid) == snap
    with store.engine.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM trade_corrections")).scalar() == 1


def test_a_row_that_no_longer_matches_is_left_alone_and_exits_1(capsys):
    url, store, tid, _pid = _pre_1484_state()
    with store.engine.begin() as c:
        c.execute(text("UPDATE trades SET entry_price = 99.0 WHERE trade_id = :t"), {"t": tid})
    assert bf.main(["--db-url", url, "--apply"]) == 1
    assert "NOT corrected" in capsys.readouterr().out
    assert _trade(store, tid)["entry_price"] == pytest.approx(99.0)
    assert store.corporate_action_attention()  # still flagged for the operator


def test_nothing_flagged_is_a_clean_no_op():
    url = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="bf_kelly_"), "paper.db")
    PaperAccountStore(db_url=url).reset_account(100_000.0)
    res = bf.run(url, apply=True)
    assert res["flagged"] == 0 and res["corrected"] == [] and res["problems"] == []
