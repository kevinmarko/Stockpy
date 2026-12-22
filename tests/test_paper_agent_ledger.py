"""The agent-test ledger (execution/paper_agent_ledger.py, study A1).

The core claim: the two arms' cash and rows can never cross with the main, lab
or sleeves ledgers, their trades never reach Kelly, and no API read shows the
arms' results. Every store here is a per-test temp FILE (root conftest).
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import db_config
from data.paper_account_store import LEDGER_AGENT, PaperAccountStore, PaperOrder, PaperPosition
from db_config import session_scope
from execution import paper_agent_ledger, paper_lab_ledger, paper_sleeves_ledger
from execution import start_of_day_equity as sod
from execution.agent_paper_ids import ARMS, PICKS, PREFIX, TWIN, is_agent_paper_id
from settings import settings

ARM_CASH = 25_000.0


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_PAPER_ENABLED", True)
    monkeypatch.setattr(settings, "PAPER_AGENT_ARM_CASH", ARM_CASH)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", None)


@pytest.fixture
def main_store():
    return PaperAccountStore()


@pytest.fixture
def agent_store():
    store = paper_agent_ledger.open_agent_store()
    assert store is not None
    return store


def _cash(store) -> float:
    return float(store.get_account().cash)


def _rows(store, model) -> list:
    with session_scope(store.Session) as s:
        return [(r.strategy_id, r.symbol) for r in s.query(model).all()]


def _buy(store, sid, coid="c1", qty=2.0):
    return store.apply_fill(coid, "AAPL", "buy", qty, 100.0, 0.0, strategy_id=sid)


class TestIds:
    def test_arms(self):
        assert (PREFIX, PICKS, TWIN) == ("agent/", "agent/picks", "agent/twin")
        assert ARMS == (PICKS, TWIN)
        assert all(is_agent_paper_id(a) for a in ARMS)
        assert is_agent_paper_id("  AGENT/other ")

    @pytest.mark.parametrize("sid", ["agents/x", "main_pipeline", "lab/a/b", "", None, 3])
    def test_non_agent_ids(self, sid):
        assert not is_agent_paper_id(sid)


class TestSeparation:
    def test_seeded_with_both_arms_cash_once(self, agent_store, monkeypatch):
        assert agent_store.ledger == LEDGER_AGENT
        assert paper_agent_ledger.starting_cash() == 2 * ARM_CASH
        assert _cash(agent_store) == 2 * ARM_CASH
        monkeypatch.setattr(settings, "PAPER_AGENT_ARM_CASH", 1000.0)
        assert _cash(paper_agent_ledger.open_agent_store()) == 2 * ARM_CASH

    def test_arm_cash_is_frozen_when_the_ledger_is_seeded(self, agent_store, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_AGENT_ARM_CASH", 1000.0)
        assert paper_agent_ledger.seeded_arm_cash(agent_store) == ARM_CASH
        assert _buy(agent_store, PICKS)
        for readonly in (False, True):
            store = paper_agent_ledger.open_agent_store(readonly=readonly)
            assert paper_agent_ledger.seeded_arm_cash(store) == ARM_CASH

    def test_a_missing_record_is_rebuilt_only_before_the_first_trade(self, agent_store, monkeypatch):
        from sqlalchemy import text

        def forget():
            with agent_store.engine.begin() as conn:
                conn.execute(text("DROP TABLE agent_study"))

        forget()                                   # killed between seeding and freezing
        monkeypatch.setattr(settings, "PAPER_AGENT_ARM_CASH", 1000.0)
        paper_agent_ledger.open_agent_store()
        assert paper_agent_ledger.seeded_arm_cash(agent_store) == ARM_CASH
        assert _buy(agent_store, PICKS)
        forget()
        paper_agent_ledger.open_agent_store()
        assert paper_agent_ledger.seeded_arm_cash(agent_store) is None      # never guessed

    @pytest.mark.parametrize("sid", ARMS)
    def test_main_lab_and_sleeves_refuse_agent_ids(self, main_store, agent_store, sid):
        others = [main_store, paper_lab_ledger.open_lab_store(),
                  paper_sleeves_ledger.open_sleeves_store()]
        for i, store in enumerate(others):
            before = _cash(store)
            assert not _buy(store, sid, coid=f"x{i}")
            assert _cash(store) == before
            assert _rows(store, PaperOrder) == [] and _rows(store, PaperPosition) == []
            assert "agent" in store.pop_refusal_reason(f"x{i}")
        assert _cash(agent_store) == 2 * ARM_CASH

    @pytest.mark.parametrize("sid", ["main_pipeline", "untagged", "Manual Trade", "lab/g/a",
                                     "module/momentum", "rulearm/s3/A", "spy_timing/base", None])
    def test_agent_store_refuses_everything_else(self, agent_store, sid):
        assert not _buy(agent_store, sid)
        assert _cash(agent_store) == 2 * ARM_CASH
        assert _rows(agent_store, PaperOrder) == []

    def test_an_arm_trade_moves_only_agent_cash(self, main_store, agent_store):
        main_before = _cash(main_store)
        assert _buy(agent_store, PICKS)
        assert _cash(agent_store) == 2 * ARM_CASH - 200.0
        assert _cash(main_store) == main_before

    def test_broker_opens_on_the_agent_ledger(self, agent_store):
        broker = paper_agent_ledger.open_agent_broker()
        assert broker.store.ledger == LEDGER_AGENT
        assert broker.store._ledger_refusal("main_pipeline") is not None


class TestNoKellyBridge:
    def test_closed_arm_trade_is_never_bridged(self, agent_store, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        store = paper_agent_ledger.open_agent_store()
        assert store._transactions_store is None
        assert _buy(store, PICKS)
        assert store.apply_fill("s1", "AAPL", "sell", 2.0, 110.0, 0.0, strategy_id=PICKS)
        assert store.count_closed_trades(PICKS) == 1
        assert store._transactions_bridge_failures == 0

    def test_bridge_exclusion_names_arms(self, main_store):
        class Pos:
            strategy_id = TWIN
            symbol = "AAPL"
            entry_ts = None

        assert "agent-test" in main_store._bridge_exclusion_reason(Pos(), None)


class TestUrlCollision:
    def _resolve(self, monkeypatch, url):
        monkeypatch.setattr(settings, "PAPER_AGENT_DATABASE_URL", url)
        return db_config.resolve_paper_agent_database_url()

    def test_default_is_a_sibling_file(self, monkeypatch):
        url, reason = self._resolve(monkeypatch, None)
        assert reason is None and url.endswith("paper_agent.db")

    @pytest.mark.parametrize("other", [
        lambda: db_config.resolve_database_url(),
        lambda: db_config.resolve_paper_lab_database_url()[0],
        lambda: db_config.resolve_paper_sleeves_database_url()[0],
    ])
    def test_setting_naming_another_ledger_is_refused(self, monkeypatch, other):
        url, reason = self._resolve(monkeypatch, other())
        assert url is None and "agent ledger unavailable" in reason
        assert "sqlite:" not in reason

    def test_postgres_main_without_override_is_unavailable(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_AGENT_DATABASE_URL", None)
        url, reason = db_config.resolve_paper_agent_database_url("postgresql://u:p@h/db")
        assert url is None and "PAPER_AGENT_DATABASE_URL" in reason

    def test_store_refuses_another_ledgers_file(self, main_store):
        for url in (str(main_store.engine.url),
                    paper_lab_ledger.resolve_paper_lab_database_url()[0],
                    paper_sleeves_ledger.resolve_paper_sleeves_database_url()[0]):
            with pytest.raises(ValueError):
                PaperAccountStore(url, ledger=LEDGER_AGENT)
        with pytest.raises(ValueError):
            PaperAccountStore(ledger=LEDGER_AGENT)


class TestSwitchAndEnsure:
    def test_disabled_opens_nothing(self, monkeypatch):
        monkeypatch.setattr(settings, "AGENT_PAPER_ENABLED", False)
        assert paper_agent_ledger.ledger_enabled() is False
        assert paper_agent_ledger.open_agent_store() is None
        assert paper_agent_ledger.open_agent_broker() is None
        assert paper_agent_ledger.ensure_agent_ledger() is False
        assert paper_agent_ledger.agent_ledger_url()[0] is None

    def test_readonly_before_creation_is_none(self):
        assert paper_agent_ledger.open_agent_store(readonly=True) is None
        assert paper_agent_ledger.ensure_agent_ledger() is True
        assert paper_agent_ledger.open_agent_store(readonly=True) is not None

    def test_daemon_ensure_seeds(self):
        from desktop.daemon_runtime import OrchestratorDaemon

        OrchestratorDaemon._ensure_paper_agent_ledger()
        assert _cash(paper_agent_ledger.open_agent_store()) == 2 * ARM_CASH

    def test_setting_defaults(self):
        fields = type(settings).model_fields
        assert fields["AGENT_PAPER_ENABLED"].default is True
        assert fields["PAPER_AGENT_ARM_CASH"].default == ARM_CASH
        assert fields["PAPER_AGENT_DATABASE_URL"].default is None
        assert fields["PAPER_AGENT_MAX_ORDER_RATE_PER_MIN"].default == 60
        assert paper_agent_ledger.max_order_rate_per_min() == settings.PAPER_AGENT_MAX_ORDER_RATE_PER_MIN


def test_start_of_day_equity_has_its_own_file(tmp_path):
    assert sod.LEDGER_FILENAMES["agent"] not in {
        v for k, v in sod.LEDGER_FILENAMES.items() if k != "agent"}


class TestUniverse:
    def test_held_arm_symbol_is_kept_observe_only(self, agent_store):
        from pipeline.advisory_inputs import build_universe_detailed

        assert agent_store.apply_fill("u1", "ZZAGENT", "buy", 1.0, 10.0, 0.0, strategy_id=TWIN)
        build = build_universe_detailed(None, warn_stale_discovery=False)
        assert "ZZAGENT" in build.symbols
        assert "ZZAGENT" in build.rule_study_observe_only
        assert "ZZAGENT" not in build.pipeline_held


class TestCorporateActions:
    def test_agent_ledger_gets_its_own_run(self, agent_store, monkeypatch):
        from execution import paper_corporate_actions as pca
        from pipeline import production_steps as ps

        seen = []
        monkeypatch.setattr(pca, "run_paper_corporate_actions",
                            lambda store, **kw: seen.append(store.ledger) or "report")
        monkeypatch.setattr(ps, "should_persist", lambda ctx: True)
        assert ps.PaperCorporateActionsStep._run_agent(object()) == "report"
        assert seen == [LEDGER_AGENT]

    def test_not_created_here(self):
        from pipeline import production_steps as ps

        assert ps.PaperCorporateActionsStep._run_agent(object()) is None
        assert paper_agent_ledger.open_agent_store(readonly=True) is None


class TestApiWithholdsTheAgentLedger:
    @pytest.fixture
    def api(self, monkeypatch):
        from api import pilots_api

        monkeypatch.setattr(settings, "STATE_API_TOKEN", "agent-read-tok")
        client = TestClient(pilots_api.app, client=("127.0.0.1", 54125))
        client.headers["Authorization"] = "Bearer agent-read-tok"
        return client

    def test_account_says_why_and_shows_no_number(self, api, agent_store):
        _buy(agent_store, PICKS)
        body = api.get("/pilots/paper-broker/account?ledger=agent").json()
        assert body["equity"] is None and body["cash"] is None and body["buying_power"] is None
        assert "withheld" in body["error"]

    @pytest.mark.parametrize("route", ["positions", "orders", "closed-trades"])
    def test_lists_are_refused(self, api, agent_store, route):
        _buy(agent_store, PICKS)
        resp = api.get(f"/pilots/paper-broker/{route}?ledger=agent")
        assert resp.status_code == 503
        assert "withheld" in resp.json()["detail"]
        assert "AAPL" not in resp.text
