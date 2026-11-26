"""Tests for pilots/paper_corporate_actions_view.py and
GET /pilots/paper-broker/corporate-actions (C-2).

Every database is a temp SQLite file; ``pilots.paper_broker._read_store`` is
pointed at it, so the real paper DB is never touched.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from data.paper_account_store import (
    PaperAccountStore,
    PaperCorporateAction,
    PaperCorporateActionEffect,
    session_scope,
)
from pilots import paper_corporate_actions_view as view
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))
APPLIED = datetime(2026, 11, 10, 14, 30)


@pytest.fixture
def _open_read_tier(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)


@pytest.fixture
def db(monkeypatch):
    url = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="ca_view_"), "paper.db")
    writable = PaperAccountStore(db_url=url)
    monkeypatch.setattr("pilots.paper_broker._read_store",
                        lambda ledger="main": PaperAccountStore(db_url=url, readonly=True))
    return writable


def _seed(store):
    with session_scope(store.Session) as s:
        s.add(PaperCorporateAction(
            symbol="AAPL", ex_date="2026-11-10", action_type="dividend", amount_per_share=0.26,
            pay_date="2026-11-14", pay_date_source="fmp_payment_date", source="fmp",
            applied_at=APPLIED, positions_applied=2, positions_skipped=0, shadow_legs_adjusted=0,
            detail_json=json.dumps({"note": "x"})))
        s.add(PaperCorporateActionEffect(
            symbol="AAPL", ex_date="2026-11-10", action_type="dividend", strategy_id="main_pipeline",
            pilot_id="p1", experiment_arm=None, status="accrued", reason=None, qty_before=10.0,
            qty_after=10.0, eligible_qty=10.0, amount=2.6, pay_date="2026-11-14", created_at=APPLIED))
        s.add(PaperCorporateActionEffect(
            symbol="XYZ", ex_date="2026-11-09", action_type="split", strategy_id="main_pipeline",
            status="skipped", reason="split_type_blank", created_at=APPLIED))


def test_shape_and_passthrough(db):
    _seed(db)
    out = view.get_corporate_actions_view()
    assert out["available"] is True and out["reason"] is None
    (a,) = out["actions"]
    assert a["symbol"] == "AAPL" and a["amount_per_share"] == 0.26
    assert a["ratio"] is None and a["numerator"] is None and a["denominator"] is None
    assert a["pay_date_source"] == "fmp_payment_date" and a["source"] == "fmp"
    assert a["shadow_legs_adjusted"] == 0
    assert a["detail_json"] == {"note": "x"}
    assert a["applied_at"] == APPLIED.isoformat()
    (e,) = a["effects"]
    assert e["strategy_id"] == "main_pipeline" and e["status"] == "accrued" and e["amount"] == 2.6
    assert e["reason"] is None and e["pilot_id"] == "p1" and e["experiment_arm"] is None
    assert e["created_at"] == APPLIED.isoformat() and e["avg_before"] is None
    assert out["attention"] == [{"symbol": "XYZ", "ex_date": "2026-11-09", "action_type": "split",
                                 "strategy_id": "main_pipeline", "status": "skipped",
                                 "reason": "split_type_blank"}]


def test_missing_table_is_unavailable_not_empty(db):
    PaperCorporateAction.__table__.drop(db.engine)
    out = view.get_corporate_actions_view()
    assert out == {"available": False, "reason": "No corporate actions recorded yet (table not created).",
                   "actions": [], "attention": []}


def test_existing_empty_table_is_available(db):
    out = view.get_corporate_actions_view()
    assert out == {"available": True, "reason": None, "actions": [], "attention": []}


def test_limit_is_applied(db):
    with session_scope(db.Session) as s:
        for i in range(5):
            s.add(PaperCorporateAction(symbol=f"S{i}", ex_date="2026-11-10", action_type="dividend",
                                       applied_at=APPLIED, positions_applied=0, positions_skipped=0,
                                       shadow_legs_adjusted=0))
    assert len(view.get_corporate_actions_view(limit=3)["actions"]) == 3


def test_non_finite_floats_become_null(db):
    with session_scope(db.Session) as s:
        s.add(PaperCorporateAction(symbol="NAN", ex_date="2026-11-10", action_type="dividend",
                                   amount_per_share=float("nan"), applied_at=APPLIED,
                                   positions_applied=0, positions_skipped=0, shadow_legs_adjusted=0))
    assert view.get_corporate_actions_view()["actions"][0]["amount_per_share"] is None


def test_unparseable_detail_json_is_kept_as_text(db):
    with session_scope(db.Session) as s:
        s.add(PaperCorporateAction(symbol="BAD", ex_date="2026-11-10", action_type="split",
                                   applied_at=APPLIED, positions_applied=0, positions_skipped=0,
                                   shadow_legs_adjusted=0, detail_json="{not json"))
    assert view.get_corporate_actions_view()["actions"][0]["detail_json"] == "{not json"


def test_store_open_failure_is_unavailable(monkeypatch):
    def _boom(ledger="main"):
        raise RuntimeError("db down")

    monkeypatch.setattr("pilots.paper_broker._read_store", _boom)
    out = view.get_corporate_actions_view()
    assert out["available"] is False and "RuntimeError" in out["reason"]
    assert out["actions"] == [] and out["attention"] == []


def test_store_read_failure_is_unavailable(db, monkeypatch):
    monkeypatch.setattr(PaperAccountStore, "get_corporate_actions",
                        lambda self, limit=100: (_ for _ in ()).throw(RuntimeError("read broke")))
    out = view.get_corporate_actions_view()
    assert out["available"] is False and "read broke" in out["reason"]


def test_route_200_shape(_open_read_tier, db):
    _seed(db)
    resp = client.get("/pilots/paper-broker/corporate-actions?limit=100")
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is True and body["actions"][0]["symbol"] == "AAPL"


def test_route_missing_table(_open_read_tier, db):
    PaperCorporateAction.__table__.drop(db.engine)
    body = client.get("/pilots/paper-broker/corporate-actions").json()
    assert body["available"] is False and "not created" in body["reason"]


def test_route_never_500_when_helper_raises(_open_read_tier, monkeypatch):
    monkeypatch.setattr(view, "get_corporate_actions_view",
                        mock.Mock(side_effect=RuntimeError("module broke")))
    resp = client.get("/pilots/paper-broker/corporate-actions")
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is False and "module broke" in body["reason"]
    assert body["actions"] == [] and body["attention"] == []


def test_route_rejects_out_of_range_limit(_open_read_tier):
    assert client.get("/pilots/paper-broker/corporate-actions?limit=0").status_code == 422


def test_route_401_on_wrong_read_token():
    with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
        resp = client.get("/pilots/paper-broker/corporate-actions",
                          headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 401


def test_enrich_uses_one_query_per_table_not_per_action(db):
    from sqlalchemy import event

    _seed(db)
    with session_scope(db.Session) as s:
        for i in range(6):
            s.add(PaperCorporateAction(
                symbol=f"T{i}", ex_date="2026-11-08", action_type="dividend", amount_per_share=0.1,
                applied_at=APPLIED, positions_applied=1, positions_skipped=0, shadow_legs_adjusted=0,
                detail_json=json.dumps({"i": i})))
            s.add(PaperCorporateActionEffect(
                symbol=f"T{i}", ex_date="2026-11-08", action_type="dividend", strategy_id="main_pipeline",
                pilot_id=f"p{i}", status="accrued", amount=1.0, created_at=APPLIED))
    stmts = []
    store = PaperAccountStore(db_url=str(db.engine.url), readonly=True)
    event.listen(store.engine, "before_cursor_execute",
                 lambda conn, cur, stmt, params, ctx, many: stmts.append(stmt))
    actions = store.get_corporate_actions(100)
    actions = [dict(a, effects=[dict(e) for e in a.get("effects", [])]) for a in actions]
    stmts.clear()
    view._enrich(store, actions)
    selects = [s for s in stmts if "paper_corporate_action" in s.lower()]
    assert len(actions) == 7 and len(selects) == 2, selects
    by_sym = {a["symbol"]: a for a in actions}
    assert by_sym["T3"]["detail_json"] == {"i": 3}
    assert by_sym["T3"]["effects"][0]["pilot_id"] == "p3"
    assert by_sym["AAPL"]["detail_json"] == {"note": "x"}
    assert by_sym["AAPL"]["effects"][0]["pilot_id"] == "p1"


def test_enrich_key_matching_is_exact_not_cross_product(db):
    """A key sharing a symbol or ex_date with another key must not borrow its row."""
    with session_scope(db.Session) as s:
        s.add(PaperCorporateAction(
            symbol="AAA", ex_date="2026-11-01", action_type="dividend", amount_per_share=0.1,
            applied_at=APPLIED, positions_applied=1, positions_skipped=0, shadow_legs_adjusted=0,
            detail_json=json.dumps({"k": "AAA-dividend"})))
        s.add(PaperCorporateAction(
            symbol="BBB", ex_date="2026-11-02", action_type="split", numerator=2.0, denominator=1.0,
            ratio=2.0, applied_at=APPLIED, positions_applied=1, positions_skipped=0,
            shadow_legs_adjusted=0, detail_json=json.dumps({"k": "BBB-split"})))
    actions = [
        {"symbol": "AAA", "ex_date": "2026-11-01", "action_type": "dividend", "effects": []},
        {"symbol": "BBB", "ex_date": "2026-11-02", "action_type": "split", "effects": []},
        {"symbol": "AAA", "ex_date": "2026-11-02", "action_type": "split", "effects": []},  # no such row
    ]
    view._enrich(db, actions)
    assert [a["detail_json"] for a in actions] == [{"k": "AAA-dividend"}, {"k": "BBB-split"}, None]
