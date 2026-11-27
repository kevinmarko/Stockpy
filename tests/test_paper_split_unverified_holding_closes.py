"""Batch review #6 (2026-11-27): which closes a late split's unverified path
marks, and the paper-account reset that could let an unverified trade back
into Kelly.

1. ``reset_account`` deleted every paper close but left the unverified-close
   markers. The Kelly ledger row of a marked close survives a reset, and the
   marker reaches it only through the paper close, so the trade re-entered
   Kelly; and because ``paper_closed_trades`` ids are reused after a full
   delete, the stale marker then excluded a new, unrelated close.
2. A missed reverse split whose oversell the ledger booked over several closes:
   the replay ends at the first close, the later close was left with its
   fabricated P&L and never marked.
3. The unverified path marked every post-ex close of the symbol, including a
   correctly booked holding opened after the old one ended.
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from data.paper_account_store import (
    PaperAccountStore,
    PaperClosedTrade,
    PaperOrder,
    UnresolvedUnverifiedCloses,
)
from db_config import session_scope
from tests.test_paper_corporate_actions import EX, _open, _store

PIPE = "main_pipeline"


@pytest.fixture(autouse=True)
def _fills_pass(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)
    monkeypatch.setattr("settings.settings.KELLY_SAMPLE_START_DATE", "", raising=False)
    monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False,
                        raising=False)


def _closes(store):
    with session_scope(store.Session) as s:
        return [(t.trade_id, float(t.qty), float(t.entry_price), float(t.realized_pnl))
                for t in s.query(PaperClosedTrade).order_by(PaperClosedTrade.trade_id)]


def _marked(store):
    return [m["trade_id"] for m in store.unverified_closes()]


# ---------------------------------------------------------------------------
# 1. reset_account
# ---------------------------------------------------------------------------

def _closed_and_marked(store):
    assert store.apply_fill("b-OLD", "OLD", "buy", 10.0, 10.0, strategy_id=PIPE)
    assert store.apply_fill("s-OLD", "OLD", "sell", 10.0, 11.0, strategy_id=PIPE)
    tid = _closes(store)[0][0]
    with store.engine.begin() as c:
        c.execute(text(
            "INSERT INTO paper_trade_exclusions (trade_id, symbol, strategy_id, side, entry_ts, "
            "reason, source, created_at) VALUES (:t, 'OLD', :sid, 'buy', NULL, 'unverified', "
            "'test', '2026-11-26 12:00:00')"), {"t": tid, "sid": PIPE})
    return tid


def test_reset_is_refused_while_a_marker_is_unresolved(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True,
                        raising=False)
    from sizing.kelly import _per_strategy_model_sample

    store = PaperAccountStore()
    tid = _closed_and_marked(store)
    cash = store.get_account().cash
    with pytest.raises(UnresolvedUnverifiedCloses) as err:
        store.reset_account(50_000.0)
    assert err.value.trade_ids == [tid]
    # Nothing changed: the close, the marker and the cash are all still there,
    # and the Kelly sample still leaves the unverified trade out.
    assert [c[0] for c in _closes(store)] == [tid]
    assert _marked(store) == [tid]
    assert store.get_account().cash == pytest.approx(cash)
    kelly = _per_strategy_model_sample(store._transactions_store.closed_trades_df(), PIPE)
    assert len(kelly) == 0


def test_reset_after_resolving_clears_markers_so_a_reused_id_is_not_excluded():
    store = PaperAccountStore()
    tid = _closed_and_marked(store)
    assert store.resolve_unverified_close(tid, "checked against broker statement")
    store.reset_account(100_000.0)
    assert store.unverified_closes(include_resolved=True) == []
    # A new, unrelated close after the reset reuses the id and counts.
    assert store.apply_fill("b-NEW", "NEW", "buy", 10.0, 10.0, strategy_id=PIPE)
    assert store.apply_fill("s-NEW", "NEW", "sell", 10.0, 11.0, strategy_id=PIPE)
    closed = store.get_full_closed_trades(limit=10)
    assert [t["symbol"] for t in closed] == ["NEW"]
    assert closed[0]["trade_id"] == tid          # the id really is reused
    assert not closed[0].get("unverified_reason")


def test_reset_without_marker_table_still_works(tmp_path):
    store = PaperAccountStore(db_url=f"sqlite:///{tmp_path / 'p.db'}")
    with store.engine.begin() as c:
        c.execute(text("DROP TABLE IF EXISTS paper_trade_exclusions"))
    store.reset_account(1_000.0)
    assert store.get_account().cash == pytest.approx(1_000.0)


def test_reset_endpoint_returns_409_and_wipes_nothing(monkeypatch):
    from fastapi import HTTPException

    import api.pilots_api as papi

    store = PaperAccountStore()
    tid = _closed_and_marked(store)
    with pytest.raises(HTTPException) as err:
        papi.post_paper_broker_reset(None)
    assert err.value.status_code == 409
    assert "unresolved" in str(err.value.detail)
    assert [c[0] for c in _closes(store)] == [tid]


# ---------------------------------------------------------------------------
# 2. oversell booked over several closes
# ---------------------------------------------------------------------------

def test_oversell_over_two_closes_marks_both_and_rebooks_neither():
    store = _store()
    _open(store, qty=100.0, price=10.0)          # a 1-for-10 reverse split is missed
    assert store.apply_fill("s1", "X", "sell", 50.0, 100.0, 5.0, strategy_id=PIPE)
    assert store.apply_fill("s2", "X", "sell", 50.0, 100.0, 5.0, strategy_id=PIPE)
    before = _closes(store)
    cash = store.get_account().cash
    res = store.apply_split("X", EX, 1, 10)
    note = res["applied"][0]["note"]
    assert "closed_trades_unmatched=1" in note
    assert "closes_after_holding_ended=1" in note
    assert "unverified_closes_excluded=2" in note
    # Not half-corrected: the first close is not re-booked while the second
    # keeps its phantom P&L. Both stay as booked, both excluded until resolved.
    assert _closes(store) == before
    assert store.get_account().cash == pytest.approx(cash)
    assert _marked(store) == [c[0] for c in before]
    assert all("oversell" in m["reason"] for m in store.unverified_closes())
    closed = store.get_full_closed_trades(limit=10)
    assert all(t.get("unverified_reason") for t in closed)


def test_single_close_oversell_is_still_rebooked():
    """The one-close oversell (#1494/#1508) is unchanged: re-booked, not marked."""
    store = _store()
    _open(store, qty=100.0, price=10.0)
    assert store.apply_fill("s1", "X", "sell", 100.0, 100.0, 5.0, strategy_id=PIPE)
    res = store.apply_split("X", EX, 1, 10)
    note = res["applied"][0]["note"]
    assert "closed_trades_corrected=1" in note
    assert "closes_after_holding_ended" not in note
    assert _marked(store) == []
    (_tid, qty, _entry, _pnl), = _closes(store)
    assert qty == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# 3. a correctly booked holding opened after the old one ended
# ---------------------------------------------------------------------------

def test_unmatched_path_leaves_a_later_holding_alone():
    store = _store()
    _open(store, qty=100.0, price=10.0)
    assert store.apply_fill("sell-x", "X", "sell", 100.0, 100.0, 0.0, strategy_id=PIPE)
    with session_scope(store.Session) as s:      # order history no longer matches the close
        s.query(PaperOrder).filter_by(client_order_id="sell-x").update({"filled_qty": 99.0, "qty": 99.0})
    assert store.apply_fill("re-buy", "X", "buy", 5.0, 100.0, 0.0, strategy_id=PIPE)
    assert store.apply_fill("re-sell", "X", "sell", 5.0, 110.0, 0.0, strategy_id=PIPE)
    old_close, new_close = [c[0] for c in _closes(store)]
    res = store.apply_split("X", EX, 1, 10)
    note = res["applied"][0]["note"]
    assert "closed_trades_unmatched=1" in note
    assert "unverified_closes_excluded=1" in note
    assert _marked(store) == [old_close]
    assert new_close not in _marked(store)


def test_holding_closes_helper_without_end_takes_every_close():
    rows = [PaperClosedTrade(trade_id=i, entry_ts=None, side="buy") for i in (1, 2, 3)]
    assert PaperAccountStore._holding_closes(rows, 1, ended=False) == (rows, 0)
    assert PaperAccountStore._holding_closes(rows, 0, ended=True) == (rows, 0)
    # Fewer closes than reductions: what exists, no trailing count.
    assert PaperAccountStore._holding_closes(rows[:1], 2, ended=True) == (rows[:1], 0)
