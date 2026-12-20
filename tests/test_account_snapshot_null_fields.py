"""
tests/test_account_snapshot_null_fields.py
==========================================
CONSTRAINT #4 regression for ``AccountSnapshot`` / ``PortfolioPosition``: an
unknown account value is ``None``, never a fabricated ``0.0``.

Covers the four places that used to coerce a gap to zero:
  * ``HistoricalStore.latest_account_snapshot`` (``or 0.0`` on NULL columns),
  * ``AccountSnapshot.from_dict`` / ``PortfolioPosition.from_dict``,
  * ``position_values`` with an unknown average cost,
  * ``_fetch_live_snapshot`` (``or "0"`` stand-ins for equity / buying power /
    average cost),
plus the fail-closed downstream contract in ``execution/queue_builder.py``.

Each test's docstring says whether it fails on the pre-change code.
"""
from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List

import pytest

from data.historical_store import HistoricalStore
from data.robinhood_portfolio import (
    AccountSnapshot,
    PortfolioPosition,
    _fetch_live_snapshot,
    position_values,
)
from execution import queue_builder as qb


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _position(symbol: str = "AAPL", *, average_cost=100.0) -> PortfolioPosition:
    return PortfolioPosition(
        symbol=symbol, quantity=10.0, average_cost=average_cost, current_price=110.0,
        market_value=1100.0, unrealized_pl=None, unrealized_pl_pct=None,
        dividends_received=2.0, name="Apple",
    )


def _snapshot(*positions: PortfolioPosition, buying_power=100.0, total_equity=1000.0,
              total_dividends=0.0) -> AccountSnapshot:
    return AccountSnapshot(
        positions={p.symbol: p for p in positions},
        buying_power=buying_power,
        total_equity=total_equity,
        total_dividends=total_dividends,
        fetched_at=datetime.now(timezone.utc),
    )


def _store_with_raw_rows(tmp_path, *, bp, eq, div, positions):
    """Build a store on a tmp path and insert raw rows (NULLs allowed)."""
    db = tmp_path / "hs.db"
    store = HistoricalStore(db_path=str(db))
    # Create the schema + a parent row via the public API, then replace the
    # account values / positions with raw SQL so NULLs reach the reader.
    snap_id = store.save_account_snapshot(_snapshot(_position("SEED")))
    assert snap_id > 0
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM account_positions WHERE snapshot_id = ?", (snap_id,))
        conn.execute(
            "UPDATE account_snapshots SET buying_power = ?, total_equity = ?,"
            " total_dividends = ? WHERE snapshot_id = ?",
            (bp, eq, div, snap_id),
        )
        for sym, qty, avg in positions:
            conn.execute(
                "INSERT INTO account_positions (snapshot_id, symbol, qty, avg_cost,"
                " current_price, market_value, unrealized_pl, dividends_received, name)"
                " VALUES (?, ?, ?, ?, 10.0, 100.0, 5.0, 0.0, 'N')",
                (snap_id, sym, qty, avg),
            )
    return store


# ---------------------------------------------------------------------------
# Reader: HistoricalStore.latest_account_snapshot
# ---------------------------------------------------------------------------


def test_reader_null_account_fields_read_as_none(tmp_path):
    """NULL buying_power / total_equity / total_dividends -> None. Fails on the
    old code, which returned ``or 0.0`` (0.0) for all three."""
    store = _store_with_raw_rows(tmp_path, bp=None, eq=None, div=None, positions=[])
    snap = store.latest_account_snapshot()
    assert snap is not None
    assert snap.buying_power is None
    assert snap.total_equity is None
    assert snap.total_dividends is None


def test_reader_real_zero_account_fields_stay_zero(tmp_path):
    """A stored real 0.0 is a value, not a gap. Passes before and after
    (guards against over-correcting ``or 0.0`` into ``is None``-vs-falsy bugs)."""
    store = _store_with_raw_rows(tmp_path, bp=0.0, eq=0.0, div=0.0, positions=[("ZERO", 0.0, 0.0)])
    snap = store.latest_account_snapshot()
    assert snap.buying_power == 0.0
    assert snap.total_equity == 0.0
    assert snap.total_dividends == 0.0
    assert snap.positions["ZERO"].quantity == 0.0
    assert snap.positions["ZERO"].average_cost == 0.0


def test_reader_null_avg_cost_is_none_with_no_pl(tmp_path):
    """NULL avg_cost -> average_cost None and unrealized_pl / pct None. Fails
    on the old code (average_cost 0.0)."""
    store = _store_with_raw_rows(
        tmp_path, bp=1.0, eq=2.0, div=3.0, positions=[("NOAVG", 4.0, None)]
    )
    pos = store.latest_account_snapshot().positions["NOAVG"]
    assert pos.average_cost is None
    assert pos.unrealized_pl is None
    assert pos.unrealized_pl_pct is None
    assert pos.quantity == pytest.approx(4.0, abs=1e-5)
    # price / market value were stored, so they still read back
    assert pos.current_price == pytest.approx(10.0, abs=1e-5)
    assert pos.market_value == pytest.approx(100.0, abs=1e-5)


def test_reader_null_qty_kept_as_zero_shares_with_warning(tmp_path, caplog):
    """NULL qty -> the position is kept at 0.0 shares and a WARNING is logged.
    The old code also gave 0.0 but silently; fails on the old code's missing
    warning."""
    store = _store_with_raw_rows(
        tmp_path, bp=1.0, eq=2.0, div=3.0, positions=[("NOQTY", None, 50.0)]
    )
    with caplog.at_level(logging.WARNING, logger="data.historical_store"):
        snap = store.latest_account_snapshot()
    assert snap.positions["NOQTY"].quantity == 0.0
    assert any("NOQTY" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


# ---------------------------------------------------------------------------
# Round trips
# ---------------------------------------------------------------------------


def test_store_round_trip_keeps_none(tmp_path):
    """save -> latest keeps None for the account fields and average_cost.
    Fails on the old code (reader coerced them to 0.0)."""
    store = HistoricalStore(db_path=str(tmp_path / "hs.db"))
    snap = _snapshot(
        _position("NOAVG", average_cost=None),
        buying_power=None, total_equity=None, total_dividends=None,
    )
    assert store.save_account_snapshot(snap) > 0
    loaded = store.latest_account_snapshot()
    assert loaded is not None
    assert loaded.buying_power is None
    assert loaded.total_equity is None
    assert loaded.total_dividends is None
    assert loaded.positions["NOAVG"].average_cost is None


def test_to_dict_from_dict_keeps_none():
    """to_dict -> from_dict keeps None. Fails on the old code (``float(None)``
    raised TypeError)."""
    snap = _snapshot(
        _position("NOAVG", average_cost=None),
        buying_power=None, total_equity=None, total_dividends=None,
    )
    back = AccountSnapshot.from_dict(snap.to_dict())
    assert back.buying_power is None
    assert back.total_equity is None
    assert back.total_dividends is None
    assert back.positions["NOAVG"].average_cost is None


def test_from_dict_missing_key_still_raises():
    """A MISSING key (malformed cache) is still a KeyError, not a None. Passes
    before and after."""
    d = _snapshot(_position()).to_dict()
    del d["total_equity"]
    with pytest.raises(KeyError):
        AccountSnapshot.from_dict(d)


# ---------------------------------------------------------------------------
# position_values
# ---------------------------------------------------------------------------


def test_position_values_unknown_avg_cost():
    """avg_cost=None -> P&L None, price and market value still computed. Fails
    on the old code (``qty * None`` TypeError)."""
    price, mv, pl, pl_pct = position_values(10.0, None, 12.5)
    assert price == pytest.approx(12.5, abs=1e-5)
    assert mv == pytest.approx(125.0, abs=1e-5)
    assert pl is None
    assert pl_pct is None


def test_position_values_known_avg_cost_unchanged():
    """The known-cost path is untouched. Passes before and after."""
    _, mv, pl, pl_pct = position_values(10.0, 10.0, 12.0)
    assert mv == pytest.approx(120.0, abs=1e-5)
    assert pl == pytest.approx(20.0, abs=1e-5)
    assert pl_pct == pytest.approx(20.0, abs=1e-5)


# ---------------------------------------------------------------------------
# Live fetch (_fetch_live_snapshot), robin_stocks stubbed -- no network
# ---------------------------------------------------------------------------

_HOLDINGS = {
    "AAPL": {
        "name": "Apple", "quantity": "10", "average_buy_price": "100.00",
        "price": "110.00", "equity": "1100.00",
        "instrument": "https://api.robinhood.com/instruments/aapl/",
    },
}


def _patch_robinhood(monkeypatch, holdings=None, dividends=None, portfolio=None, account=None):
    """Stub every robin_stocks call used by ``_fetch_live_snapshot`` (same
    pattern as tests/test_robinhood_portfolio.py::_patch_robinhood)."""
    monkeypatch.setenv("RH_LOGIN_WORKER", "1")
    monkeypatch.setattr("data.robinhood_portfolio._settings.RH_USERNAME", "user@example.com")
    monkeypatch.setattr("data.robinhood_portfolio._settings.RH_PASSWORD", "pw")
    monkeypatch.setattr(
        "data.robinhood_portfolio.r.login",
        lambda username, password, **kwargs: {"access_token": "mock-token"},
    )
    monkeypatch.setattr("data.robinhood_session.ensure_session_pickle", lambda: None)
    monkeypatch.setattr("data.robinhood_session.backup_session_pickle", lambda: None)
    monkeypatch.setattr(
        "data.robinhood_portfolio.r.build_holdings",
        lambda: holdings if holdings is not None else _HOLDINGS,
    )
    monkeypatch.setattr(
        "data.robinhood_portfolio._fetch_dividend_records",
        lambda: dividends if dividends is not None else [],
    )
    monkeypatch.setattr(
        "data.robinhood_portfolio.r.load_portfolio_profile",
        lambda: portfolio if portfolio is not None else {"equity": "3900.00"},
    )
    monkeypatch.setattr(
        "data.robinhood_portfolio.r.load_account_profile",
        lambda: account if account is not None else {"buying_power": "500.00"},
    )


def test_live_missing_equity_is_none_with_warning(monkeypatch, caplog):
    """A non-empty portfolio profile with no equity fields -> total_equity None
    plus a WARNING. Fails on the old code (``or "0"`` -> 0.0)."""
    _patch_robinhood(monkeypatch, portfolio={"market_value": "5"})
    with caplog.at_level(logging.WARNING, logger="data.robinhood_portfolio"):
        snap = _fetch_live_snapshot()
    assert snap.total_equity is None
    assert snap.buying_power == pytest.approx(500.0, abs=1e-5)
    assert any("equity" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


def test_live_extended_hours_equity_fallback_still_used(monkeypatch):
    """The equity -> extended_hours_equity fallback order is unchanged. Passes
    before and after."""
    _patch_robinhood(monkeypatch, portfolio={"extended_hours_equity": "77.5"})
    assert _fetch_live_snapshot().total_equity == pytest.approx(77.5, abs=1e-5)


def test_live_missing_buying_power_is_none(monkeypatch, caplog):
    """An account profile with neither buying_power nor cash -> None plus a
    WARNING. Fails on the old code (0.0)."""
    _patch_robinhood(monkeypatch, account={"unrelated": "x"})
    with caplog.at_level(logging.WARNING, logger="data.robinhood_portfolio"):
        snap = _fetch_live_snapshot()
    assert snap.buying_power is None
    assert snap.total_equity == pytest.approx(3900.0, abs=1e-5)
    assert any("buying_power" in r.getMessage() for r in caplog.records)


def test_live_cash_fallback_for_buying_power(monkeypatch):
    """buying_power falls back to cash. Passes before and after."""
    _patch_robinhood(monkeypatch, account={"cash": "12.25"})
    assert _fetch_live_snapshot().buying_power == pytest.approx(12.25, abs=1e-5)


def test_live_real_zero_equity_stays_zero(monkeypatch):
    """A genuine ``"0.00"`` equity is 0.0, not None. Passes before and after;
    pins that None is only for 'no number at all'."""
    _patch_robinhood(monkeypatch, portfolio={"equity": "0.00"})
    snap = _fetch_live_snapshot()
    assert snap.total_equity == 0.0


def test_live_holding_without_average_buy_price(monkeypatch):
    """Missing average_buy_price -> average_cost None and P&L None, with price
    and market value still set. Fails on the old code (average_cost 0.0)."""
    holding = {k: v for k, v in _HOLDINGS["AAPL"].items()}
    del holding["average_buy_price"]
    _patch_robinhood(monkeypatch, holdings={"AAPL": holding})
    pos = _fetch_live_snapshot().positions["AAPL"]
    assert pos.average_cost is None
    assert pos.unrealized_pl is None
    assert pos.unrealized_pl_pct is None
    assert pos.current_price == pytest.approx(110.0, abs=1e-5)
    assert pos.market_value == pytest.approx(1100.0, abs=1e-5)


@pytest.mark.parametrize("raw_qty", [None, ""])
def test_live_holding_without_quantity_kept_as_zero_with_warning(monkeypatch, caplog, raw_qty):
    """Missing quantity keeps the holding at 0 shares (the tracked universe
    keys off position keys) and logs a WARNING. Fails on the old code's missing
    warning."""
    holding = dict(_HOLDINGS["AAPL"], quantity=raw_qty)
    _patch_robinhood(monkeypatch, holdings={"AAPL": holding})
    with caplog.at_level(logging.WARNING, logger="data.robinhood_portfolio"):
        snap = _fetch_live_snapshot()
    assert snap.positions["AAPL"].quantity == 0.0
    assert any("AAPL" in r.getMessage() and "quantity" in r.getMessage() for r in caplog.records)


def test_live_unparseable_quantity_is_skipped(monkeypatch):
    """An unparseable quantity still raises per-holding and the holding is
    skipped (unchanged). Passes before and after."""
    holding = dict(_HOLDINGS["AAPL"], quantity="abc")
    _patch_robinhood(monkeypatch, holdings={"AAPL": holding})
    assert "AAPL" not in _fetch_live_snapshot().positions


# ---------------------------------------------------------------------------
# Fail-closed downstream: execution/queue_builder.py
# ---------------------------------------------------------------------------

_RTH = datetime(2026, 6, 30, 17, 0, tzinfo=timezone.utc)  # Tue ~1pm ET


@dataclass
class _Rec:
    symbol: str
    action: str
    conviction: float
    suggested_position_pct: float = 0.0
    strategy: str = "Momentum"
    rationale: str = "because"


@dataclass
class _RR:
    snapshot: AccountSnapshot
    recommendations: List[_Rec]


def _buy_intents(equity) -> List[Dict]:
    rr = _RR(
        snapshot=_snapshot(total_equity=equity, buying_power=500.0),
        recommendations=[_Rec("NVDA", "BUY", 0.9, suggested_position_pct=0.05)],
    )
    payload = qb.build_execution_queue(rr, mode="review", now=_RTH, side_effects=False)
    return [i for i in payload["intents"] if i["side"].lower() == "buy"]


def test_buy_sized_from_known_equity_is_emitted():
    """Positive control: a known equity sizes a BUY (so the None case below is
    not passing for an unrelated reason)."""
    (intent,) = _buy_intents(10_000.0)
    assert intent["target_notional"] > 0


@pytest.mark.parametrize("equity", [None, 0.0])
def test_buy_with_unknown_or_zero_equity_emits_no_intent(equity):
    """Fail-closed contract: ``total_equity=None`` (unknown) sizes no BUY,
    exactly like equity 0. ``queue_builder._f`` maps None -> 0.0 so
    ``notional = equity * pct`` is 0 and ``_intent_dict`` returns None. This is
    a pinned contract rather than a before/after regression: the old dataclass
    never held None, so a None equity could not reach here."""
    assert _buy_intents(equity) == []
