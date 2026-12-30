"""
tests/test_paper_equity_order.py
================================
Tests for pilots/paper_equity_order.py (manual equity paper orders) and the
POST /pilots/paper-broker/order endpoint that the Quick Trade ticket uses.

The module exists so equity paper trading has no dependency on the options
desk; the import-isolation test below pins that.
"""

import subprocess
import sys
from contextlib import ExitStack, contextmanager
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from data.market_data import Quote
from data.paper_account_store import PaperAccountStore
from data.quote_staleness import last_price_note
from pilots.paper_equity_order import estimate_commission, execute_equity_order
from settings import settings

_client = TestClient(pilots_api.app, client=("127.0.0.1", 54125))
_CMD_TOKEN = "equity-order-cmd-tok"


@contextmanager
def _settings(**kwargs):
    with ExitStack() as stack:
        for key, value in kwargs.items():
            stack.enter_context(patch.object(settings, key, value))
        yield


# ---------------------------------------------------------------------------
# execute_equity_order
# ---------------------------------------------------------------------------


def test_live_mode_rejected():
    res = execute_equity_order("AAPL", is_live=True)
    assert res["ok"] is False
    assert "Advisory-Only" in res["message"]


def test_rejects_bad_side_and_blank_symbol():
    assert execute_equity_order("AAPL", side="short")["ok"] is False
    assert execute_equity_order("  ", side="buy")["ok"] is False


def test_commission_min_and_per_share():
    assert estimate_commission(10) == 1.0
    assert estimate_commission(1000) == 5.0


@patch("pilots.paper_equity_order.get_checked_quote", return_value=(None, "no quote"))
def test_missing_quote_rejects_instead_of_fabricating(_price):
    res = execute_equity_order("AAPL", side="buy", quantity=1)
    assert res["ok"] is False
    assert "No live quote" in res["message"]


def test_buy_then_sell_round_trip_against_real_store():
    """Real PaperAccountStore (conftest isolates it to a temp DB)."""
    store = PaperAccountStore()
    cash0 = store.get_account().cash

    with patch("pilots.paper_equity_order.get_checked_quote", return_value=(200.0, None)):
        buy = execute_equity_order("AAPL", side="buy", dollar_amount=1000.0)
    assert buy["ok"] is True, buy
    assert buy["order_id"].startswith("eq_ord_")
    positions = {p.symbol: p for p in PaperAccountStore().get_open_positions()}
    assert positions["AAPL"].qty == pytest.approx(5.0)
    assert positions["AAPL"].strategy_id == "Manual Trade"
    assert PaperAccountStore().get_account().cash == pytest.approx(cash0 - 1000.0 - 1.0)

    with patch("pilots.paper_equity_order.get_checked_quote", return_value=(210.0, None)):
        sell = execute_equity_order("AAPL", side="sell", quantity=5.0)
    assert sell["ok"] is True, sell
    assert "AAPL" not in {p.symbol for p in PaperAccountStore().get_open_positions()}
    assert PaperAccountStore().get_account().cash == pytest.approx(cash0 - 1001.0 + 1050.0 - 1.0)


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("size", [
    {"dollar_amount": 0}, {"dollar_amount": -50.0}, {"dollar_amount": float("nan")},
    {"quantity": 0}, {"quantity": -2.0}, {"quantity": float("nan")}, {},
])
def test_no_usable_size_is_refused_and_never_one_share(side, size):
    """An emptied dollar box posts 0: it used to trade one whole share."""
    with patch("pilots.paper_equity_order.get_checked_quote", return_value=(700.0, None)), \
         patch("pilots.paper_equity_order.PaperAccountStore") as store:
        res = execute_equity_order("META", side=side, **size)
    assert res["ok"] is False
    assert "greater than zero" in res["message"]
    store.return_value.apply_fill.assert_not_called()


def _et(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=ZoneInfo("America/New_York"))


@pytest.mark.parametrize("as_of, now, expected", [
    # Live: market open, quote a minute old.
    (_et(2026, 12, 30, 11, 0), _et(2026, 12, 30, 11, 1), None),
    # New Year's Day, and the Monday before the open: Thursday's close.
    (_et(2026, 12, 31, 16, 0), _et(2027, 1, 1, 10, 0), "Filled at the last close, Dec 31, 2026."),
    (_et(2026, 12, 31, 16, 0), _et(2027, 1, 4, 8, 0), "Filled at the last close, Dec 31, 2026."),
    # Same evening, and a closing print stamped a little after 16:00.
    (_et(2026, 12, 30, 16, 1), _et(2026, 12, 30, 18, 0), "Filled at the last close, Dec 30, 2026."),
    # Half day: the clock still reads open at 15:00, the 13:00 quote does not.
    (_et(2026, 12, 24, 13, 0), _et(2026, 12, 24, 15, 0), "Filled at the last trade, Dec 24, 2026, 13:00 ET."),
    # A premarket print is not a close.
    (_et(2027, 1, 4, 7, 58), _et(2027, 1, 4, 8, 0), "Filled at the last trade, Jan 4, 2027, 07:58 ET."),
    (None, _et(2026, 12, 30, 11, 1), "Filled at the last known price; the quote does not say when it is from."),
])
def test_last_price_note(as_of, now, expected, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0)
    assert last_price_note(as_of, now) == expected


@pytest.mark.parametrize("now, note", [
    (_et(2027, 1, 1, 10, 0), "Filled at the last close, Dec 31, 2026."),
    (_et(2026, 12, 31, 15, 59), None),
])
def test_fill_while_the_market_is_shut_is_labelled_not_blocked(now, note, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0)
    monkeypatch.setattr("data.quote_staleness._now_utc", lambda: now)
    quote = Quote(symbol="AAPL", price=200.0, bid=None, ask=None,
                  timestamp=min(_et(2026, 12, 31, 16, 0), now), source="fmp", is_stale=False)
    with patch("data.market_data.get_provider") as provider, \
         patch("pilots.paper_equity_order.PaperAccountStore") as store:
        provider.return_value.get_latest_quote.return_value = quote
        store.return_value.apply_fill.return_value = True
        res = execute_equity_order("AAPL", side="buy", quantity=1.0)
    assert res["ok"] is True
    assert res["price_note"] == note
    if note:
        assert res["message"].endswith(note)
    store.return_value.apply_fill.assert_called_once()


@patch("pilots.paper_equity_order.get_checked_quote", return_value=(400.0, None))
def test_sell_without_inventory_is_rejected_not_shorted(_price):
    res = execute_equity_order("MSFT", side="sell", quantity=3.0)
    assert res["ok"] is False
    assert "Insufficient" in res["message"]
    assert "MSFT" not in {p.symbol for p in PaperAccountStore().get_open_positions()}


@patch("pilots.paper_equity_order.get_checked_quote", return_value=(200.0, None))
def test_limit_never_used_as_fill_price(_price):
    """Codebase review 2026-11-22: a $1 buy limit on a $200 stock used to
    fill at $1. A non-marketable limit is rejected; a marketable one fills at
    the live quote, never at the limit."""
    cash0 = PaperAccountStore().get_account().cash
    lowball = execute_equity_order("NVDA", side="buy", quantity=1.0, order_type="limit", limit_price=1.0)
    assert lowball["ok"] is False
    assert "not marketable" in lowball["message"]
    assert PaperAccountStore().get_account().cash == pytest.approx(cash0)

    ok = execute_equity_order("NVDA", side="buy", quantity=1.0, order_type="limit", limit_price=250.0)
    assert ok["ok"] is True, ok
    assert "at $200.00" in ok["message"]
    assert PaperAccountStore().get_account().cash == pytest.approx(cash0 - 200.0 - 1.0)

    high_sell = execute_equity_order("NVDA", side="sell", quantity=1.0, order_type="limit", limit_price=10000.0)
    assert high_sell["ok"] is False
    assert "not marketable" in high_sell["message"]


def test_limit_order_without_price_is_rejected():
    res = execute_equity_order("AAPL", side="buy", quantity=1.0, order_type="limit")
    assert res["ok"] is False
    assert "positive limit price" in res["message"]


@patch("pilots.paper_equity_order.get_checked_quote", return_value=(50.0, None))
def test_repeated_client_order_id_fills_once(_price):
    """A retried / double-tapped ticket with the same client_order_id fills once."""
    cash0 = PaperAccountStore().get_account().cash
    first = execute_equity_order("KO", side="buy", quantity=2.0, client_order_id="qt-dup-1")
    second = execute_equity_order("KO", side="buy", quantity=2.0, client_order_id="qt-dup-1")
    assert first["ok"] is True and second["ok"] is True
    positions = {p.symbol: p for p in PaperAccountStore().get_open_positions()}
    assert positions["KO"].qty == pytest.approx(2.0)
    assert PaperAccountStore().get_account().cash == pytest.approx(cash0 - 100.0 - 1.0)


def test_module_does_not_import_options_desk():
    code = (
        "import sys; sys.modules['pilots.options_risk'] = None; "
        "sys.modules['pilots.paper_broker_options_order'] = None; "
        "import pilots.paper_equity_order, pilots.paper_broker, execution.fmp_paper_broker; print('ok')"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().endswith("ok")


# ---------------------------------------------------------------------------
# POST /pilots/paper-broker/order
# ---------------------------------------------------------------------------


@patch("pilots.paper_equity_order.get_checked_quote", return_value=(10.0, None))
def test_endpoint_fills_with_token_and_writes_enabled(_price):
    with _settings(FOLLOW_API_TOKEN=_CMD_TOKEN, PAPER_BROKER_WRITES_ENABLED=True):
        resp = _client.post(
            "/pilots/paper-broker/order",
            json={"symbol": "agnc", "side": "buy", "dollar_amount": 500.0, "limit_price": 10.0},
            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True, body
    assert "50.00 shares of AGNC" in body["message"]


def test_endpoint_fails_closed_when_writes_disabled():
    with _settings(FOLLOW_API_TOKEN=_CMD_TOKEN, PAPER_BROKER_WRITES_ENABLED=False):
        resp = _client.post(
            "/pilots/paper-broker/order",
            json={"symbol": "AGNC", "dollar_amount": 500.0, "limit_price": 10.0},
            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
        )
    assert resp.status_code in (403, 503)


def test_endpoint_requires_command_token():
    with _settings(FOLLOW_API_TOKEN=_CMD_TOKEN, PAPER_BROKER_WRITES_ENABLED=True):
        resp = _client.post(
            "/pilots/paper-broker/order",
            json={"symbol": "AGNC", "dollar_amount": 500.0, "limit_price": 10.0},
        )
    assert resp.status_code in (401, 403)
