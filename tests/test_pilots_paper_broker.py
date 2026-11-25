from contextlib import contextmanager, ExitStack

from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient

from pilots.paper_broker import get_account, get_positions, get_orders, get_closed_trades
from settings import settings
import api.pilots_api as pilots_api

@patch("pilots.paper_broker._account_row_problem", return_value=None)
@patch("pilots.paper_broker.PaperAccountStore")
def test_get_account(mock_store, _row_ok):
    mock_instance = mock_store.return_value
    snapshot = MagicMock(equity=1000.0, cash=500.0, buying_power=500.0)
    mock_instance.get_account.return_value = snapshot
    mock_instance.last_unpriced_symbols = []

    result = get_account()

    mock_store.assert_called_with(readonly=True)
    assert result == {"equity": 1000.0, "cash": 500.0, "buying_power": 500.0,
                      "unpriced_symbols": [], "error": None}
    mock_instance.engine.dispose.assert_called_once()

@patch("pilots.paper_broker.PaperAccountStore")
def test_get_positions(mock_store):
    mock_instance = mock_store.return_value
    pos = MagicMock(
        symbol="AAPL", qty=10, avg_entry_price=100.0, market_value=1500.0, unrealized_pl=500.0,
        strategy_id="strategy_A", pilot_id="pilot-1", experiment_arm="control",
    )
    mock_instance.get_open_positions.return_value = [pos]

    result = get_positions()

    mock_store.assert_called_with(readonly=True)
    # Regression: strategy_id/pilot_id/experiment_arm were previously dropped
    # even though PositionSnapshot already carries them (see docs bullet on
    # this fix in CLAUDE.md).
    base = {
        "symbol": "AAPL", "qty": 10, "avg_cost": 100.0, "current_price": 150.0,
        "market_value": 1500.0, "unrealized_pl": 500.0, "unrealized_pl_pct": 0.5,
        "strategy_id": "strategy_A", "pilot_id": "pilot-1", "experiment_arm": "control",
    }
    assert len(result) == 1 and {k: result[0][k] for k in base} == base
    # A MagicMock store's engine has no snapshot rows: the session is unknown.
    assert result[0]["entry_session"] is None and result[0]["entry_ext_quote"] is None
    assert "session_error" in result[0]

@patch("pilots.paper_broker.PaperAccountStore")
def test_get_orders(mock_store):
    mock_instance = mock_store.return_value
    mock_instance.get_full_orders.return_value = [{"order_id": "123"}]

    result = get_orders(status="FILLED", limit=10)

    mock_store.assert_called_with(readonly=True)
    mock_instance.get_full_orders.assert_called_with(status="FILLED", limit=10)
    assert len(result) == 1 and result[0]["order_id"] == "123"
    # No order_kind and no timestamp: the session is unknown, never "regular".
    assert result[0]["session"] is None and result[0]["session_source"] is None
    assert result[0]["ext_quote"] is None and "session_error" in result[0]

@patch("pilots.paper_broker.PaperAccountStore")
def test_get_closed_trades(mock_store):
    mock_instance = mock_store.return_value
    mock_instance.get_full_closed_trades.return_value = [{"trade_id": 1, "symbol": "AAPL"}]

    result = get_closed_trades(symbol="AAPL", limit=10)

    mock_store.assert_called_with(readonly=True)
    mock_instance.get_full_closed_trades.assert_called_with(symbol="AAPL", limit=10)
    assert len(result) == 1 and result[0]["trade_id"] == 1 and result[0]["symbol"] == "AAPL"
    assert result[0]["exit_session"] is None and result[0]["entry_session"] is None


# ---------------------------------------------------------------------------
# get_portfolio_greeks() -- must thread a real, pre-resolved SPY quote into
# calculate_portfolio_greeks rather than omitting spy_spot (regression for
# the fabricated-$500-SPY-spot bug; see docs/known_issues/
# options_risk_fabricated_spy_spot.md).
# ---------------------------------------------------------------------------

def test_options_helpers_removed():
    """The options helpers were deleted with the options desk (2026-09, step 4a);
    pilots.paper_broker is equity-only and imports no options module."""
    import ast
    from pathlib import Path

    import pilots.paper_broker as pb

    for name in (
        "get_portfolio_greeks",
        "get_strategy_options_candidates",
        "execute_strategy_options",
        "manage_position_exits",
        "execute_roll",
        "execute_paper_order",
    ):
        assert not hasattr(pb, name), name
    tree = ast.parse(Path(pb.__file__).read_text(encoding="utf-8"))
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any("options" in m for m in mods), mods


# ---------------------------------------------------------------------------
# POST /pilots/paper-broker/reset -- fail-closed, cash-override behavior
# ---------------------------------------------------------------------------

_client = TestClient(pilots_api.app, client=("127.0.0.1", 54124))
_CMD_TOKEN = "paper-broker-cmd-tok"
_READ_TOKEN = "paper-broker-read-tok"


@contextmanager
def mock_patch_settings(**kwargs):
    with ExitStack() as stack:
        for key, value in kwargs.items():
            stack.enter_context(patch.object(settings, key, value))
        yield


class TestPostPaperBrokerReset:
    def test_fails_closed_when_writes_disabled(self):
        with mock_patch_settings(FOLLOW_API_TOKEN=_CMD_TOKEN, PAPER_BROKER_WRITES_ENABLED=False):
            resp = _client.post(
                "/pilots/paper-broker/reset",
                json={"cash": 50000.0},
                headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
            )
        assert resp.status_code == 403

    def test_fails_closed_with_wrong_token(self):
        with mock_patch_settings(FOLLOW_API_TOKEN=_CMD_TOKEN, PAPER_BROKER_WRITES_ENABLED=True):
            resp = _client.post(
                "/pilots/paper-broker/reset",
                json={"cash": 50000.0},
                headers={"Authorization": "Bearer WRONG"},
            )
        assert resp.status_code == 401

    def test_cash_override_passed_through_to_store(self):
        mock_store = MagicMock()
        mock_store.get_account.return_value = MagicMock(equity=50000.0, cash=50000.0, buying_power=50000.0)
        with mock_patch_settings(FOLLOW_API_TOKEN=_CMD_TOKEN, PAPER_BROKER_WRITES_ENABLED=True):
            with patch("data.paper_account_store.PaperAccountStore", return_value=mock_store):
                resp = _client.post(
                    "/pilots/paper-broker/reset",
                    json={"cash": 50000.0},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["cash"] == 50000.0
        mock_store.reset_account.assert_called_once_with(starting_cash=50000.0)

    def test_omitted_cash_preserves_default_behavior(self):
        mock_store = MagicMock()
        mock_store.get_account.return_value = MagicMock(equity=100000.0, cash=100000.0, buying_power=100000.0)
        with mock_patch_settings(FOLLOW_API_TOKEN=_CMD_TOKEN, PAPER_BROKER_WRITES_ENABLED=True):
            with patch("data.paper_account_store.PaperAccountStore", return_value=mock_store):
                resp = _client.post(
                    "/pilots/paper-broker/reset",
                    json={},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 200
        assert resp.json()["cash"] == 100000.0
        mock_store.reset_account.assert_called_once_with(starting_cash=None)

    def test_no_body_at_all_preserves_default_behavior(self):
        mock_store = MagicMock()
        mock_store.get_account.return_value = MagicMock(equity=100000.0, cash=100000.0, buying_power=100000.0)
        with mock_patch_settings(FOLLOW_API_TOKEN=_CMD_TOKEN, PAPER_BROKER_WRITES_ENABLED=True):
            with patch("data.paper_account_store.PaperAccountStore", return_value=mock_store):
                resp = _client.post(
                    "/pilots/paper-broker/reset",
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 200
        mock_store.reset_account.assert_called_once_with(starting_cash=None)


class TestGetPaperBrokerClosedTradesEndpoint:
    @patch("pilots.paper_broker.get_closed_trades")
    def test_returns_200_and_passes_through(self, mock_get_closed_trades):
        mock_get_closed_trades.return_value = [
            {"trade_id": 1, "symbol": "AAPL", "realized_pnl": 12.5, "strategy_id": "untagged"}
        ]
        with mock_patch_settings(STATE_API_TOKEN=_READ_TOKEN):
            resp = _client.get(
                "/pilots/paper-broker/closed-trades?symbol=AAPL&limit=5",
                headers={"Authorization": f"Bearer {_READ_TOKEN}"},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body == [{"trade_id": 1, "symbol": "AAPL", "realized_pnl": 12.5, "strategy_id": "untagged"}]
        mock_get_closed_trades.assert_called_with(symbol="AAPL", limit=5)

    @patch("pilots.paper_broker.get_closed_trades")
    def test_fails_closed_with_wrong_token(self, mock_get_closed_trades):
        with mock_patch_settings(STATE_API_TOKEN=_READ_TOKEN):
            resp = _client.get(
                "/pilots/paper-broker/closed-trades",
                headers={"Authorization": "Bearer WRONG"},
            )
        assert resp.status_code == 401
        mock_get_closed_trades.assert_not_called()


class TestPilotsExecutionSec606ReportRetired:
    def test_sec_606_report_route_is_gone(self):
        """OrderManager no longer writes execution-audit rows, so the report
        would only ever read a frozen table; the route was removed."""
        with mock_patch_settings(STATE_API_TOKEN=None):
            resp = _client.get("/pilots/execution/sec-606/report")
        assert resp.status_code == 404




# ---------------------------------------------------------------------------
# get_account() honesty contract (CONSTRAINT #4): a missing table/row or any
# read failure is all-None numbers with ``error``, never the store's 0.0s.
# ---------------------------------------------------------------------------

import sqlite3  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import text  # noqa: E402

import data.paper_account_store as pas  # noqa: E402
import pilots.paper_broker as pb  # noqa: E402

_NONE_NUMBERS = {"equity": None, "cash": None, "buying_power": None, "unpriced_symbols": None}


@pytest.fixture()
def paper_db(tmp_path, monkeypatch):
    """Point the store's default resolver at a private temp DB; yield its URL."""
    url = f"sqlite:///{tmp_path / 'paper.db'}"
    monkeypatch.setattr(pas, "resolve_database_url", lambda: url)
    return url


def _unavailable(result):
    return {k: result[k] for k in _NONE_NUMBERS} == _NONE_NUMBERS and bool(result["error"])


class TestGetAccountHonesty:
    def test_missing_table_is_all_none_with_error(self, paper_db, tmp_path):
        sqlite3.connect(tmp_path / "paper.db").close()  # exists, no tables
        result = get_account()
        assert _unavailable(result)
        assert "paper_account table does not exist" in result["error"]

    def test_missing_account_row_is_all_none_with_error(self, paper_db):
        writer = pas.PaperAccountStore(db_url=paper_db)
        with writer.engine.begin() as conn:
            conn.execute(text("DELETE FROM paper_account WHERE id = 1"))
        writer.engine.dispose()
        result = get_account()
        assert _unavailable(result)
        assert "no account row" in result["error"]

    def test_null_cash_is_all_none_with_error(self, paper_db):
        writer = pas.PaperAccountStore(db_url=paper_db)
        # NOT NULL on cash_balance: recreate the row through a looser table.
        with writer.engine.begin() as conn:
            conn.execute(text("DROP TABLE paper_account"))
            conn.execute(text("CREATE TABLE paper_account (id INTEGER PRIMARY KEY, cash_balance FLOAT)"))
            conn.execute(text("INSERT INTO paper_account (id, cash_balance) VALUES (1, NULL)"))
        writer.engine.dispose()
        result = get_account()
        assert _unavailable(result) and "not a number" in result["error"]

    def test_real_account_reports_numbers_and_empty_unpriced(self, paper_db):
        writer = pas.PaperAccountStore(db_url=paper_db)
        with writer.engine.begin() as conn:
            conn.execute(text("UPDATE paper_account SET cash_balance = 12345.5 WHERE id = 1"))
        writer.engine.dispose()
        result = get_account()
        assert result == {"equity": 12345.5, "cash": 12345.5, "buying_power": 12345.5,
                          "unpriced_symbols": [], "error": None}

    def test_unpriced_symbols_surfaced(self, paper_db, monkeypatch):
        writer = pas.PaperAccountStore(db_url=paper_db)
        with writer.engine.begin() as conn:
            conn.execute(text("UPDATE paper_account SET cash_balance = 1000.0 WHERE id = 1"))
        with writer.Session() as s:
            s.add(pas.PaperPosition(symbol="ZZZZ", strategy_id="main_pipeline", qty=2.0,
                                    avg_entry_price=50.0))
            # The same name in a second strategy: two positions, one symbol listed.
            s.add(pas.PaperPosition(symbol="ZZZZ", strategy_id="module/momentum", qty=1.0,
                                    avg_entry_price=50.0))
            s.commit()
        writer.engine.dispose()

        def no_mark(self, positions):  # no live quote: valued at cost and flagged
            self.last_unpriced_symbols = [p.symbol for p in positions]
            return {p.symbol.upper(): float(p.avg_entry_price) for p in positions}

        monkeypatch.setattr(pas.PaperAccountStore, "_resolve_position_prices", no_mark)
        result = get_account()
        assert result["error"] is None
        assert result["unpriced_symbols"] == ["ZZZZ"]
        assert result["cash"] == 1000.0 and result["equity"] == 1150.0  # partly at cost

    def test_store_read_failure_is_all_none_with_error(self, paper_db, monkeypatch):
        pas.PaperAccountStore(db_url=paper_db).engine.dispose()

        def boom(self):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(pas.PaperAccountStore, "get_account", boom)
        result = get_account()
        assert _unavailable(result) and "database is locked" in result["error"]

    def test_store_construction_failure_is_all_none_with_error(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("no engine")

        monkeypatch.setattr(pb, "PaperAccountStore", boom)
        result = get_account()
        assert _unavailable(result) and "no engine" in result["error"]


class TestReadHelpersDisposeEngine:
    @pytest.mark.parametrize("call", [
        lambda: pb.get_positions(),
        lambda: pb.get_orders(limit=5),
        lambda: pb.get_closed_trades(limit=5),
    ])
    def test_engine_disposed_after_call(self, call):
        with patch("pilots.paper_broker.PaperAccountStore") as mock_store:
            inst = mock_store.return_value
            inst.get_open_positions.return_value = []
            inst.get_full_orders.return_value = []
            inst.get_full_closed_trades.return_value = []
            call()
        inst.engine.dispose.assert_called_once()

    @pytest.mark.parametrize("method, call", [
        ("get_open_positions", lambda: pb.get_positions()),
        ("get_full_orders", lambda: pb.get_orders(limit=5)),
        ("get_full_closed_trades", lambda: pb.get_closed_trades(limit=5)),
    ])
    def test_engine_disposed_when_read_raises(self, method, call):
        with patch("pilots.paper_broker.PaperAccountStore") as mock_store:
            inst = mock_store.return_value
            getattr(inst, method).side_effect = RuntimeError("boom")
            with pytest.raises(RuntimeError):
                call()
        inst.engine.dispose.assert_called_once()

    def test_account_engine_disposed_on_unavailable_path(self, paper_db, tmp_path):
        sqlite3.connect(tmp_path / "paper.db").close()
        disposed = []
        real = pas.PaperAccountStore

        class Spy(real):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                orig = self.engine.dispose
                self.engine.dispose = lambda: (disposed.append(1), orig())[1]

        with patch("pilots.paper_broker.PaperAccountStore", Spy):
            assert get_account()["error"]
        assert disposed == [1]


class TestPaperBrokerReadRoutesNeverFabricate:
    def test_account_route_never_500s(self, monkeypatch):
        def boom():
            raise RuntimeError("kaboom")

        monkeypatch.setattr(pb, "get_account", boom)
        with mock_patch_settings(STATE_API_TOKEN=_READ_TOKEN):
            resp = _client.get("/pilots/paper-broker/account",
                               headers={"Authorization": f"Bearer {_READ_TOKEN}"})
        assert resp.status_code == 200
        body = resp.json()
        assert _unavailable(body) and "kaboom" in body["error"]

    def test_account_route_passes_through_contract(self, monkeypatch):
        payload = {"equity": 10.0, "cash": 5.0, "buying_power": 5.0,
                   "unpriced_symbols": ["X"], "error": None}
        monkeypatch.setattr(pb, "get_account", lambda: payload)
        with mock_patch_settings(STATE_API_TOKEN=_READ_TOKEN):
            resp = _client.get("/pilots/paper-broker/account",
                               headers={"Authorization": f"Bearer {_READ_TOKEN}"})
        assert resp.status_code == 200 and resp.json() == payload

    @pytest.mark.parametrize("path, helper, label", [
        ("/pilots/paper-broker/positions", "get_positions", "paper positions unavailable"),
        ("/pilots/paper-broker/orders", "get_orders", "paper orders unavailable"),
        ("/pilots/paper-broker/closed-trades", "get_closed_trades", "paper closed trades unavailable"),
    ])
    def test_list_routes_503_on_failure(self, monkeypatch, path, helper, label):
        def boom(**_k):
            raise RuntimeError("db gone")

        monkeypatch.setattr(pb, helper, boom)
        with mock_patch_settings(STATE_API_TOKEN=_READ_TOKEN):
            resp = _client.get(path, headers={"Authorization": f"Bearer {_READ_TOKEN}"})
        assert resp.status_code == 503
        assert resp.json()["detail"] == f"{label}: RuntimeError: db gone"
