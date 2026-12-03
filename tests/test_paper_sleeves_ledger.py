"""The separate paper-sleeves ledger (execution/paper_sleeves_ledger.py, PR 1).

Infrastructure only: the sleeve runners still trade the main account. What is
under test:

* the sleeves ledger is its own database with its own cash, accepts only the
  three sleeve families (plus reductions of positions it already holds under
  a retired label), never starts the Kelly bridge and refuses to open on the
  main or the lab database (a collision is refused on the sleeves side only:
  the lab keeps working);
* with the switch date unset (the shipped default) every guard is dormant;
* once the switch is in effect (date reached, or the sticky marker recorded)
  the MAIN ledger refuses any sleeve fill that opens or adds exposure, flips
  included, writing nothing, while legacy sleeve positions on main still
  reduce and close there (cash credited, entry_ts kept);
* the broker rejects such an entry with its real reason before any quote fetch;
* the marker is insert-once, records a UTC instant, and keeps main entries
  closed when the date is later moved or cleared;
* start-of-day equity has its own file; corporate actions run on the sleeves
  ledger, and a symbol is fetched from FMP once per cycle across ledgers.

Every store is on a per-test temp FILE (the root conftest redirects the main,
lab and sleeves databases under ``tmp_path``). No network: quotes are patched.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import inspect, text

import db_config
from data.paper_account_store import (
    LEDGER_SLEEVES,
    PaperAccountStore,
    PaperEntrySnapshot,
    PaperOrder,
    PaperPosition,
)
from db_config import session_scope
from execution import paper_lab_ledger
from execution import paper_sleeves_ledger as psl
from execution import start_of_day_equity as sod
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.forward_test_ids import all_sleeves
from execution.module_sleeve_ids import module_sleeve_id
from execution.rule_arm_ids import rule_arm_id
from settings import settings

FWD_ID = all_sleeves()[0][0]
MOD_ID = module_sleeve_id("momentum")
ARM_ID = rule_arm_id("s3", "A")
SLEEVE_IDS = [FWD_ID, MOD_ID, ARM_ID]
LAB_ID = "lab/l1_momentum/managed"
SLEEVES_CASH = 1_000_000.0
MAIN_CASH = 1_000_000.0
PAST = "2020-01-06"
FUTURE = "2099-01-05"


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", True)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_STARTING_CASH", SLEEVES_CASH)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", None)
    monkeypatch.setattr(settings, "FMP_PAPER_STARTING_CASH", MAIN_CASH)
    monkeypatch.setattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)


@pytest.fixture
def main_store():
    return PaperAccountStore()  # the conftest's per-test main paper DB


@pytest.fixture
def sleeves_store():
    store = psl.open_sleeves_store()
    assert store is not None
    return store


def _cash(store) -> float:
    """Cash from the database (no quote fetch)."""
    with store.engine.connect() as conn:
        return float(conn.execute(text("SELECT cash_balance FROM paper_account WHERE id = 1")).scalar())


def _rows(store, model) -> list:
    with session_scope(store.Session) as s:
        return [(r.strategy_id, r.symbol) for r in s.query(model).all()]


def _qty(store, sid, sym="SPY") -> float:
    with session_scope(store.Session) as s:
        p = s.query(PaperPosition).filter_by(strategy_id=sid, symbol=sym).first()
        return 0.0 if p is None else float(p.qty)


def _switch(monkeypatch, when=PAST):
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", when)


def _short(store, coid, sid, qty=10.0, px=100.0):
    return store.apply_fill(coid, "SPY", "sell", qty, px, 0.0, strategy_id=sid,
                            allow_short=True, collateral_required=qty * px)


# ---------------------------------------------------------------------------
# the ledger itself
# ---------------------------------------------------------------------------

class TestLedger:
    def test_seeds_its_own_cash_in_its_own_database(self, main_store, sleeves_store):
        assert sleeves_store.ledger == LEDGER_SLEEVES
        assert _cash(sleeves_store) == SLEEVES_CASH
        assert not db_config.same_database(str(sleeves_store.engine.url), str(main_store.engine.url))

    @pytest.mark.parametrize("sid", SLEEVE_IDS)
    def test_accepts_the_three_sleeve_families(self, sleeves_store, sid):
        assert sleeves_store.apply_fill("s-" + sid[:5], "SPY", "buy", 2.0, 100.0, 0.0, strategy_id=sid)
        assert _qty(sleeves_store, sid) == 2.0
        assert _cash(sleeves_store) == pytest.approx(SLEEVES_CASH - 200.0)

    @pytest.mark.parametrize("sid", ["main_pipeline", "Manual Trade", "untagged", LAB_ID, "hedge"])
    def test_refuses_everything_else_and_writes_nothing(self, sleeves_store, sid):
        assert not sleeves_store.apply_fill("x1", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=sid)
        assert _cash(sleeves_store) == SLEEVES_CASH
        assert _rows(sleeves_store, PaperOrder) == []
        with pytest.raises(ValueError):
            sleeves_store.record_entry_snapshot("SPY", sid, datetime.now(timezone.utc), 1.0, "buy", 1.0)

    def test_held_position_under_a_retired_label_can_still_be_reduced(self, sleeves_store, monkeypatch):
        # Review N3: a forward-test variant removed from the labels must not
        # strand the position the sleeves ledger already holds under it.
        from execution import module_sleeve_ids

        assert sleeves_store.apply_fill("h1", "SPY", "buy", 3.0, 100.0, 0.0, strategy_id=FWD_ID)
        real = module_sleeve_ids.is_paper_sleeve_strategy
        monkeypatch.setattr(module_sleeve_ids, "is_paper_sleeve_strategy",
                            lambda sid: False if sid == FWD_ID else real(sid))
        assert sleeves_store.ledger_refusal_for_intent(FWD_ID, "SPY", "sell", 1.0) is None
        assert sleeves_store.apply_fill("h2", "SPY", "sell", 1.0, 100.0, 0.0, strategy_id=FWD_ID)
        assert _qty(sleeves_store, FWD_ID) == 2.0
        assert not sleeves_store.apply_fill("h3", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=FWD_ID)
        assert "not a paper sleeve" in sleeves_store.pop_refusal_reason("h3")
        assert not sleeves_store.apply_fill("h4", "SPY", "sell", 5.0, 100.0, 0.0, strategy_id=FWD_ID)
        assert sleeves_store.apply_fill("h5", "SPY", "sell", 2.0, 100.0, 0.0, strategy_id=FWD_ID)
        assert _qty(sleeves_store, FWD_ID) == 0.0
        # Nothing held any more: the retired id is refused outright again.
        assert not sleeves_store.apply_fill("h6", "SPY", "sell", 1.0, 100.0, 0.0, strategy_id=FWD_ID)

    def test_retag_on_sleeves_refuses_non_sleeve_ids(self, sleeves_store):
        sleeves_store.apply_fill("r1", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=MOD_ID)
        with pytest.raises(ValueError):
            sleeves_store.retag_position("SPY", MOD_ID, "main_pipeline")

    def test_never_starts_the_kelly_bridge(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)
        store = psl.open_sleeves_store()
        assert store._transactions_store is None
        assert store.apply_fill("b1", "SPY", "buy", 2.0, 100.0, 0.0, strategy_id=MOD_ID)
        assert store.apply_fill("b2", "SPY", "sell", 2.0, 110.0, 0.0, strategy_id=MOD_ID)
        with store.engine.connect() as conn:
            if inspect(conn).has_table("trades"):
                assert conn.execute(text("SELECT COUNT(*) FROM trades")).scalar() == 0

    def test_seeds_once_and_never_reseeds(self, monkeypatch):
        assert psl.ensure_sleeves_ledger()
        store = psl.open_sleeves_store()
        store.apply_fill("o1", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=FWD_ID)
        monkeypatch.setattr(settings, "PAPER_SLEEVES_STARTING_CASH", 5.0)
        assert psl.ensure_sleeves_ledger()
        assert _cash(psl.open_sleeves_store()) == pytest.approx(SLEEVES_CASH - 100.0)

    def test_disabled_ledger_opens_nothing(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", False)
        assert psl.open_sleeves_store() is None
        assert psl.open_sleeves_broker() is None
        assert psl.ensure_sleeves_ledger() is False
        assert psl.sleeves_status()["available"] is False

    def test_readonly_open_before_creation_is_none(self):
        assert psl.open_sleeves_store(readonly=True) is None


# ---------------------------------------------------------------------------
# where the database lives
# ---------------------------------------------------------------------------

class TestResolver:
    MAIN = "sqlite:////data/quant_platform.db"

    def test_default_is_a_sibling_file(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_SLEEVES_DATABASE_URL", None)
        url, reason = db_config.resolve_paper_sleeves_database_url(self.MAIN)
        assert reason is None
        assert url == f"sqlite:///{settings.LOCAL_DATA_ROOT / 'paper_sleeves.db'}"

    def test_override_is_used(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "PAPER_SLEEVES_DATABASE_URL", f"sqlite:///{tmp_path / 's.db'}")
        url, _ = db_config.resolve_paper_sleeves_database_url(self.MAIN)
        assert url.endswith("s.db")

    @pytest.mark.parametrize("override", ["sqlite:////data/quant_platform.db",
                                          "sqlite:////data/../data/quant_platform.db"])
    def test_override_naming_the_main_db_is_refused(self, monkeypatch, override):
        monkeypatch.setattr(settings, "PAPER_SLEEVES_DATABASE_URL", override)
        url, reason = db_config.resolve_paper_sleeves_database_url(self.MAIN)
        assert url is None and "main database" in reason

    def test_override_naming_the_lab_db_refuses_only_the_sleeves_side(self, monkeypatch, tmp_path):
        # Review N1: a sleeves URL that collides with the lab's database takes
        # the sleeves ledger down, never the live lab ledger.
        shared = f"sqlite:///{tmp_path / 'shared.db'}"
        monkeypatch.setattr(settings, "PAPER_SLEEVES_DATABASE_URL", shared)
        monkeypatch.setattr(settings, "PAPER_LAB_DATABASE_URL", shared)
        url, reason = db_config.resolve_paper_sleeves_database_url(self.MAIN)
        assert url is None and "paper-lab" in reason
        url, reason = db_config.resolve_paper_lab_database_url(self.MAIN)
        assert url == shared and reason is None

    def test_default_lab_file_is_refused_as_a_sleeves_override(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_LAB_DATABASE_URL", None)
        monkeypatch.setattr(settings, "PAPER_SLEEVES_DATABASE_URL",
                            f"sqlite:///{settings.LOCAL_DATA_ROOT / 'paper_lab.db'}")
        url, reason = db_config.resolve_paper_sleeves_database_url(self.MAIN)
        assert url is None and "paper-lab" in reason

    def test_postgres_main_without_override_is_unavailable(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_SLEEVES_DATABASE_URL", None)
        url, reason = db_config.resolve_paper_sleeves_database_url("postgresql://u:secret@h/db")
        assert url is None and "PAPER_SLEEVES_DATABASE_URL" in reason
        assert "secret" not in reason

    def test_lab_resolver_unchanged_for_a_postgres_main(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_LAB_DATABASE_URL", None)
        url, reason = db_config.resolve_paper_lab_database_url("postgresql://u:secret@h/db")
        assert url is None and "PAPER_LAB_DATABASE_URL" in reason and "for the lab" in reason

    def test_store_on_the_main_database_is_refused(self):
        from data import paper_account_store as pas

        with pytest.raises(ValueError):
            PaperAccountStore(pas.resolve_database_url(), ledger="sleeves")
        with pytest.raises(ValueError):
            PaperAccountStore(None, ledger="sleeves")

    def test_sleeves_store_on_the_lab_database_is_refused(self):
        lab_url, _ = paper_lab_ledger.lab_ledger_url()
        with pytest.raises(ValueError):
            PaperAccountStore(lab_url, ledger="sleeves")

    def test_sleeves_url_on_the_lab_file_leaves_the_lab_ledger_working(self, monkeypatch, tmp_path):
        # Review N1: the lab's database mistyped as the sleeves URL. The real
        # db_config resolvers (the conftest redirects the module-level ones).
        from data import paper_account_store as pas

        lab_url = f"sqlite:///{tmp_path / 'n1_lab.db'}"
        monkeypatch.setattr(settings, "PAPER_LAB_DATABASE_URL", lab_url)
        monkeypatch.setattr(settings, "PAPER_SLEEVES_DATABASE_URL", lab_url)
        monkeypatch.setattr(paper_lab_ledger, "resolve_paper_lab_database_url",
                            lambda: db_config.resolve_paper_lab_database_url(pas.resolve_database_url()))
        monkeypatch.setattr(psl, "resolve_paper_sleeves_database_url",
                            lambda: db_config.resolve_paper_sleeves_database_url(pas.resolve_database_url()))
        url, reason = psl.sleeves_ledger_url()
        assert url is None and "paper-lab" in reason
        assert psl.open_sleeves_store() is None
        assert paper_lab_ledger.lab_ledger_url() == (lab_url, None)
        lab = PaperAccountStore(lab_url, ledger="lab")
        assert lab.apply_fill("lab-n1", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=LAB_ID)
        with pytest.raises(ValueError):
            PaperAccountStore(lab_url, ledger="sleeves")

    def test_no_test_opens_real_paper_sleeves_db(self):
        url, _ = psl.sleeves_ledger_url()
        real_root = os.path.realpath(os.path.expanduser("~/.stockpy_local"))
        assert not os.path.realpath(db_config.sqlite_file_path(url)).startswith(real_root)
        assert os.path.basename(db_config.sqlite_file_path(url)) == "pytest_isolated_paper_sleeves.db"


# ---------------------------------------------------------------------------
# the main ledger's guard
# ---------------------------------------------------------------------------

class TestDormantByDefault:
    def test_switch_date_ships_set_and_the_suite_baseline_is_unswitched(self):
        # PR 2 ships the operator's date (2026-11-30: 2026-12-07); the root
        # conftest pins the suite's baseline to "not switched".
        from settings import Settings

        assert Settings.model_fields["PAPER_SLEEVES_LEDGER_SWITCH_DATE"].default == "2026-12-07"
        assert psl.switch_date() is None
        assert psl.entries_moved() is False

    @pytest.mark.parametrize("sid", SLEEVE_IDS)
    def test_main_takes_sleeve_entries_while_dormant(self, main_store, sid):
        assert main_store.apply_fill("d1", "SPY", "buy", 2.0, 100.0, 0.0, strategy_id=sid)
        assert main_store.apply_fill("d2", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=sid)
        assert _qty(main_store, sid) == 3.0

    def test_main_takes_sleeve_entries_before_the_date(self, main_store, monkeypatch):
        _switch(monkeypatch, FUTURE)
        assert psl.entries_moved() is False
        assert main_store.apply_fill("f1", "SPY", "buy", 2.0, 100.0, 0.0, strategy_id=MOD_ID)
        assert _short(main_store, "f2", FWD_ID)

    def test_switch_date_must_be_iso_or_empty(self):
        from pydantic import ValidationError

        from settings import Settings

        s = settings.model_copy()
        assert Settings.__pydantic_validator__.validate_assignment(
            s, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", "").PAPER_SLEEVES_LEDGER_SWITCH_DATE is None
        with pytest.raises(ValidationError):
            Settings.__pydantic_validator__.validate_assignment(
                settings.model_copy(), "PAPER_SLEEVES_LEDGER_SWITCH_DATE", "next monday")


class TestMainRefusesSleeveEntriesAfterSwitch:
    @pytest.mark.parametrize("sid", SLEEVE_IDS)
    def test_buy_open_is_refused_and_writes_nothing(self, main_store, monkeypatch, sid):
        _switch(monkeypatch)
        assert not main_store.apply_fill("e1", "SPY", "buy", 2.0, 100.0, 0.0, strategy_id=sid)
        assert _cash(main_store) == MAIN_CASH
        assert _rows(main_store, PaperPosition) == []
        assert _rows(main_store, PaperOrder) == []

    @pytest.mark.parametrize("sid", SLEEVE_IDS)
    def test_add_to_a_legacy_long_is_refused(self, main_store, monkeypatch, sid):
        assert main_store.apply_fill("a1", "SPY", "buy", 2.0, 100.0, 0.0, strategy_id=sid)
        _switch(monkeypatch)
        cash = _cash(main_store)
        assert not main_store.apply_fill("a2", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=sid)
        assert _qty(main_store, sid) == 2.0 and _cash(main_store) == cash

    @pytest.mark.parametrize("sid", SLEEVE_IDS)
    def test_sell_open_short_is_refused(self, main_store, monkeypatch, sid):
        _switch(monkeypatch)
        assert not _short(main_store, "s1", sid)
        assert _rows(main_store, PaperPosition) == []

    @pytest.mark.parametrize("sid", SLEEVE_IDS)
    def test_add_to_a_legacy_short_is_refused(self, main_store, monkeypatch, sid):
        assert _short(main_store, "s2", sid, qty=5.0)
        _switch(monkeypatch)
        assert not _short(main_store, "s3", sid, qty=1.0)
        assert _qty(main_store, sid) == -5.0

    @pytest.mark.parametrize("sid", SLEEVE_IDS)
    def test_flip_through_zero_is_refused_whole(self, main_store, monkeypatch, sid):
        assert main_store.apply_fill("p1", "SPY", "buy", 2.0, 100.0, 0.0, strategy_id=sid)
        _switch(monkeypatch)
        assert not main_store.apply_fill("p2", "SPY", "sell", 5.0, 100.0, 0.0, strategy_id=sid,
                                         allow_short=True, collateral_required=300.0)
        assert _qty(main_store, sid) == 2.0
        assert main_store.count_closed_trades(sid) == 0

    def test_entry_snapshot_is_refused(self, main_store, monkeypatch):
        _switch(monkeypatch)
        with pytest.raises(ValueError, match="sleeves ledger"):
            main_store.record_entry_snapshot("SPY", MOD_ID, datetime.now(timezone.utc), 100.0, "buy", 1.0)
        with session_scope(main_store.Session) as s:
            assert s.query(PaperEntrySnapshot).count() == 0

    def test_main_pipeline_and_manual_are_unaffected(self, main_store, monkeypatch):
        _switch(monkeypatch)
        assert main_store.apply_fill("m1", "SPY", "buy", 2.0, 100.0, 0.0, strategy_id="main_pipeline")
        assert main_store.apply_fill("m2", "AAPL", "buy", 1.0, 100.0, 0.0, strategy_id="Manual Trade")
        main_store.record_entry_snapshot("SPY", "main_pipeline", datetime.now(timezone.utc), 100.0, "buy", 1.0)

    def test_the_sleeves_ledger_takes_the_entries(self, sleeves_store, monkeypatch):
        _switch(monkeypatch)
        for sid in SLEEVE_IDS:
            assert sleeves_store.apply_fill("y-" + sid[:6], "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=sid)
        assert _short(sleeves_store, "y-short", FWD_ID, qty=1.0)

    def test_an_already_filled_entry_retried_after_the_switch_is_a_noop(self, main_store, monkeypatch):
        assert main_store.apply_fill("rt1", "SPY", "buy", 2.0, 100.0, 0.0, strategy_id=MOD_ID)
        _switch(monkeypatch)
        assert main_store.apply_fill("rt1", "SPY", "buy", 2.0, 100.0, 0.0, strategy_id=MOD_ID)
        assert _qty(main_store, MOD_ID) == 2.0


class TestUnconditionalRefusals:
    """Multi-leg, roll and retag refuse sleeve ids on main whatever the date
    (no sleeve runner uses them)."""

    @pytest.mark.parametrize("sid", SLEEVE_IDS)
    def test_multi_leg_roll_and_retag(self, main_store, sid):
        legs = [{"symbol": "SPY 260116C00500000", "side": "buy", "qty": 1, "fill_price": 1.0}]
        assert not main_store.apply_multi_leg_fill("ml1", "SPY", "x", 1, legs, -100.0, 0.0, strategy_id=sid)
        assert not main_store.apply_roll_fill("rl1", "SPY", "x", 1, [], legs, -100.0, strategy_id=sid)
        assert _cash(main_store) == MAIN_CASH and _rows(main_store, PaperOrder) == []
        main_store.apply_fill("rg1", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id="untagged")
        with pytest.raises(ValueError):
            main_store.retag_position("SPY", "untagged", sid)

    def test_retag_of_non_sleeve_ids_on_main_still_works(self, main_store):
        main_store.apply_fill("rg2", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id="untagged")
        assert main_store.retag_position("SPY", "untagged", "main_pipeline")


class TestLegacyExitsKeepWorkingOnMain:
    @pytest.mark.parametrize("sid", SLEEVE_IDS)
    def test_partial_then_full_sell(self, main_store, monkeypatch, sid):
        assert main_store.apply_fill("l1", "SPY", "buy", 4.0, 100.0, 0.0, strategy_id=sid)
        with session_scope(main_store.Session) as s:
            entry_ts = s.query(PaperPosition).filter_by(strategy_id=sid).one().entry_ts
        _switch(monkeypatch)
        cash = _cash(main_store)
        assert main_store.apply_fill("l2", "SPY", "sell", 1.0, 110.0, 0.0, strategy_id=sid)
        assert _qty(main_store, sid) == 3.0
        assert _cash(main_store) == pytest.approx(cash + 110.0)
        with session_scope(main_store.Session) as s:
            assert s.query(PaperPosition).filter_by(strategy_id=sid).one().entry_ts == entry_ts
        assert main_store.apply_fill("l3", "SPY", "sell", 3.0, 120.0, 0.0, strategy_id=sid)
        assert _qty(main_store, sid) == 0.0
        assert _cash(main_store) == pytest.approx(cash + 110.0 + 360.0)
        assert main_store.count_closed_trades(sid) == 2

    def test_short_cover_pays_from_main_cash(self, main_store, monkeypatch):
        assert _short(main_store, "c1", FWD_ID, qty=10.0, px=100.0)
        _switch(monkeypatch)
        cash = _cash(main_store)
        assert main_store.apply_fill("c2", "SPY", "buy", 4.0, 90.0, 0.0, strategy_id=FWD_ID)
        assert _qty(main_store, FWD_ID) == -6.0
        assert _cash(main_store) == pytest.approx(cash - 360.0)
        assert main_store.apply_fill("c3", "SPY", "buy", 6.0, 90.0, 0.0, strategy_id=FWD_ID)
        assert _qty(main_store, FWD_ID) == 0.0


# ---------------------------------------------------------------------------
# the sticky marker
# ---------------------------------------------------------------------------

class TestMarker:
    def test_refused_while_dormant_or_before_the_date(self, monkeypatch):
        assert psl.mark_switched(actor="t")["ok"] is False
        _switch(monkeypatch, FUTURE)
        assert psl.mark_switched(actor="t")["ok"] is False
        assert psl.switch_marker() is None

    def test_insert_once_with_a_utc_instant(self, monkeypatch):
        _switch(monkeypatch)
        t1 = datetime(2026, 12, 7, 14, 31, tzinfo=timezone.utc)
        first = psl.mark_switched(t1, actor="runner")
        assert first["ok"] and first["marker"]["switched_at_utc"] == t1.isoformat()
        assert first["marker"]["session_date"] == "2026-12-07"
        psl.reset_marker_cache()
        again = psl.mark_switched(datetime(2026, 12, 8, 15, tzinfo=timezone.utc), actor="other")
        assert again["ok"] and again["marker"]["switched_at_utc"] == t1.isoformat()
        assert again["marker"]["actor"] == "runner"

    def test_table_lives_in_the_main_db_only(self, main_store, sleeves_store, monkeypatch):
        _switch(monkeypatch)
        assert psl.mark_switched(actor="t")["ok"]
        assert inspect(main_store.engine).has_table(psl.SWITCH_TABLE)
        assert not inspect(sleeves_store.engine).has_table(psl.SWITCH_TABLE)

    @pytest.mark.parametrize("later", [FUTURE, None])
    def test_moving_or_clearing_the_date_cannot_reopen_main(self, main_store, monkeypatch, later):
        _switch(monkeypatch)
        assert psl.mark_switched(actor="t")["ok"]
        monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", later)
        psl.reset_marker_cache()  # a restarted process reads it from the database
        assert psl.entries_moved() is True
        assert not main_store.apply_fill("k1", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=MOD_ID)

    def test_unreadable_marker_fails_closed(self, main_store, monkeypatch):
        def boom(engine):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(psl, "_marker_row", boom)
        assert psl.entries_moved(engine=main_store.engine) is True
        assert not main_store.apply_fill("u1", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=MOD_ID)
        assert main_store.apply_fill("u2", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id="main_pipeline")

    def test_unreadable_marker_reason_is_its_own(self, main_store, monkeypatch):
        def boom(engine):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(psl, "_marker_row", boom)
        reason = main_store.ledger_refusal_for_intent(MOD_ID, "SPY", "buy", 1.0)
        assert "could not be read" in reason and "since" not in reason

    def test_read_error_while_dormant_reuses_the_last_good_read(self, main_store, monkeypatch):
        # Review S1: with the switch date unset, a failed marker read after a
        # good "no marker" read must not block sleeve entries.
        assert psl.entries_moved_reason(engine=main_store.engine) is None  # one good read
        calls = []

        def boom(engine):
            calls.append(1)
            raise RuntimeError("database is locked")

        monkeypatch.setattr(psl, "_marker_row", boom)
        monkeypatch.setattr(psl, "_NO_MARKER_TTL_SECONDS", 0.0)  # force a re-read
        assert psl.entries_moved_reason(engine=main_store.engine) is None
        assert calls, "the probe was not exercised"
        assert main_store.ledger_refusal_for_intent(MOD_ID, "SPY", "buy", 1.0) is None
        assert main_store.apply_fill("r1", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=MOD_ID)

    def test_a_fresh_good_read_is_reused_without_a_database_read(self, main_store, monkeypatch):
        assert psl.entries_moved_reason(engine=main_store.engine) is None
        monkeypatch.setattr(psl, "_marker_row", lambda engine: pytest.fail("read"))
        assert main_store.apply_fill("r2", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=MOD_ID)

    def test_last_good_read_is_never_reused_once_the_date_is_set(self, main_store, monkeypatch):
        assert psl.entries_moved_reason(engine=main_store.engine) is None
        _switch(monkeypatch, FUTURE)

        def boom(engine):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(psl, "_marker_row", boom)
        assert psl.entries_moved_reason(engine=main_store.engine) == psl.MOVED_UNREADABLE

    def test_no_marker_read_for_non_sleeve_ids(self, main_store, monkeypatch):
        monkeypatch.setattr(psl, "entries_moved", lambda *a, **k: pytest.fail("read"))
        assert main_store.apply_fill("n1", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id="main_pipeline")


@pytest.mark.parametrize("cur,side,qty,opens", [
    (0.0, "buy", 1.0, True), (2.0, "buy", 1.0, True), (2.0, "sell", 1.0, False),
    (2.0, "sell", 2.0, False), (2.0, "sell", 3.0, True), (0.0, "sell", 1.0, True),
    (-2.0, "sell", 1.0, True), (-2.0, "buy", 2.0, False), (-2.0, "buy", 3.0, True),
    (2.0, "hold", 1.0, True), (2.0, "sell", float("nan"), True), (None, "buy", 1.0, True),
])
def test_opens_exposure(cur, side, qty, opens):
    assert psl.opens_exposure(cur, side, qty) is opens


# ---------------------------------------------------------------------------
# broker
# ---------------------------------------------------------------------------

def _intent(sid=MOD_ID, coid="sl-coid-1", qty=2.0, side=OrderSide.BUY):
    return OrderIntent(strategy_id=sid, symbol="SPY", side=side, qty=qty,
                       order_type=OrderType.MARKET, client_order_id=coid)


class TestBroker:
    def test_main_broker_rejects_a_sleeve_entry_before_any_quote_fetch(self, main_store, monkeypatch):
        from execution.fmp_paper_broker import FMPPaperBroker

        _switch(monkeypatch)
        broker = FMPPaperBroker()
        with patch("data.fmp_client.quote", return_value=[{"symbol": "SPY", "price": 100.0}]) as q:
            result = asyncio.run(broker.submit_order(_intent()))
        assert result.status == OrderStatus.REJECTED
        assert "sleeves ledger" in result.error_message
        q.assert_not_called()
        assert _cash(main_store) == MAIN_CASH

    def test_main_broker_still_fills_a_legacy_exit(self, main_store, monkeypatch):
        from execution.fmp_paper_broker import FMPPaperBroker

        assert main_store.apply_fill("le1", "SPY", "buy", 2.0, 100.0, 0.0, strategy_id=MOD_ID)
        _switch(monkeypatch)
        broker = FMPPaperBroker()
        with patch("data.fmp_client.quote", return_value=[{"symbol": "SPY", "price": 100.0}]):
            result = asyncio.run(broker.submit_order(_intent(coid="le2", side=OrderSide.SELL)))
        assert result.status == OrderStatus.FILLED
        assert _qty(main_store, MOD_ID) == 0.0

    def test_main_broker_unchanged_while_dormant(self, main_store):
        from execution.fmp_paper_broker import FMPPaperBroker

        broker = FMPPaperBroker()
        with patch("data.fmp_client.quote", return_value=[{"symbol": "SPY", "price": 100.0}]):
            result = asyncio.run(broker.submit_order(_intent(coid="dm1")))
        assert result.status == OrderStatus.FILLED

    def test_sleeves_broker_fills_from_sleeves_cash(self, main_store, monkeypatch):
        _switch(monkeypatch)
        broker = psl.open_sleeves_broker()
        with patch("data.fmp_client.quote", return_value=[{"symbol": "SPY", "price": 100.0}]):
            result = asyncio.run(broker.submit_order(_intent(coid="sb1")))
        assert result.status == OrderStatus.FILLED
        assert _cash(broker.store) < SLEEVES_CASH
        assert _cash(main_store) == MAIN_CASH

    def test_apply_fill_switch_refusal_is_reported_with_its_real_reason(self, main_store, monkeypatch):
        # Review S4: the pre-quote check passes (e.g. a stale unlocked read)
        # but apply_fill refuses under the lock: the broker reports why.
        from execution.fmp_paper_broker import FMPPaperBroker

        _switch(monkeypatch)
        broker = FMPPaperBroker()
        monkeypatch.setattr(broker.store, "ledger_refusal_for_intent", lambda *a, **k: None)
        with patch("data.fmp_client.quote", return_value=[{"symbol": "SPY", "price": 100.0}]):
            result = asyncio.run(broker.submit_order(_intent(coid="rr1")))
        assert result.status == OrderStatus.REJECTED
        assert "sleeves ledger" in result.error_message
        assert "Insufficient" not in result.error_message
        assert broker.store.pop_refusal_reason("rr1") is None  # reported once
        assert _cash(main_store) == MAIN_CASH

    def test_funds_shortfall_keeps_the_generic_reason(self, main_store, monkeypatch):
        from execution.fmp_paper_broker import FMPPaperBroker

        broker = FMPPaperBroker()
        with patch("data.fmp_client.quote", return_value=[{"symbol": "SPY", "price": 100.0}]):
            result = asyncio.run(broker.submit_order(_intent(sid="main_pipeline", coid="rr2",
                                                             qty=1_000_000.0)))
        assert result.status == OrderStatus.REJECTED
        assert result.error_message == "Insufficient funds or inventory"

    def test_sleeves_broker_rejects_main_pipeline_with_its_real_reason(self):
        broker = psl.open_sleeves_broker()
        with patch("data.fmp_client.quote", return_value=[{"symbol": "SPY", "price": 100.0}]) as q:
            result = asyncio.run(broker.submit_order(_intent(sid="main_pipeline", coid="sb2")))
        assert result.status == OrderStatus.REJECTED
        assert "not a paper sleeve" in result.error_message
        q.assert_not_called()


# ---------------------------------------------------------------------------
# start-of-day equity, corporate actions, daemon, status, CLI
# ---------------------------------------------------------------------------

class TestStartOfDayEquity:
    def test_sleeves_value_has_its_own_file(self, tmp_path):
        now = datetime(2026, 12, 7, 15, tzinfo=timezone.utc)
        assert sod.record_if_new_session(990_000.0, now, output_dir=tmp_path) == 990_000.0
        assert sod.record_if_new_session(1_000_000.0, now, output_dir=tmp_path, ledger="sleeves") == 1_000_000.0
        assert sod.get(now, output_dir=tmp_path) == 990_000.0
        assert sod.get(now, output_dir=tmp_path, ledger="sleeves") == 1_000_000.0
        assert (tmp_path / "start_of_day_equity_sleeves.json").exists()


class TestCorporateActions:
    def _ctx(self):
        from tests.test_paper_corporate_actions import TestPipelineStep

        return TestPipelineStep()._ctx()

    def test_runs_on_the_sleeves_ledger_once_it_exists(self, monkeypatch):
        from execution.paper_corporate_actions import CorporateActionsReport
        from pipeline.production_steps import PaperCorporateActionsStep

        assert psl.ensure_sleeves_ledger()
        seen = []

        def fake(store, *, may_persist):
            seen.append(store.ledger)
            return CorporateActionsReport(ran=True, session_date="2026-12-07")

        monkeypatch.setattr("execution.paper_corporate_actions.run_paper_corporate_actions", fake)
        ctx = self._ctx()
        asyncio.run(PaperCorporateActionsStep().run(ctx))
        assert seen == ["main", "sleeves"]
        assert ctx.context_extras["paper_corporate_actions_sleeves"]["ran"] is True

    def test_never_creates_the_sleeves_ledger(self, monkeypatch):
        from execution.paper_corporate_actions import CorporateActionsReport
        from pipeline.production_steps import PaperCorporateActionsStep

        url, _ = psl.sleeves_ledger_url()
        path = db_config.sqlite_file_path(url)
        seen = []
        monkeypatch.setattr("execution.paper_corporate_actions.run_paper_corporate_actions",
                            lambda store, *, may_persist: seen.append(store.ledger)
                            or CorporateActionsReport(ran=True, session_date="x"))
        asyncio.run(PaperCorporateActionsStep().run(self._ctx()))
        assert seen == ["main"] and not os.path.exists(path)

    def test_one_fmp_fetch_per_symbol_across_ledgers(self, main_store, monkeypatch):
        """Main, sleeves and lab all hold SPY with an entry before the ex-date:
        one split fetch and one dividend fetch for the whole cycle, each ledger
        still applies its own dividend."""
        from pipeline.production_steps import PaperCorporateActionsStep

        when = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)
        lab = paper_lab_ledger.open_lab_store()
        sleeves = psl.open_sleeves_store()
        for store, sid in ((main_store, "main_pipeline"), (sleeves, MOD_ID), (lab, LAB_ID)):
            assert store.apply_fill(f"ca-{store.ledger}", "SPY", "buy", 10.0, 100.0, 0.0, strategy_id=sid)
            with session_scope(store.Session) as s:
                s.query(PaperPosition).update({"entry_ts": when.replace(tzinfo=None)})
            store.release()
        calls = {"split": 0, "dividend": 0}

        def splits(sym):
            calls["split"] += 1
            return []

        def dividends(sym):
            calls["dividend"] += 1
            return [{"date": "2026-11-20", "dividend": 1.5, "paymentDate": "2026-12-15"}]

        monkeypatch.setattr("execution.paper_corporate_actions._default_fetch_splits", splits)
        monkeypatch.setattr("execution.paper_corporate_actions._default_fetch_dividends", dividends)
        ctx = self._ctx()
        asyncio.run(PaperCorporateActionsStep().run(ctx))
        assert calls == {"split": 1, "dividend": 1}
        for key in ("paper_corporate_actions", "paper_corporate_actions_sleeves",
                    "paper_corporate_actions_lab"):
            divs = [d for d in ctx.context_extras[key]["dividends"] if d.get("status") == "applied"]
            assert len(divs) == 1, (key, ctx.context_extras[key])

    def test_memo_remembers_a_failure(self):
        from execution.paper_corporate_actions import FetchMemo

        n = {"c": 0}

        def boom(sym):
            n["c"] += 1
            raise RuntimeError("FMP 429")

        memo = FetchMemo(fetch_splits=boom)
        for _ in range(3):
            with pytest.raises(RuntimeError):
                memo.splits("spy")
        assert n["c"] == 1 and memo.calls["split"] == 1


class TestDaemonSeed:
    def test_seed_creates_the_ledger_once(self):
        from desktop.daemon_runtime import OrchestratorDaemon

        url, _ = psl.sleeves_ledger_url()
        path = db_config.sqlite_file_path(url)
        assert not os.path.exists(path)
        OrchestratorDaemon._ensure_paper_sleeves_ledger()
        assert os.path.exists(path)
        store = psl.open_sleeves_store()
        store.apply_fill("ds1", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=ARM_ID)
        OrchestratorDaemon._ensure_paper_sleeves_ledger()
        assert _cash(psl.open_sleeves_store()) == pytest.approx(SLEEVES_CASH - 100.0)

    def test_seed_never_raises_when_disabled(self, monkeypatch):
        from desktop.daemon_runtime import OrchestratorDaemon

        monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", False)
        OrchestratorDaemon._ensure_paper_sleeves_ledger()

    def test_daemon_start_calls_it(self):
        import inspect as _inspect

        from desktop import daemon_runtime

        src = _inspect.getsource(daemon_runtime.OrchestratorDaemon.start)
        assert "self._ensure_paper_sleeves_ledger()" in src


class TestStatusAndCash:
    def test_status_is_database_only(self, main_store, monkeypatch):
        main_store.apply_fill("st1", "SPY", "buy", 2.0, 100.0, 0.0, strategy_id=MOD_ID)
        main_store.apply_fill("st2", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id="main_pipeline")
        assert psl.ensure_sleeves_ledger()
        _switch(monkeypatch)
        t = datetime(2026, 12, 7, 14, 31, tzinfo=timezone.utc)
        psl.mark_switched(t, actor="t")
        with patch("data.paper_account_store._fetch_stock_prices", side_effect=AssertionError("priced")):
            st = psl.sleeves_status()
        assert st["available"] and st["switch_date"] == PAST and st["entries_moved"] is True
        assert st["switch_marker"]["switched_at_utc"] == t.isoformat()
        assert st["legacy_sleeve_positions_on_main"] == {
            "module": {"positions": 1, "gross_at_cost": 200.0, "unmeasured": 0}}
        assert st["sleeves_ledger"]["created"] is True
        assert st["sleeves_ledger"]["cash"] == SLEEVES_CASH
        assert st["errors"] == []

    def test_set_starting_cash_before_trading_then_refused(self, sleeves_store, main_store):
        r = psl.set_starting_cash(900_000, actor="op", reason="sizing")
        assert r["ok"] and r["old_cash"] == SLEEVES_CASH and r["new_cash"] == 900_000.0
        assert psl.cash_changes()[0]["actor"] == "op"
        assert sleeves_store.apply_fill("sc1", "SPY", "buy", 1.0, 100.0, 0.0, strategy_id=FWD_ID)
        r = psl.set_starting_cash(800_000, actor="op", reason="again")
        assert not r["ok"] and "already traded" in r["reason"]
        assert _cash(sleeves_store) == pytest.approx(899_900.0)
        assert _cash(main_store) == MAIN_CASH

    @pytest.mark.parametrize("value,actor,reason", [(0, "a", "r"), (float("nan"), "a", "r"),
                                                    ("x", "a", "r"), (5, "", "r"), (5, "a", "")])
    def test_set_starting_cash_refuses_bad_input(self, sleeves_store, value, actor, reason):
        assert not psl.set_starting_cash(value, actor=actor, reason=reason)["ok"]
        assert _cash(sleeves_store) == SLEEVES_CASH

    def test_status_without_a_readable_main_db_says_unknown(self, sleeves_store):
        st = psl.sleeves_status()  # no main store built in this test: no main DB file
        assert st["entries_moved"] is None and st["switch_marker"] is None
        assert st["errors"] and st["errors"][0].startswith("main database")

    def test_cli(self, sleeves_store, main_store, capsys):
        import json

        from scripts import paper_sleeves_ledger as cli

        assert cli.main(["--set-starting-cash", "950000", "--reason", "test", "--actor", "t"]) == 0
        capsys.readouterr()
        assert cli.main(["--status"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ledger"] == "sleeves" and out["switch_date"] is None
        assert out["entries_moved"] is False and out["switch_marker"] is None
        assert out["sleeves_ledger"]["cash"] == 950_000.0
        assert out["cash_changes"][0]["new_cash"] == 950_000.0



# ---------------------------------------------------------------------------
# PR 3: the Pilots API's ``?ledger=sleeves`` (pilots/paper_broker.py)
# ---------------------------------------------------------------------------

_READ = "sleeves-read-tok"


@pytest.fixture
def api(monkeypatch):
    from fastapi.testclient import TestClient

    from api import pilots_api
    from data.paper_account_store import reset_shared_readonly_engines

    monkeypatch.setattr(settings, "STATE_API_TOKEN", _READ)
    reset_shared_readonly_engines()
    client = TestClient(pilots_api.app, client=("127.0.0.1", 54126))
    yield lambda path: client.get(path, headers={"Authorization": f"Bearer {_READ}"})
    reset_shared_readonly_engines()


class TestApiSleevesLedger:
    def test_main_account_shape_is_unchanged(self, api, main_store, sleeves_store):
        body = api("/pilots/paper-broker/account").json()
        assert set(body) == {"equity", "cash", "buying_power", "unpriced_symbols", "error"}
        assert body["cash"] == MAIN_CASH

    def test_sleeves_account(self, api, main_store, sleeves_store):
        body = api("/pilots/paper-broker/account?ledger=sleeves").json()
        assert body["error"] is None
        assert body["cash"] == SLEEVES_CASH and body["equity"] == SLEEVES_CASH
        assert body["ledger"] == "sleeves"
        assert body["configured_starting_cash"] == SLEEVES_CASH
        # Switch date unset (dormant): nothing moved, no marker instant.
        assert body["switch_date"] is None and body["entries_moved"] is False
        assert body["switched_at_utc"] is None

    def test_switch_marker_is_shown(self, api, main_store, sleeves_store, monkeypatch):
        _switch(monkeypatch)
        t = datetime(2026, 12, 7, 14, 31, tzinfo=timezone.utc)
        psl.mark_switched(t, actor="t")
        body = api("/pilots/paper-broker/account?ledger=sleeves").json()
        assert body["switch_date"] == PAST and body["entries_moved"] is True
        assert body["switched_at_utc"] == t.isoformat()

    def test_not_created_yet_is_honest(self, api):
        body = api("/pilots/paper-broker/account?ledger=sleeves").json()
        assert body["equity"] is None and body["cash"] is None
        assert "not created yet" in body["error"]
        assert body["ledger"] == "sleeves"
        assert body["configured_starting_cash"] == SLEEVES_CASH  # configuration, not equity
        for route in ("positions", "orders", "closed-trades"):
            resp = api(f"/pilots/paper-broker/{route}?ledger=sleeves")
            assert resp.status_code == 503 and "not created yet" in resp.json()["detail"]

    def test_disabled_is_honest(self, api, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", False)
        body = api("/pilots/paper-broker/account?ledger=sleeves").json()
        assert body["cash"] is None and "disabled" in body["error"]
        for route in ("positions", "orders", "closed-trades"):
            resp = api(f"/pilots/paper-broker/{route}?ledger=sleeves")
            assert resp.status_code == 503 and "disabled" in resp.json()["detail"]

    def test_sleeves_lists_only_sleeves_rows(self, api, main_store, sleeves_store):
        sleeves_store.apply_fill("sv1", "AAPL", "buy", 1.0, 100.0, 0.0, strategy_id=MOD_ID)
        main_store.apply_fill("mn1", "MSFT", "buy", 1.0, 100.0, 0.0, strategy_id="main_pipeline")
        with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
            sl = api("/pilots/paper-broker/positions?ledger=sleeves").json()
            main = api("/pilots/paper-broker/positions").json()
        assert [(p["strategy_id"], p["symbol"]) for p in sl] == [(MOD_ID, "AAPL")]
        assert [p["strategy_id"] for p in main] == ["main_pipeline"]
        orders = api("/pilots/paper-broker/orders?ledger=sleeves").json()
        assert {o.get("strategy_id") for o in orders} == {MOD_ID}

    def test_closed_trades_on_sleeves(self, api, sleeves_store):
        sleeves_store.apply_fill("ct1", "SPY", "buy", 2.0, 100.0, 0.0, strategy_id=FWD_ID)
        sleeves_store.apply_fill("ct2", "SPY", "sell", 2.0, 101.0, 0.0, strategy_id=FWD_ID)
        rows = api("/pilots/paper-broker/closed-trades?ledger=sleeves").json()
        assert [(r["strategy_id"], r["symbol"]) for r in rows] == [(FWD_ID, "SPY")]
        assert api("/pilots/paper-broker/closed-trades").json() == []  # nothing on main

    @pytest.mark.parametrize("route", ["account", "positions", "orders", "closed-trades"])
    def test_unknown_ledger_is_still_422(self, api, route):
        assert api(f"/pilots/paper-broker/{route}?ledger=main+sleeves").status_code == 422


def test_settings_defaults():
    from settings import Settings

    f = Settings.model_fields
    assert f["PAPER_SLEEVES_LEDGER_ENABLED"].default is True
    assert f["PAPER_SLEEVES_STARTING_CASH"].default == 1_000_000.0
    assert f["PAPER_SLEEVES_DATABASE_URL"].default is None
    assert f["PAPER_SLEEVES_LEDGER_SWITCH_DATE"].default == "2026-12-07"


def test_keysets():
    import settings_keysets as ks
    from shared import env_io

    assert {"PAPER_SLEEVES_LEDGER_ENABLED", "PAPER_SLEEVES_STARTING_CASH"} <= set(env_io.ALLOWED_KEYS)
    assert "PAPER_SLEEVES_DATABASE_URL" in env_io.SECRET_KEYS
    assert {"PAPER_SLEEVES_DATABASE_URL", "PAPER_SLEEVES_LEDGER_SWITCH_DATE"} <= ks.BOOTSTRAP_KEYS
    assert "PAPER_SLEEVES_LEDGER_SWITCH_DATE" not in env_io.ALLOWED_KEYS
