"""The separate paper-lab ledger (execution/paper_lab_ledger.py, 2026-11-25).

The core claim under test: the lab ledger's cash and the main paper account's
cash can never cross, in either direction, and lab trades never reach the
main account's readers, Kelly (transactions_store) or the paper track record.

Every store here is on a per-test temp FILE (the root conftest redirects both
the main paper DB and the lab DB under ``tmp_path``). Never ``:memory:``: two
engines on ``:memory:`` are two databases, which would make an isolation test
pass for the wrong reason.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text

import db_config
from data.paper_account_store import (
    LEDGER_LAB,
    LEDGER_MAIN,
    PaperAccountStore,
    PaperOrder,
    PaperPosition,
)
from db_config import session_scope
from execution import lab_sleeve_ids, paper_lab_ledger
from execution import start_of_day_equity as sod
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.kill_switch import GlobalKillSwitch, KillSwitchActiveError
from execution.order_manager import OrderManager
from settings import settings

LAB_ID = "lab/l1_momentum/managed"
LAB_CASH = 100_000.0
MAIN_CASH = 1_000_000.0


@pytest.fixture(autouse=True)
def _cash_defaults(monkeypatch):
    monkeypatch.setattr(settings, "PAPER_LAB_LEDGER_ENABLED", True)
    monkeypatch.setattr(settings, "PAPER_LAB_STARTING_CASH", LAB_CASH)
    monkeypatch.setattr(settings, "FMP_PAPER_STARTING_CASH", MAIN_CASH)
    monkeypatch.setattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)


@pytest.fixture(autouse=True)
def _restore_root_logging():
    """``scripts/paper_lab_ledger.py::main`` routes the root logger to stderr;
    put the handlers back so a stream bound to one test's capture never lingers."""
    root = logging.getLogger()
    saved = root.handlers[:]
    try:
        yield
    finally:
        root.handlers = saved


@pytest.fixture
def main_store():
    return PaperAccountStore()  # the conftest's per-test main paper DB


@pytest.fixture
def lab_store():
    store = paper_lab_ledger.open_lab_store()
    assert store is not None
    return store


def _cash(store) -> float:
    return float(store.get_account().cash)


def _rows(store, model) -> list:
    with session_scope(store.Session) as s:
        return [(r.strategy_id, r.symbol) for r in s.query(model).all()]


# ---------------------------------------------------------------------------
# ids
# ---------------------------------------------------------------------------

class TestLabSleeveIds:
    def test_builds_and_recognizes_ids(self):
        assert lab_sleeve_ids.lab_sleeve_id("l1_momentum", "managed") == LAB_ID
        assert lab_sleeve_ids.is_lab_strategy(LAB_ID)
        assert lab_sleeve_ids.is_lab_strategy("  LAB/whatever ")  # broad on purpose

    @pytest.mark.parametrize("sid", ["main_pipeline", "module/x", "rulearm/s3/A",
                                     "untagged", "Manual Trade", "", None, 3, "labs/x"])
    def test_non_lab_ids(self, sid):
        assert not lab_sleeve_ids.is_lab_strategy(sid)

    @pytest.mark.parametrize("group, arm", [("L1", "raw"), ("l1", "Raw"), ("l1", "a/b"),
                                            ("x" * 40, "y" * 10)])
    def test_rejects_bad_parts_and_long_ids(self, group, arm):
        with pytest.raises(ValueError):
            lab_sleeve_ids.lab_sleeve_id(group, arm)

    def test_no_lab_id_is_a_model_strategy(self):
        """Kelly's allowlist must never name a lab sleeve."""
        allow = getattr(settings, "MODEL_TRADE_STRATEGIES", None) or []
        assert not [s for s in allow if lab_sleeve_ids.is_lab_strategy(s)]


# ---------------------------------------------------------------------------
# seeding and the two-file layout
# ---------------------------------------------------------------------------

class TestSeeding:
    def test_each_ledger_seeds_its_own_cash(self, main_store, lab_store):
        assert _cash(main_store) == MAIN_CASH
        assert _cash(lab_store) == LAB_CASH
        assert lab_store.ledger == LEDGER_LAB and main_store.ledger == LEDGER_MAIN

    def test_ledgers_are_two_databases(self, main_store, lab_store):
        assert not db_config.same_database(str(main_store.engine.url), str(lab_store.engine.url))

    def test_changing_the_setting_never_reseeds(self, lab_store, monkeypatch):
        assert lab_store.apply_fill("c1", "AAPL", "buy", 1.0, 100.0, 0.0, strategy_id=LAB_ID)
        monkeypatch.setattr(settings, "PAPER_LAB_STARTING_CASH", 99999.0)
        again = paper_lab_ledger.open_lab_store()
        assert _cash(again) == pytest.approx(LAB_CASH - 100.0)

    def test_default_main_store_unchanged(self, main_store):
        """No new argument = the main ledger, seeded from FMP_PAPER_STARTING_CASH."""
        assert main_store.ledger == LEDGER_MAIN
        assert main_store._transactions_store is not None or not settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED

    def test_reset_uses_the_ledgers_own_seed(self, lab_store):
        lab_store.apply_fill("c1", "AAPL", "buy", 1.0, 100.0, 0.0, strategy_id=LAB_ID)
        lab_store.reset_account()
        assert _cash(lab_store) == LAB_CASH

    @pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf"), "x"])
    def test_bad_starting_cash_is_refused(self, tmp_path, bad):
        with pytest.raises(ValueError):
            PaperAccountStore(f"sqlite:///{tmp_path / 'x.db'}", starting_cash=bad)

    def test_unknown_ledger_is_refused(self, tmp_path):
        with pytest.raises(ValueError):
            PaperAccountStore(f"sqlite:///{tmp_path / 'x.db'}", ledger="other")


# ---------------------------------------------------------------------------
# cash can never cross
# ---------------------------------------------------------------------------

class TestCashNeverCrosses:
    def test_main_spending_leaves_lab_cash_untouched(self, main_store, lab_store):
        assert main_store.apply_fill("m1", "AAPL", "buy", 6000.0, 150.0, 0.0, strategy_id="main_pipeline")
        assert _cash(main_store) == pytest.approx(MAIN_CASH - 900_000.0)
        assert _cash(lab_store) == LAB_CASH

    def test_lab_spending_leaves_main_untouched(self, main_store, lab_store):
        before = main_store.get_account()
        assert lab_store.apply_fill("l1", "AAPL", "buy", 30.0, 150.0, 1.0, strategy_id=LAB_ID)
        after = main_store.get_account()
        assert (after.cash, after.equity, after.buying_power) == (before.cash, before.equity, before.buying_power)
        assert _cash(lab_store) == pytest.approx(LAB_CASH - 4501.0)

    def test_lab_cannot_borrow_main_cash(self, main_store, lab_store):
        """A lab buy past the lab's own cash is refused although main has $1M."""
        assert not lab_store.apply_fill("l2", "AAPL", "buy", 700.0, 150.0, 0.0, strategy_id=LAB_ID)
        assert _cash(lab_store) == LAB_CASH
        assert _cash(main_store) == MAIN_CASH
        assert _rows(lab_store, PaperPosition) == []

    def test_main_rejects_lab_ids_and_writes_nothing(self, main_store):
        assert not main_store.apply_fill("x1", "AAPL", "buy", 1.0, 150.0, 0.0, strategy_id=LAB_ID)
        assert _cash(main_store) == MAIN_CASH
        assert _rows(main_store, PaperPosition) == []
        assert _rows(main_store, PaperOrder) == []  # no lab row in the main DB at all

    @pytest.mark.parametrize("sid", ["main_pipeline", "module/momentum", "rulearm/s3/A",
                                     "untagged", "Manual Trade", "spy_timing/base"])
    def test_lab_rejects_non_lab_ids_and_writes_nothing(self, lab_store, sid):
        assert not lab_store.apply_fill("x2", "AAPL", "buy", 1.0, 150.0, 0.0, strategy_id=sid)
        assert _cash(lab_store) == LAB_CASH
        assert _rows(lab_store, PaperOrder) == []

    def test_multi_leg_and_roll_are_guarded_too(self, main_store, lab_store):
        legs = [{"symbol": "AAPL 260116C00150000", "side": "buy", "qty": 1, "fill_price": 1.0}]
        assert not main_store.apply_multi_leg_fill(
            "ml1", "AAPL", "x", 1, legs, -100.0, 0.0, strategy_id=LAB_ID)
        assert not lab_store.apply_roll_fill(
            "rl1", "AAPL", "x", 1, [], legs, -100.0, strategy_id="main_pipeline")
        assert _cash(main_store) == MAIN_CASH and _cash(lab_store) == LAB_CASH

    def test_retag_and_snapshot_are_guarded(self, main_store, lab_store):
        main_store.apply_fill("m2", "AAPL", "buy", 1.0, 150.0, 0.0, strategy_id="main_pipeline")
        with pytest.raises(ValueError):
            main_store.retag_position("AAPL", "main_pipeline", LAB_ID)
        with pytest.raises(ValueError):
            lab_store.record_entry_snapshot("AAPL", "main_pipeline", datetime.now(timezone.utc),
                                            150.0, "buy", 1.0)
        with pytest.raises(ValueError):
            main_store.record_entry_snapshot("AAPL", LAB_ID, datetime.now(timezone.utc),
                                             150.0, "buy", 1.0)


# ---------------------------------------------------------------------------
# lab trades never reach Kelly, the track record or main readers
# ---------------------------------------------------------------------------

class TestLabStaysOutOfMainInputs:
    def test_lab_store_never_starts_the_bridge(self, lab_store, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        assert paper_lab_ledger.open_lab_store()._transactions_store is None

    def test_a_closed_lab_trade_writes_no_trades_row_anywhere(self, main_store, lab_store, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        lab = paper_lab_ledger.open_lab_store()
        assert lab.apply_fill("o1", "AAPL", "buy", 2.0, 100.0, 0.0, strategy_id=LAB_ID)
        assert lab.apply_fill("o2", "AAPL", "sell", 2.0, 110.0, 0.0, strategy_id=LAB_ID)
        assert lab.count_closed_trades(LAB_ID) == 1
        for store in (main_store, lab):
            with store.engine.connect() as conn:
                if inspect(conn).has_table("trades"):
                    assert conn.execute(text("SELECT COUNT(*) FROM trades")).scalar() == 0

    def test_bridge_exclusion_names_lab_sleeves(self):
        pos = PaperPosition(symbol="AAPL", strategy_id=LAB_ID, qty=1.0, avg_entry_price=1.0)
        reason = PaperAccountStore._bridge_exclusion_reason(pos)
        assert reason and "paper-lab" in reason

    def test_main_readers_never_see_lab_rows(self, main_store, lab_store):
        from pilots import paper_broker as pb

        lab_store.apply_fill("o3", "MSFT", "buy", 1.0, 300.0, 0.0, strategy_id=LAB_ID)
        lab_store.apply_fill("o4", "MSFT", "sell", 1.0, 310.0, 0.0, strategy_id=LAB_ID)
        lab_store.apply_fill("o5", "AAPL", "buy", 1.0, 100.0, 0.0, strategy_id=LAB_ID)
        main_store.apply_fill("m3", "NVDA", "buy", 1.0, 100.0, 0.0, strategy_id="main_pipeline")

        with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
            main_pos = pb.get_positions()
            lab_pos = pb.get_positions(ledger="lab")
        assert {p["strategy_id"] for p in main_pos} == {"main_pipeline"}
        assert {p["strategy_id"] for p in lab_pos} == {LAB_ID}
        # What the track record and Kelly read: the main ledger's closed trades.
        assert main_store.count_closed_trades(LAB_ID) == 0
        assert pb.get_closed_trades() == []
        assert len(pb.get_closed_trades(ledger="lab")) == 1


# ---------------------------------------------------------------------------
# where the lab database lives
# ---------------------------------------------------------------------------

class TestResolver:
    MAIN = "sqlite:////data/quant_platform.db"

    def test_default_is_a_sibling_file_under_local_data_root(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_LAB_DATABASE_URL", None)
        url, reason = db_config.resolve_paper_lab_database_url(self.MAIN)
        assert reason is None
        assert url == f"sqlite:///{settings.LOCAL_DATA_ROOT / 'paper_lab.db'}"

    def test_override_is_used(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "PAPER_LAB_DATABASE_URL", f"sqlite:///{tmp_path / 'l.db'}")
        url, _ = db_config.resolve_paper_lab_database_url(self.MAIN)
        assert url.endswith("l.db")

    @pytest.mark.parametrize("override", ["sqlite:////data/quant_platform.db",
                                          "sqlite:////data/../data/quant_platform.db"])
    def test_override_naming_the_main_db_is_refused(self, monkeypatch, override):
        monkeypatch.setattr(settings, "PAPER_LAB_DATABASE_URL", override)
        url, reason = db_config.resolve_paper_lab_database_url(self.MAIN)
        assert url is None and "main database" in reason

    def test_postgres_main_without_override_is_unavailable(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_LAB_DATABASE_URL", None)
        url, reason = db_config.resolve_paper_lab_database_url("postgresql://u:secret@h/db")
        assert url is None and "PAPER_LAB_DATABASE_URL" in reason
        assert "secret" not in reason  # a reason never echoes a DSN

    def test_lab_store_on_the_main_database_is_refused(self):
        from data import paper_account_store as pas

        with pytest.raises(ValueError):
            PaperAccountStore(pas.resolve_database_url(), ledger="lab")
        with pytest.raises(ValueError):
            PaperAccountStore(None, ledger="lab")

    def test_disabled_ledger_opens_nothing(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_LAB_LEDGER_ENABLED", False)
        assert paper_lab_ledger.open_lab_store() is None
        assert paper_lab_ledger.open_lab_broker() is None
        assert paper_lab_ledger.lab_status()["available"] is False

    def test_tests_never_touch_the_real_lab_file(self):
        url, _ = paper_lab_ledger.lab_ledger_url()
        real_root = os.path.realpath(os.path.expanduser("~/.stockpy_local"))
        assert not os.path.realpath(db_config.sqlite_file_path(url)).startswith(real_root)


# ---------------------------------------------------------------------------
# the same gates as every paper sleeve
# ---------------------------------------------------------------------------

def _intent(sid=LAB_ID, coid="lab-coid-1", qty=2.0):
    return OrderIntent(strategy_id=sid, symbol="AAPL", side=OrderSide.BUY, qty=qty,
                       order_type=OrderType.MARKET, client_order_id=coid)


class TestGates:
    def test_lab_broker_fills_from_lab_cash(self, main_store):
        broker = paper_lab_ledger.open_lab_broker()
        with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]):
            result = asyncio.run(broker.submit_order(_intent()))
        assert result.status == OrderStatus.FILLED
        assert _cash(broker.store) < LAB_CASH
        assert _cash(main_store) == MAIN_CASH

    def test_lab_broker_rejects_a_main_id_with_its_real_reason(self):
        broker = paper_lab_ledger.open_lab_broker()
        with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]) as q:
            result = asyncio.run(broker.submit_order(_intent(sid="main_pipeline", coid="c-main")))
        assert result.status == OrderStatus.REJECTED
        assert "not a lab sleeve" in result.error_message  # never "Insufficient funds"
        q.assert_not_called()
        assert _cash(broker.store) == LAB_CASH

    def test_main_broker_rejects_a_lab_id_with_its_real_reason(self, main_store):
        from execution.fmp_paper_broker import FMPPaperBroker

        broker = FMPPaperBroker()  # the main ledger
        with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]) as q:
            result = asyncio.run(broker.submit_order(_intent(coid="c-lab-on-main")))
        assert result.status == OrderStatus.REJECTED
        assert "lab sleeve" in result.error_message
        q.assert_not_called()
        assert _cash(main_store) == MAIN_CASH

    def test_kill_switch_stops_lab_orders(self, tmp_path):
        ks = GlobalKillSwitch(sentinel_file=tmp_path / "KILL")
        ks.activate("test")
        om = OrderManager(paper_lab_ledger.open_lab_broker(), kill_switch=ks)
        with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]) as q:
            with pytest.raises(KillSwitchActiveError):
                asyncio.run(om.submit_order_with_idempotency(
                    _intent(coid=None), timestamp=datetime.now(timezone.utc)))
        q.assert_not_called()
        assert _cash(paper_lab_ledger.open_lab_store()) == LAB_CASH

    def test_stale_quote_is_rejected_on_the_lab(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 60.0, raising=False)
        monkeypatch.setattr(settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", False)
        broker = paper_lab_ledger.open_lab_broker()
        import time as _time
        old = _time.time() - 3 * 3600
        with patch("data.fmp_client.quote",
                   return_value=[{"symbol": "AAPL", "price": 150.0, "timestamp": old}]):
            result = asyncio.run(broker.submit_order(_intent(coid="stale-1")))
        assert result.status != OrderStatus.FILLED
        assert "stale quote" in (result.error_message or "").lower()
        assert _cash(broker.store) == LAB_CASH


class TestStartOfDayEquityPerLedger:
    def test_lab_value_never_reaches_main(self, tmp_path):
        now = datetime(2027, 1, 4, 15, tzinfo=timezone.utc)
        assert sod.record_if_new_session(1_000_000.0, now, output_dir=tmp_path) == 1_000_000.0
        assert sod.record_if_new_session(100_000.0, now, output_dir=tmp_path, ledger="lab") == 100_000.0
        assert sod.get(now, output_dir=tmp_path) == 1_000_000.0
        assert sod.get(now, output_dir=tmp_path, ledger="lab") == 100_000.0
        assert (tmp_path / "start_of_day_equity.json").exists()  # main file name unchanged

    def test_unknown_ledger_raises(self, tmp_path):
        with pytest.raises(ValueError):
            sod.get(output_dir=tmp_path, ledger="other")


# ---------------------------------------------------------------------------
# daemon seed and API
# ---------------------------------------------------------------------------

class TestDaemonSeed:
    def test_seed_creates_the_ledger_once(self):
        from desktop.daemon_runtime import OrchestratorDaemon

        url, _ = paper_lab_ledger.lab_ledger_url()
        path = db_config.sqlite_file_path(url)
        assert not os.path.exists(path)
        OrchestratorDaemon._ensure_paper_lab_ledger()
        assert os.path.exists(path)
        store = paper_lab_ledger.open_lab_store()
        store.apply_fill("s1", "AAPL", "buy", 1.0, 100.0, 0.0, strategy_id=LAB_ID)
        OrchestratorDaemon._ensure_paper_lab_ledger()  # never re-seeds
        assert _cash(paper_lab_ledger.open_lab_store()) == pytest.approx(LAB_CASH - 100.0)

    def test_seed_never_raises_when_disabled(self, monkeypatch):
        from desktop.daemon_runtime import OrchestratorDaemon

        monkeypatch.setattr(settings, "PAPER_LAB_LEDGER_ENABLED", False)
        OrchestratorDaemon._ensure_paper_lab_ledger()


_READ = "lab-read-tok"


@pytest.fixture
def api(monkeypatch):
    from api import pilots_api
    from data.paper_account_store import reset_shared_readonly_engines

    monkeypatch.setattr(settings, "STATE_API_TOKEN", _READ)
    reset_shared_readonly_engines()
    client = TestClient(pilots_api.app, client=("127.0.0.1", 54125))
    yield lambda path: client.get(path, headers={"Authorization": f"Bearer {_READ}"})
    reset_shared_readonly_engines()


class TestApi:
    def test_main_account_shape_is_unchanged(self, api, main_store):
        body = api("/pilots/paper-broker/account").json()
        assert set(body) == {"equity", "cash", "buying_power", "unpriced_symbols", "error"}
        assert body["cash"] == MAIN_CASH

    def test_lab_account(self, api, main_store, lab_store):
        body = api("/pilots/paper-broker/account?ledger=lab").json()
        assert body["error"] is None
        assert body["cash"] == LAB_CASH and body["equity"] == LAB_CASH
        assert body["ledger"] == "lab"
        assert body["start_date"] == settings.PAPER_LAB_START_DATE
        assert body["configured_starting_cash"] == LAB_CASH
        assert body["arm_cash"] == settings.PAPER_LAB_ARM_CASH

    def test_lab_not_created_yet_is_honest(self, api):
        body = api("/pilots/paper-broker/account?ledger=lab").json()
        assert body["equity"] is None and body["cash"] is None
        assert "not created yet" in body["error"]
        assert body["configured_starting_cash"] == LAB_CASH  # configuration, not equity
        assert api("/pilots/paper-broker/positions?ledger=lab").status_code == 503

    def test_disabled_lab_is_honest(self, api, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_LAB_LEDGER_ENABLED", False)
        body = api("/pilots/paper-broker/account?ledger=lab").json()
        assert body["cash"] is None and "disabled" in body["error"]
        for route in ("positions", "orders", "closed-trades"):
            resp = api(f"/pilots/paper-broker/{route}?ledger=lab")
            assert resp.status_code == 503 and "disabled" in resp.json()["detail"]

    @pytest.mark.parametrize("route", ["account", "positions", "orders", "closed-trades"])
    def test_unknown_ledger_is_422(self, api, route):
        assert api(f"/pilots/paper-broker/{route}?ledger=other").status_code == 422

    def test_lab_lists_only_lab_rows(self, api, main_store, lab_store):
        lab_store.apply_fill("a1", "AAPL", "buy", 1.0, 100.0, 0.0, strategy_id=LAB_ID)
        main_store.apply_fill("a2", "MSFT", "buy", 1.0, 100.0, 0.0, strategy_id="main_pipeline")
        with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
            lab = api("/pilots/paper-broker/positions?ledger=lab").json()
            main = api("/pilots/paper-broker/positions").json()
        assert [p["strategy_id"] for p in lab] == [LAB_ID]
        assert [p["strategy_id"] for p in main] == ["main_pipeline"]
        lab_orders = api("/pilots/paper-broker/orders?ledger=lab").json()
        assert {o.get("strategy_id") for o in lab_orders} == {LAB_ID}


def test_settings_defaults():
    from settings import Settings

    fields = Settings.model_fields
    assert fields["PAPER_LAB_LEDGER_ENABLED"].default is True
    assert fields["PAPER_LAB_STARTING_CASH"].default == 100000.0
    assert fields["PAPER_LAB_ARM_CASH"].default == 5000.0
    assert fields["PAPER_LAB_START_DATE"].default == "2026-12-01"
    assert fields["PAPER_LAB_DATABASE_URL"].default is None
    # 15 possible paper arms (lab_README cash check) x $5,000 = $75,000 fit the ledger.
    assert 15 * fields["PAPER_LAB_ARM_CASH"].default <= fields["PAPER_LAB_STARTING_CASH"].default


def _validate(field, value):
    """The runtime-flags writer's own validation path (validate_assignment on a copy)."""
    from settings import Settings

    Settings.__pydantic_validator__.validate_assignment(settings.model_copy(), field, value)


@pytest.mark.parametrize("value", [0.0, -5.0])
def test_arm_cash_must_be_positive(value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _validate("PAPER_LAB_ARM_CASH", value)
    _validate("PAPER_LAB_ARM_CASH", 5000.0)


def test_start_date_must_be_iso():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _validate("PAPER_LAB_START_DATE", "Jan 4")
    _validate("PAPER_LAB_START_DATE", "2027-01-04")


# ---------------------------------------------------------------------------
# audited starting-cash change (only before the lab has traded)
# ---------------------------------------------------------------------------

class TestSetStartingCash:
    def test_changes_cash_and_records_who_when_why(self, lab_store):
        when = datetime(2026, 11, 26, 12, tzinfo=timezone.utc)
        result = paper_lab_ledger.set_starting_cash(9000, actor="operator", reason="resize", now=when)
        assert result["ok"] and result["old_cash"] == LAB_CASH and result["new_cash"] == 9000.0
        assert _cash(paper_lab_ledger.open_lab_store()) == 9000.0
        [row] = paper_lab_ledger.cash_changes()
        assert row["actor"] == "operator" and row["reason"] == "resize"
        assert row["old_cash"] == LAB_CASH and row["new_cash"] == 9000.0
        assert row["changed_at"].startswith("2026-11-26T12:00")

    def test_refuses_once_the_lab_has_traded(self, lab_store):
        assert lab_store.apply_fill("t1", "AAPL", "buy", 1.0, 100.0, 0.0, strategy_id=LAB_ID)
        result = paper_lab_ledger.set_starting_cash(9000, actor="operator", reason="resize")
        assert not result["ok"] and "already traded" in result["reason"]
        assert _cash(paper_lab_ledger.open_lab_store()) == pytest.approx(LAB_CASH - 100.0)
        assert paper_lab_ledger.cash_changes() == []

    @pytest.mark.parametrize("value, actor, reason", [
        (0, "op", "r"), (-1, "op", "r"), (float("nan"), "op", "r"), ("abc", "op", "r"),
        (9000, "", "r"), (9000, "op", "  "),
    ])
    def test_refuses_bad_input_and_changes_nothing(self, lab_store, value, actor, reason):
        assert not paper_lab_ledger.set_starting_cash(value, actor=actor, reason=reason)["ok"]
        assert _cash(lab_store) == LAB_CASH

    def test_never_touches_the_main_account(self, main_store, lab_store):
        assert paper_lab_ledger.set_starting_cash(9000, actor="op", reason="r")["ok"]
        assert _cash(main_store) == MAIN_CASH
        with main_store.engine.connect() as conn:
            assert not inspect(conn).has_table("paper_lab_cash_changes")

    def test_disabled_ledger_refuses(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_LAB_LEDGER_ENABLED", False)
        result = paper_lab_ledger.set_starting_cash(9000, actor="op", reason="r")
        assert not result["ok"] and "disabled" in result["reason"]

    def test_cli(self, lab_store, capsys):
        import json
        from scripts import paper_lab_ledger as cli

        assert cli.main(["--set-starting-cash", "9500", "--reason", "cli test", "--actor", "tester"]) == 0
        assert json.loads(capsys.readouterr().out)["new_cash"] == 9500.0
        assert cli.main(["--status"]) == 0
        status = json.loads(capsys.readouterr().out)
        assert status["cash"] == 9500.0 and status["cash_changes"][0]["actor"] == "tester"
        assert cli.main(["--set-starting-cash", "0", "--reason", "x"]) == 1


# ---------------------------------------------------------------------------
# --status is quote-free (a read-only check must not pull ~500 live quotes)
# ---------------------------------------------------------------------------

class TestStatusIsQuoteFree:
    SID2 = "lab/l1_momentum/control"

    @pytest.fixture
    def no_quotes(self, monkeypatch):
        """Every road to a live quote raises and counts the call."""
        calls: list = []

        def boom(name):
            def _raise(*a, **k):
                calls.append(name)
                raise AssertionError(f"--status made a quote/provider call: {name}")
            return _raise

        monkeypatch.setattr(PaperAccountStore, "get_account", boom("get_account"))
        monkeypatch.setattr(PaperAccountStore, "get_account_and_positions", boom("get_account_and_positions"))
        monkeypatch.setattr(PaperAccountStore, "_resolve_position_prices", boom("_resolve_position_prices"))
        monkeypatch.setattr("data.paper_account_store._fetch_stock_prices", boom("_fetch_stock_prices"))
        monkeypatch.setattr("data.fmp_client.quote", boom("fmp_client.quote"))
        monkeypatch.setattr("data.market_data.get_provider", boom("get_provider"))
        return calls

    @staticmethod
    def _run(capsys, *args):
        from scripts import paper_lab_ledger as cli

        code = cli.main(list(args))
        cap = capsys.readouterr()
        return code, json.loads(cap.out), cap.err  # the WHOLE of stdout must be the JSON

    def _trade(self, store):
        assert store.apply_fill("s1", "AAPL", "buy", 10.0, 100.0, 0.0, strategy_id=LAB_ID)
        assert store.apply_fill("s2", "MSFT", "buy", 5.0, 200.0, 0.0, strategy_id=LAB_ID)
        assert store.apply_fill("s3", "AAPL", "buy", 2.0, 100.0, 0.0, strategy_id=self.SID2)

    def test_makes_no_provider_or_quote_call(self, lab_store, no_quotes, capsys):
        self._trade(lab_store)
        code, status, _err = self._run(capsys, "--status")
        assert code == 0 and no_quotes == []
        assert status["quote_free"] is True
        assert status["cash"] == pytest.approx(LAB_CASH - 1000.0 - 1000.0 - 200.0)
        pos = status["positions"]
        assert pos["count"] == 3 and pos["n_symbols"] == 2 and pos["symbols"] == ["AAPL", "MSFT"]
        assert pos["cost_basis"] == pytest.approx(2200.0)

    def test_equity_is_unmarked_not_zero_without_stored_marks(self, lab_store, no_quotes, capsys):
        self._trade(lab_store)
        _code, status, _err = self._run(capsys, "--status")
        assert status["equity"] is None and status["equity_label"] == "unmarked"
        assert status["marks"]["state"] == "unmarked"

    def test_equity_comes_from_the_latest_stored_marks_labelled_as_of(self, lab_store, no_quotes, capsys):
        from execution import lab_sleeve_store

        self._trade(lab_store)

        def mark(sid, day, nav):
            return {"sleeve_id": sid, "session_date": day, "nav": nav, "market_value": 100.0,
                    "cash": nav - 100.0, "realized_pnl": 0.0, "income_pnl": 0.0, "n_positions": 1,
                    "source": "test"}

        assert lab_sleeve_store.insert_marks([
            mark(LAB_ID, "2026-12-02", 5100.0), mark(self.SID2, "2026-12-02", 4900.0),
            mark(LAB_ID, "2026-12-01", 1.0)]) == 3
        _code, status, _err = self._run(capsys, "--status")
        assert no_quotes == []
        assert status["equity"] == pytest.approx(10000.0) and status["equity_label"] == "as of 2026-12-02"
        assert status["marks"]["as_of"] == "2026-12-02" and status["marks"]["n_sleeves_marked"] == 2
        # No-peek: only the pooled total leaves the status; no per-sleeve NAV, no sleeve id.
        assert LAB_ID not in json.dumps(status["marks"]) and "5100" not in json.dumps(status)

    def test_empty_ledger_reports_cash_and_zero_positions(self, lab_store, no_quotes, capsys):
        _code, status, _err = self._run(capsys, "--status")
        assert status["cash"] == LAB_CASH
        assert status["positions"] == {"count": 0, "n_symbols": 0, "symbols": [], "cost_basis": 0.0}
        assert no_quotes == []

    def test_unavailable_ledger_is_none_not_zero(self, monkeypatch, capsys):
        monkeypatch.setattr(settings, "PAPER_LAB_LEDGER_ENABLED", False)
        code, status, _err = self._run(capsys, "--status")
        assert code == 0 and status["cash"] is None and status["positions"] is None
        assert status["equity"] is None and status["equity_label"] == "unmarked"

    def test_cash_change_log_is_unchanged(self, lab_store, no_quotes, capsys):
        when = datetime(2026, 11, 26, 12, tzinfo=timezone.utc)
        assert paper_lab_ledger.set_starting_cash(9000, actor="operator", reason="resize", now=when)["ok"]
        expected = paper_lab_ledger.cash_changes()
        _code, status, _err = self._run(capsys, "--status")
        assert status["cash_changes"] == expected
        [row] = status["cash_changes"]
        assert row["actor"] == "operator" and row["old_cash"] == LAB_CASH and row["new_cash"] == 9000.0
        assert status["cash"] == 9000.0

    def test_status_writes_nothing(self, lab_store, no_quotes, capsys):
        self._trade(lab_store)
        with lab_store.engine.connect() as conn:
            before = (conn.execute(text("SELECT cash_balance FROM paper_account")).all(),
                      conn.execute(text("SELECT COUNT(*) FROM paper_orders")).scalar())
        self._run(capsys, "--status")
        with lab_store.engine.connect() as conn:
            after = (conn.execute(text("SELECT cash_balance FROM paper_account")).all(),
                     conn.execute(text("SELECT COUNT(*) FROM paper_orders")).scalar())
        assert before == after

    def test_live_marks_flag_is_the_quote_pull(self, lab_store, monkeypatch, capsys):
        self._trade(lab_store)
        monkeypatch.setattr(PaperAccountStore, "_resolve_position_prices",
                            lambda self, positions: {"AAPL": 110.0, "MSFT": 210.0})
        code, status, _err = self._run(capsys, "--status", "--live-marks")
        assert code == 0 and status["quote_free"] is False and status["marks"]["state"] == "live"
        cash = LAB_CASH - 2200.0
        assert status["equity"] == pytest.approx(cash + 12 * 110.0 + 5 * 210.0)
        assert status["equity_label"].startswith("live quotes")

    def test_json_prints_when_live_quoting_fails_and_warnings_go_to_stderr(
            self, lab_store, monkeypatch, capsys):
        self._trade(lab_store)

        def fail(self, positions):
            logging.getLogger("data.market_data").warning("FMPProvider: per-symbol quote fallback hit its 20s budget")
            raise TimeoutError("quote budget")

        monkeypatch.setattr(PaperAccountStore, "_resolve_position_prices", fail)
        code, status, err = self._run(capsys, "--status", "--live-marks")  # json.loads(stdout) must succeed
        assert code == 0
        assert status["equity"] is None and status["marks"]["state"] == "unmarked"
        assert "TimeoutError" in status["marks"]["reason"]
        assert status["cash"] == pytest.approx(LAB_CASH - 2200.0)  # the quote-free parts survive
        assert "WARNING" in err and "live marks failed" in err
        assert "quote fallback hit its 20s budget" in err  # the provider's own warning: stderr too

    def test_live_marks_needs_status(self, capsys):
        from scripts import paper_lab_ledger as cli

        with pytest.raises(SystemExit) as exc:
            cli.main(["--set-starting-cash", "9000", "--reason", "x", "--live-marks"])
        assert exc.value.code == 2


# ---------------------------------------------------------------------------
# fractional shares at about $10 a name (the 500-name equal-weight control on $5,000)
# ---------------------------------------------------------------------------

class TestFractionalFills:
    def test_a_ten_dollar_buy_and_sell_fill_fractional_shares(self, main_store):
        """$10 of a $400 stock is 0.025 shares: filled as such, never rounded to 0 or 1."""
        broker = paper_lab_ledger.open_lab_broker()
        quote = [{"symbol": "MSFT", "price": 400.0, "marketCap": 3e12}]
        buy = OrderIntent(strategy_id="lab/control/equal_weight", symbol="MSFT", side=OrderSide.BUY,
                          qty=0.025, order_type=OrderType.MARKET, client_order_id="frac-buy")
        with patch("data.fmp_client.quote", return_value=quote):
            res = asyncio.run(broker.submit_order(buy))
        assert res.status == OrderStatus.FILLED and res.filled_qty == pytest.approx(0.025)
        [pos] = paper_lab_ledger.open_lab_store().open_positions_by_strategy(
            ["lab/control/equal_weight"])["lab/control/equal_weight"]
        assert pos["qty"] == pytest.approx(0.025)
        spent = LAB_CASH - _cash(broker.store)
        assert 10.0 < spent < 10.01  # $10.00 plus a fraction of a cent of modelled cost

        sell = OrderIntent(strategy_id="lab/control/equal_weight", symbol="MSFT", side=OrderSide.SELL,
                           qty=0.025, order_type=OrderType.MARKET, client_order_id="frac-sell")
        with patch("data.fmp_client.quote", return_value=quote):
            res = asyncio.run(broker.submit_order(sell))
        assert res.status == OrderStatus.FILLED
        assert broker.store.count_closed_trades("lab/control/equal_weight") == 1

    def test_tiny_fills_cost_the_same_bps_as_large_ones(self):
        """TieredCostModel is proportional: no per-order minimum distorts a $10 trade.
        Known gap, pinned so a fix is a deliberate change: real brokers round the
        SEC and FINRA TAF sell fees UP to at least $0.01 per trade, which on a $10
        sale is about 10 bps; this model charges a fraction of a cent instead."""
        from execution.cost_model import TieredCostModel

        cm = TieredCostModel()
        small = cm.calculate_cost("buy", 0.025, 400.0, market_cap=3e12)
        large = cm.calculate_cost("buy", 25.0, 400.0, market_cap=3e12)
        assert small["total_bps"] == pytest.approx(large["total_bps"])
        sell_small = cm.calculate_cost("sell", 0.025, 400.0, market_cap=3e12)
        assert sell_small["sec_fee"] + sell_small["taf"] < 0.01  # no penny minimum (the gap above)


@pytest.mark.parametrize("now, started", [
    (datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc), False),   # 2026-11-30 19:30 ET: the UTC date is already 12-01
    (datetime(2026, 12, 1, 4, 59, tzinfo=timezone.utc), False),   # 23:59 ET
    (datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc), True),     # 00:00 ET on the start date
])
def test_lab_status_started_compares_the_et_date(monkeypatch, now, started):
    """lr034 (review 2026-11-30): the start date is an ET session date. Comparing
    the UTC date said "started" from 19:00 ET the evening before."""
    monkeypatch.setattr(settings, "PAPER_LAB_START_DATE", "2026-12-01")
    assert paper_lab_ledger.lab_status(now)["started"] is started


# ---------------------------------------------------------------------------
# batch review 30: partial-session label (br001), no 0.0 equity without an
# account row (br002), live marks priced at cost are said so (br003)
# ---------------------------------------------------------------------------

def _mark_row(sid, day, nav):
    return {"sleeve_id": sid, "session_date": day, "nav": nav, "market_value": 100.0,
            "cash": nav - 100.0, "realized_pnl": 0.0, "income_pnl": 0.0, "n_positions": 1, "source": "test"}


class TestBatchReview30LabEquity:
    SIDS = ["lab/l1_momentum/managed", "lab/l1_momentum/control", "lab/l2_value/managed"]

    def test_latest_marks_total_reports_the_previous_session(self, lab_store):
        from execution import lab_sleeve_store

        rows = [_mark_row(s, "2026-12-01", 1000.0) for s in self.SIDS]
        rows += [_mark_row(s, "2026-12-02", 1000.0) for s in self.SIDS[:2]]
        assert lab_sleeve_store.insert_marks(rows) == 5
        m = lab_sleeve_store.latest_marks_total()
        assert m["as_of"] == "2026-12-02" and m["n_sleeves"] == 2
        assert m["prev_as_of"] == "2026-12-01" and m["n_sleeves_prev"] == 3

    def test_single_session_has_no_previous_count(self, lab_store):
        from execution import lab_sleeve_store

        assert lab_sleeve_store.insert_marks([_mark_row(self.SIDS[0], "2026-12-02", 1000.0)]) == 1
        m = lab_sleeve_store.latest_marks_total()
        assert m["n_sleeves_prev"] is None and m["prev_as_of"] is None

    def test_fewer_sleeves_than_the_session_before_is_labelled_partial(self, lab_store):
        from execution import lab_sleeve_store
        from scripts import paper_lab_ledger as cli

        rows = [_mark_row(s, "2026-12-01", 1000.0) for s in self.SIDS]
        rows += [_mark_row(s, "2026-12-02", 1000.0) for s in self.SIDS[:2]]
        lab_sleeve_store.insert_marks(rows)
        out = cli._stored_equity()
        assert "PARTIAL?:" in out["equity_label"] and "2 sleeves marked, 3 on 2026-12-01" in out["equity_label"]
        assert "paused or retired" in out["equity_label"]
        assert out["marks"]["partial"] is True and out["marks"]["n_sleeves_marked_prev_session"] == 3

    def test_equal_sleeve_counts_are_not_partial(self, lab_store):
        from execution import lab_sleeve_store
        from scripts import paper_lab_ledger as cli

        rows = [_mark_row(s, d, 1000.0) for s in self.SIDS[:2] for d in ("2026-12-01", "2026-12-02")]
        lab_sleeve_store.insert_marks(rows)
        out = cli._stored_equity()
        assert out["equity_label"] == "as of 2026-12-02" and out["marks"]["partial"] is False

    def test_live_equity_without_an_account_row_is_unmarked_and_never_asks_the_store(self):
        from scripts import paper_lab_ledger as cli

        class Boom:
            def get_account(self):
                raise AssertionError("get_account must not be called without an account row")

        out = cli._live_equity(Boom(), None)
        assert out["equity"] is None and out["equity_label"] == "unmarked"

    def test_status_live_marks_on_a_ledger_without_the_account_table(self, lab_store, monkeypatch):
        from scripts import paper_lab_ledger as cli

        calls = []
        monkeypatch.setattr(paper_lab_ledger, "stored_snapshot", lambda store: {"cash": None, "positions": None})
        monkeypatch.setattr(PaperAccountStore, "get_account", lambda self: calls.append(1))
        out = cli._status(live_marks=True)
        assert out["equity"] is None and out["equity_label"] == "unmarked" and calls == []

    @staticmethod
    def _store_with_account(**kw):
        from execution.broker_base import AccountSnapshot

        class FakeStore:
            def get_account(self):
                return AccountSnapshot(equity=5000.0, cash=1000.0, buying_power=1000.0, **kw)

        return FakeStore()

    def test_estimated_marks_name_the_unpriced_value(self):
        from scripts import paper_lab_ledger as cli

        out = cli._live_equity(self._store_with_account(mark_is_estimated=True, unpriced_value=123.0,
                                                        unpriced_symbols=("AAPL",)), 1000.0)
        assert "partly estimated at cost" in out["equity_label"] and "$123.00" in out["equity_label"]
        assert out["marks"]["unpriced_value"] == 123.0 and out["marks"]["unpriced_symbols"] == ["AAPL"]
        assert out["equity"] == 5000.0

    def test_estimated_marks_with_unmeasured_value_say_so(self):
        from scripts import paper_lab_ledger as cli

        out = cli._live_equity(self._store_with_account(mark_is_estimated=True), 1000.0)
        assert "partly estimated at cost" in out["equity_label"] and "value not measured" in out["equity_label"]

    def test_fully_priced_marks_keep_the_plain_label(self):
        from scripts import paper_lab_ledger as cli

        out = cli._live_equity(self._store_with_account(), 1000.0)
        assert out["equity_label"] == "live quotes (--live-marks)"
