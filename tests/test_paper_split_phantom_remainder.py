"""Batch review #7 (2026-11-27): a missed reverse split whose ledger sold
every real share but still holds shares.

100 sh bought at $10; a 1-for-10 split is missed, so only 10 shares really
exist. The ledger sells 50 at $100 (that sale already used up the 10 real
shares) and the split is applied before it sells the other 50. Before the
fix, the close was re-booked but the ledger kept an open 50-share position
on the old basis. Selling it later booked +$4,495 of P&L that never
happened, with no unverified marker, and the split could not be re-applied.
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from data.paper_account_store import PaperAccountStore, PaperClosedTrade, PaperOrder, PaperPosition
from db_config import session_scope
from tests.test_paper_corporate_actions import ENTRY, EX, _open, _store

PIPE = "main_pipeline"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)
    monkeypatch.setattr("settings.settings.KELLY_SAMPLE_START_DATE", "", raising=False)
    monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False,
                        raising=False)


def _open_with_fee(store, fee=10.0):
    assert store.apply_fill("open-fee", "X", "buy", 100.0, 10.0, fee, strategy_id=PIPE)
    with session_scope(store.Session) as s:
        s.query(PaperPosition).filter_by(symbol="X", strategy_id=PIPE).update({"entry_ts": ENTRY})
        s.query(PaperOrder).filter_by(client_order_id="open-fee").update({"timestamp": ENTRY})


def _closes(store):
    with session_scope(store.Session) as s:
        return [(t.trade_id, float(t.qty), float(t.entry_price), float(t.realized_pnl), t.bridged_trade_id)
                for t in s.query(PaperClosedTrade).order_by(PaperClosedTrade.trade_id)]


def _position(store):
    with session_scope(store.Session) as s:
        p = s.query(PaperPosition).filter_by(symbol="X", strategy_id=PIPE).first()
        return None if p is None else float(p.qty)


def test_phantom_remainder_is_removed_and_the_books_balance():
    store = _store(100_000.0)
    _open_with_fee(store, fee=10.0)
    assert store.apply_fill("s1", "X", "sell", 50.0, 100.0, 5.0, strategy_id=PIPE)
    res = store.apply_split("X", EX, 1, 10)
    note = res["applied"][0]["note"]
    assert "phantom_shares_removed=50" in note
    assert "phantom_entry_fees_charged=5.00" in note
    assert res["applied"][0]["qty_after"] is None
    assert _position(store) is None                          # the 50 phantom shares are gone
    (_tid, qty, entry, pnl, _b), = _closes(store)
    # The truth: 10 sh bought for $1,000 + $10 fee, sold at $100 with a $1
    # exit fee (the $4 charged on the 40 phantom shares refunded) = -$11.
    assert (qty, entry, pnl) == (pytest.approx(10.0), pytest.approx(100.0), pytest.approx(-11.0))
    acct = store.get_account()
    assert acct.cash == pytest.approx(100_000.0 - 11.0)
    assert acct.equity == pytest.approx(acct.cash)           # nothing left to mark
    assert store.unverified_closes() == []
    # Nothing left for a later sell to book phantom P&L against.
    assert store.apply_split("X", EX, 1, 10)["status"] == "already_applied"


def test_phantom_entry_fees_reach_the_bridged_kelly_row(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True,
                        raising=False)
    store = PaperAccountStore()                              # the root conftest redirects it
    store.reset_account(100_000.0)
    _open_with_fee(store, fee=10.0)
    assert store.apply_fill("s1", "X", "sell", 50.0, 100.0, 5.0, strategy_id=PIPE)
    res = store.apply_split("X", EX, 1, 10)
    fixed, = res["closed_trades_corrected"]
    assert fixed["phantom_entry_fees_charged"] == pytest.approx(5.0)
    tid = fixed["kelly_row_corrected"]
    assert tid is not None
    with store.engine.connect() as c:
        row = dict(c.execute(text("SELECT * FROM trades WHERE trade_id = :t"), {"t": tid}).one()._mapping)
    # Net exit = entry + pnl / qty = 100 - 11 / 10.
    assert (row["shares"], row["entry_price"], row["exit_price"]) == \
        (pytest.approx(10.0), pytest.approx(100.0), pytest.approx(98.9))


def test_a_phantom_short_remainder_is_marked_not_rebooked():
    store = _store()
    _open(store, qty=100.0, price=10.0, short=True)          # really short 10 after the split
    assert store.apply_fill("c1", "X", "buy", 50.0, 100.0, 0.0, strategy_id=PIPE)
    before = _closes(store)
    cash = store.get_account().cash
    res = store.apply_split("X", EX, 1, 10)
    note = res["applied"][0]["note"]
    assert "ledger_holds_shares_after_holding_ended=-50" in note
    assert "unverified_closes_excluded=1" in note
    assert _closes(store) == before                          # not half-corrected
    assert store.get_account().cash == pytest.approx(cash)
    assert _position(store) == pytest.approx(-50.0)          # left for the operator
    assert [m["trade_id"] for m in store.unverified_closes()] == [before[0][0]]


def test_later_fills_mixed_into_the_remainder_are_marked_not_rebooked():
    store = _store()
    _open(store, qty=100.0, price=10.0)
    assert store.apply_fill("s1", "X", "sell", 50.0, 100.0, 0.0, strategy_id=PIPE)
    assert store.apply_fill("b2", "X", "buy", 5.0, 100.0, 0.0, strategy_id=PIPE)   # real shares, after the end
    before = _closes(store)
    res = store.apply_split("X", EX, 1, 10)
    note = res["applied"][0]["note"]
    assert "ledger_holds_shares_after_holding_ended=55" in note
    assert "phantom_shares_removed" not in note
    assert _closes(store) == before
    assert _position(store) == pytest.approx(55.0)
    assert [m["trade_id"] for m in store.unverified_closes()] == [before[0][0]]


def test_a_fully_sold_oversell_is_unchanged():
    """Control: the ledger sold all 100 (#1494/#1508): re-booked, nothing to remove."""
    store = _store()
    _open(store, qty=100.0, price=10.0)
    assert store.apply_fill("s1", "X", "sell", 100.0, 100.0, 0.0, strategy_id=PIPE)
    note = store.apply_split("X", EX, 1, 10)["applied"][0]["note"]
    assert "closed_trades_corrected=1" in note
    assert "phantom_shares_removed" not in note and "ledger_holds_shares" not in note
    assert store.get_account().cash == pytest.approx(100_000.0)
