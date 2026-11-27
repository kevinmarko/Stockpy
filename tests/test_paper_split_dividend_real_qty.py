"""Batch review #8 (2026-11-27): dividends after a missed reverse split that
the ledger oversold.

100 sh bought at $10; a 1-for-10 split is missed, so 10 shares really exist.
A $0.25 dividend goes ex after the split's ex-date, then the ledger sells.
When the split is applied late, the dividend rebase used to walk back
through the booked order rows, which still carry the phantom shares, so it
entitled 50 or 100 shares ($12.50 / $25.00) instead of the real 10 ($2.50).
"""
from __future__ import annotations

from datetime import datetime

import pytest

from data.paper_account_store import PaperAccountStore, PaperOrder
from db_config import session_scope
from tests.test_paper_corporate_actions import EX, _effects, _open, _store

PIPE = "main_pipeline"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)
    monkeypatch.setattr("settings.settings.KELLY_SAMPLE_START_DATE", "", raising=False)
    monkeypatch.setattr("settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False,
                        raising=False)


def _stamp(store, coid, when):
    with session_scope(store.Session) as s:
        s.query(PaperOrder).filter_by(client_order_id=coid).update({"timestamp": when})


def _dividend(store):
    return [e for e in _effects(store) if e[4] is not None]  # dividend effects carry a pay date


@pytest.mark.parametrize("sold", [50.0, 100.0])
def test_dividend_is_owed_on_the_real_shares_only(sold):
    store = _store()
    _open(store, qty=100.0, price=10.0)
    store.accrue_dividend("X", "2026-03-04", 0.25, "2026-03-20")   # ex after the split's 03-02
    assert store.apply_fill("s1", "X", "sell", sold, 100.0, 0.0, strategy_id=PIPE)
    store.apply_split("X", EX, 1, 10)
    (_sid, status, qty, amount, _pay, reason), = _dividend(store)
    assert (status, qty, amount) == ("accrued", pytest.approx(10.0), pytest.approx(2.5))
    assert "rebased_for_split_2026-03-02:100->10" in reason


def test_a_paid_dividend_is_clawed_back_to_the_real_shares():
    store = _store()
    _open(store, qty=100.0, price=10.0)
    store.accrue_dividend("X", "2026-03-04", 0.25, "2026-03-05")
    store.pay_due_dividends("2026-03-06")                            # $25 paid on 100 booked shares
    assert store.apply_fill("s1", "X", "sell", 100.0, 100.0, 0.0, strategy_id=PIPE)
    store.apply_split("X", EX, 1, 10)
    (_sid, status, qty, amount, _pay, reason), = _dividend(store)
    assert (status, qty, amount) == ("paid", pytest.approx(10.0), pytest.approx(2.5))
    assert "cash_adjusted=-22.50" in reason
    # The truth: 10 sh bought for $1,000, sold at $100, $2.50 dividend.
    assert store.get_account().cash == pytest.approx(100_000.0 + 2.5)


def test_an_unknowable_qty_is_left_for_the_operator_not_paid():
    """Fills after the real holding ended mix phantom and real shares: a
    dividend after them cannot be entitled, so it is skipped, not guessed."""
    store = _store()
    _open(store, qty=100.0, price=10.0)
    assert store.apply_fill("s1", "X", "sell", 50.0, 100.0, 0.0, strategy_id=PIPE)
    _stamp(store, "s1", datetime(2026, 3, 10, 15, 0))
    assert store.apply_fill("b2", "X", "buy", 5.0, 100.0, 0.0, strategy_id=PIPE)
    _stamp(store, "b2", datetime(2026, 3, 12, 15, 0))
    store.accrue_dividend("X", "2026-03-16", 0.25, "2026-03-30")
    store.apply_split("X", EX, 1, 10)
    (_sid, status, _qty, _amount, _pay, reason), = _dividend(store)
    assert status == "skipped"
    assert "dividend_qty_unknown_after_split_2026-03-02_oversell" in reason
    assert store.pay_due_dividends("2026-04-01") == []               # nothing paid on a guess


def test_held_from_qty_path_edges():
    t = lambda d: datetime(2026, 3, d)  # noqa: E731
    path = {"start": (t(2), 10.0), "after": [(t(10), 0.0)], "unknown_from": t(12)}
    assert PaperAccountStore._held_from_qty_path(path, t(5)) == (10.0, True)
    assert PaperAccountStore._held_from_qty_path(path, t(11)) == (0.0, True)
    assert PaperAccountStore._held_from_qty_path(path, t(13)) == (None, False)
    assert PaperAccountStore._held_from_qty_path(path, t(2)) == (None, True)   # not after the split


# --- batch review #8 nits ---------------------------------------------------

def test_experiment_detail_fallback_has_the_full_impact_shape(monkeypatch):
    """The except branch returns the same six impact keys as the normal shell."""
    import api.pilots_api as papi
    from pilots import experiments

    def boom(_sid):
        raise RuntimeError("ledger locked")

    monkeypatch.setattr(experiments, "compute_experiment_detail", boom)
    out = papi.get_strategy_experiment_detail("module/alpha")
    assert set(out["impact"]) == set(experiments._impact_shell(None))
    assert out["impact"]["bps"] is None and "ledger locked" in out["impact"]["reason"]


def test_no_context_reason_names_manual_orders_too():
    from pilots.fill_impact import summarize_fill_impact

    reason = summarize_fill_impact([(None, 50.0, 10.0)])["reason"]
    assert "manual Quick Trade orders" in reason
