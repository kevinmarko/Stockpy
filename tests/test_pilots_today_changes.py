"""Tests for pilots/today_changes.py and GET /today/changes (C-3).

Temp SQLite for the paper ledger (``pilots.paper_broker._read_store`` is
redirected), ``settings.OUTPUT_DIR`` for the snapshot, patched helpers for the
rule-study and agentic sources. Nothing touches the real DB.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from data.paper_account_store import (
    PaperAccountStore,
    PaperCorporateAction,
    PaperCorporateActionEffect,
    PaperOrder,
    session_scope,
)
from pilots import today_changes as tc
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))
NOW = datetime(2026, 11, 26, 20, 0, tzinfo=timezone.utc)
RECENT = NOW - timedelta(hours=2)
OLD = NOW - timedelta(days=3)


def _naive(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None)


@pytest.fixture
def _open_read_tier(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)


@pytest.fixture
def db(monkeypatch):
    url = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="today_chg_"), "paper.db")
    writable = PaperAccountStore(db_url=url)
    monkeypatch.setattr("pilots.paper_broker._read_store",
                        lambda ledger="main": PaperAccountStore(db_url=url, readonly=True))
    return writable


@pytest.fixture
def out_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path, raising=False)
    return tmp_path


@pytest.fixture(autouse=True)
def _quiet_other_sources(monkeypatch):
    """Default the two helper-backed sources to empty so each test isolates one."""
    monkeypatch.setattr("pilots.rule_study_lab.compute_promotions",
                        lambda limit=100: {"rows": [], "error": None})
    monkeypatch.setattr("shared.agentic_approvals.build_approvals_view",
                        lambda *a, **k: {"last_cycle": None, "burnin": None})


def _seed_ca(store):
    with session_scope(store.Session) as s:
        s.add(PaperCorporateAction(
            symbol="AAPL", ex_date="2026-11-26", action_type="dividend", amount_per_share=0.26,
            applied_at=_naive(RECENT), positions_applied=2, positions_skipped=0, shadow_legs_adjusted=0))
        s.add(PaperCorporateAction(
            symbol="OLD", ex_date="2026-11-20", action_type="split", numerator=2.0, denominator=1.0,
            ratio=2.0, applied_at=_naive(OLD), positions_applied=1, positions_skipped=0,
            shadow_legs_adjusted=0))
        s.add(PaperCorporateActionEffect(
            symbol="AAPL", ex_date="2026-11-26", action_type="dividend", strategy_id="main_pipeline",
            status="accrued", amount=2.6, created_at=_naive(RECENT)))
        # attention rows: one matching an applied action (has a ts), one with no action row
        s.add(PaperCorporateActionEffect(
            symbol="OLD", ex_date="2026-11-20", action_type="split", strategy_id="main_pipeline",
            status="skipped", reason="closed_trades_unmatched", created_at=_naive(OLD)))
        s.add(PaperCorporateActionEffect(
            symbol="XYZ", ex_date="2026-11-25", action_type="split", strategy_id="main_pipeline",
            status="skipped", reason="split_type_blank", created_at=_naive(RECENT)))


def _order(store, coid, status, ts, strategy="module/momentum", filled=40.0):
    with session_scope(store.Session) as s:
        s.add(PaperOrder(client_order_id=coid, symbol="NVDA", side="sell", qty=100.0, filled_qty=filled,
                         status=status, strategy_id=strategy, timestamp=_naive(ts)))


def _snapshot(out_dir: Path, payload) -> None:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    (out_dir / "state_snapshot.json").write_text(text, encoding="utf-8")


# --- since handling --------------------------------------------------------

def test_since_default_is_24h_and_no_notes():
    out = tc.get_today_changes(now=NOW)
    assert out["since"] == (NOW - timedelta(hours=24)).isoformat() and out["notes"] == []


def test_since_clamped_to_seven_days():
    out = tc.get_today_changes(since=(NOW - timedelta(days=30)).isoformat(), now=NOW)
    assert out["since"] == (NOW - timedelta(days=7)).isoformat()
    assert any("clamped" in n for n in out["notes"])


def test_bad_since_uses_default_and_says_so():
    out = tc.get_today_changes(since="yesterday-ish", now=NOW)
    assert out["since"] == (NOW - timedelta(hours=24)).isoformat()
    assert len(out["notes"]) == 1 and "default" in out["notes"][0]


def test_since_accepts_z_suffix_and_naive():
    s = (NOW - timedelta(hours=5))
    assert tc.get_today_changes(since=s.strftime("%Y-%m-%dT%H:%M:%SZ"), now=NOW)["since"] == s.isoformat()
    assert tc.get_today_changes(since=s.strftime("%Y-%m-%dT%H:%M:%S"), now=NOW)["since"] == s.isoformat()


# --- corporate actions -----------------------------------------------------

def test_corporate_actions_applied_and_attention(db, out_dir):
    _seed_ca(db)
    out = tc.get_today_changes(now=NOW, limit=200)
    assert out["sources"]["corporate_actions"] == {"ok": True, "reason": None, "count": 3}
    by_kind = {}
    for e in out["events"]:
        by_kind.setdefault(e["kind"], []).append(e)
    (applied,) = by_kind["corporate_action"]  # OLD (3 days ago) is before since
    assert applied["symbol"] == "AAPL" and applied["severity"] == "info" and applied["standing"] is False
    assert applied["ts"] == RECENT.isoformat() and applied["link"] == "/paper-broker?view=corporate-actions"
    att = {e["symbol"]: e for e in by_kind["corporate_action_attention"]}
    assert set(att) == {"OLD", "XYZ"}
    assert att["XYZ"]["ts"] is None and att["XYZ"]["standing"] is True
    assert att["XYZ"]["detail"] == "split_type_blank — left unapplied"
    assert att["XYZ"]["title"] == "XYZ split flagged for review"
    assert att["OLD"]["ts"] == OLD.isoformat() and att["OLD"]["standing"] is True  # current state, not news
    assert out["needs_attention_count"] == 2


def test_corporate_actions_missing_table_is_not_ok_but_others_survive(db, out_dir):
    PaperCorporateAction.__table__.drop(db.engine)
    _order(db, "o1", "partially_filled", RECENT)
    out = tc.get_today_changes(now=NOW)
    src = out["sources"]["corporate_actions"]
    assert src["ok"] is False and "not created" in src["reason"] and src["count"] is None
    assert out["sources"]["partial_fills"]["ok"] is True
    assert [e["kind"] for e in out["events"]] == ["partial_fill"]


# --- partial fills ---------------------------------------------------------

def test_partial_fills_all_strategies_since_filter(db, out_dir):
    _order(db, "p-new-sleeve", "partially_filled", RECENT, strategy="module/momentum")
    _order(db, "p-new-main", "PARTIALLY_FILLED", RECENT - timedelta(minutes=5), strategy="main_pipeline")
    _order(db, "p-old", "partially_filled", OLD)
    _order(db, "filled", "filled", RECENT, filled=100.0)
    out = tc.get_today_changes(now=NOW)
    pf = [e for e in out["events"] if e["kind"] == "partial_fill"]
    assert out["sources"]["partial_fills"] == {"ok": True, "reason": None, "count": 2}
    assert [e["strategy_id"] for e in pf] == ["module/momentum", "main_pipeline"]  # newest first
    assert pf[0]["symbol"] == "NVDA" and pf[0]["severity"] == "info" and pf[0]["standing"] is False
    assert "40 of 100 shares" in pf[0]["detail"]


def test_partial_fills_missing_table_reported(db, out_dir):
    PaperOrder.__table__.drop(db.engine)
    src = tc.get_today_changes(now=NOW)["sources"]["partial_fills"]
    assert src["ok"] is False and "paper_orders" in src["reason"]


# --- stuck exits -----------------------------------------------------------

_STUCK = {"symbol": "TSLA", "reject_count": 3, "quote_age_seconds": 412.5, "reason": "stale_quote",
          "kind": "stale", "first_rejected_at": "2026-11-26T14:00:00+00:00",
          "last_rejected_at": "2026-11-26T19:30:00+00:00"}


def test_stuck_exits_from_snapshot(db, out_dir):
    _snapshot(out_dir, {"paper_stuck_exits": [_STUCK, dict(_STUCK, symbol="AMD", quote_age_seconds=None,
                                                          last_rejected_at=None)]})
    out = tc.get_today_changes(now=NOW)
    assert out["sources"]["stuck_exits"] == {"ok": True, "reason": None, "count": 2}
    ev = {e["symbol"]: e for e in out["events"] if e["kind"] == "stuck_exit"}
    assert ev["TSLA"]["standing"] is True and "as of the last snapshot" in ev["TSLA"]["detail"]
    assert "this session" not in ev["TSLA"]["detail"]
    assert ev["TSLA"]["severity"] == "attention" and ev["TSLA"]["ts"] == "2026-11-26T19:30:00+00:00"
    assert ev["TSLA"]["strategy_id"] == "main_pipeline" and "412.5s" in ev["TSLA"]["detail"]
    assert ev["AMD"]["ts"] is None and ev["AMD"]["standing"] is True
    assert "quote age unknown" in ev["AMD"]["detail"]
    assert out["needs_attention_count"] == 2


def test_stuck_exits_empty_list_is_ok_zero(db, out_dir):
    _snapshot(out_dir, {"paper_stuck_exits": []})
    assert tc.get_today_changes(now=NOW)["sources"]["stuck_exits"] == {"ok": True, "reason": None, "count": 0}


@pytest.mark.parametrize("payload,needle", [
    (None, "not found"),
    ("{corrupt", "unreadable"),
    ("[1, 2]", "not a JSON object"),
    ({"timestamp": "x"}, "no paper_stuck_exits"),
    ({"paper_stuck_exits": None}, "no paper_stuck_exits"),
    ({"paper_stuck_exits": "nope"}, "not a list"),
])
def test_stuck_exits_bad_snapshot_degrades_alone(db, out_dir, payload, needle):
    if payload is not None:
        _snapshot(out_dir, payload)
    _order(db, "o1", "partially_filled", RECENT)
    out = tc.get_today_changes(now=NOW)
    src = out["sources"]["stuck_exits"]
    assert src["ok"] is False and needle in src["reason"] and src["count"] is None
    assert out["sources"]["partial_fills"]["count"] == 1


# --- rule adoptions --------------------------------------------------------

def test_rule_adoptions_and_rollbacks(db, out_dir, monkeypatch):
    rows = [
        {"study_id": "S3", "arm": "cap5", "key": "MAX_X", "value_before": 1, "value_after": 2,
         "status": "applied", "reason": "won", "status_since": RECENT.isoformat()},
        {"study_id": "S1", "arm": "a", "key": "K", "value_before": 2, "value_after": 1,
         "status": "rolled_back", "reason": None, "status_since": (RECENT - timedelta(hours=1)).isoformat()},
        {"study_id": "S2", "arm": "b", "key": "K", "status": "applied", "status_since": OLD.isoformat()},
        {"study_id": "S2", "arm": "c", "key": "K", "status": "pending", "status_since": RECENT.isoformat()},
        {"study_id": "S2", "arm": "d", "key": "K", "status": "applied", "status_since": None},
    ]
    monkeypatch.setattr("pilots.rule_study_lab.compute_promotions",
                        lambda limit=100: {"rows": rows, "error": None})
    out = tc.get_today_changes(now=NOW)
    assert out["sources"]["rule_adoptions"] == {"ok": True, "reason": None, "count": 2}
    kinds = [e["kind"] for e in out["events"]]
    assert kinds == ["rule_adoption", "rule_rollback"]
    assert out["events"][0]["title"] == "S3 cap5 adopted" and out["events"][1]["title"] == "S1 a rolled back"
    assert all(e["severity"] == "info" for e in out["events"])


def test_rule_adoptions_unreadable_store_is_not_ok(db, out_dir, monkeypatch):
    monkeypatch.setattr("pilots.rule_study_lab.compute_promotions",
                        lambda limit=100: {"rows": [], "error": "promotion audit unreadable: X"})
    src = tc.get_today_changes(now=NOW)["sources"]["rule_adoptions"]
    assert src["ok"] is False and "unreadable" in src["reason"]


# --- agentic ---------------------------------------------------------------

def test_agentic_cycle_and_burnin(db, out_dir, monkeypatch):
    view = {"last_cycle": {"status": "completed", "finished_at": RECENT.isoformat(), "failed_stage": None,
                           "reason": None},
            "burnin": {"unmet": ["review_days"], "safety_failures": ["order_without_preflight"]}}
    monkeypatch.setattr("shared.agentic_approvals.build_approvals_view", lambda *a, **k: view)
    out = tc.get_today_changes(now=NOW)
    ev = {e["kind"]: e for e in out["events"]}
    assert ev["agentic_cycle"]["severity"] == "info" and ev["agentic_cycle"]["ts"] == RECENT.isoformat()
    assert ev["agentic_review"]["severity"] == "attention" and ev["agentic_review"]["standing"] is True
    assert "order_without_preflight" in ev["agentic_review"]["detail"]
    assert out["sources"]["agentic"]["count"] == 2


def test_agentic_old_cycle_and_clean_burnin_yield_nothing(db, out_dir, monkeypatch):
    view = {"last_cycle": {"status": "completed", "finished_at": OLD.isoformat()},
            "burnin": {"unmet": [], "safety_failures": []}}
    monkeypatch.setattr("shared.agentic_approvals.build_approvals_view", lambda *a, **k: view)
    out = tc.get_today_changes(now=NOW)
    assert out["events"] == [] and out["sources"]["agentic"] == {"ok": True, "reason": None, "count": 0}


def test_agentic_nothing_recorded_says_why(db, out_dir):
    src = tc.get_today_changes(now=NOW)["sources"]["agentic"]
    assert src["ok"] is True and src["count"] == 0 and "no agentic" in src["reason"]


# --- graduated degrade, ordering, limit ------------------------------------

def test_every_source_failing_independently_still_returns_the_rest(db, out_dir, monkeypatch):
    _seed_ca(db)
    _order(db, "o1", "partially_filled", RECENT)
    _snapshot(out_dir, {"paper_stuck_exits": [_STUCK]})
    for target in ("_src_corporate_actions", "_src_partial_fills", "_src_stuck_exits",
                   "_src_rule_adoptions", "_src_agentic"):
        name = {"_src_corporate_actions": "corporate_actions", "_src_partial_fills": "partial_fills",
                "_src_stuck_exits": "stuck_exits", "_src_rule_adoptions": "rule_adoptions",
                "_src_agentic": "agentic"}[target]
        with monkeypatch.context() as m:
            m.setattr(tc, "_SOURCES", tuple(
                (n, (lambda since: (_ for _ in ()).throw(RuntimeError("boom"))) if n == name else fn)
                for n, fn in tc._SOURCES))
            out = tc.get_today_changes(now=NOW)
        assert out["sources"][name]["ok"] is False and "boom" in out["sources"][name]["reason"]
        others = [n for n in out["sources"] if n != name]
        assert all(out["sources"][n]["ok"] for n in others)
        assert out["events"], f"events blanked when {name} failed"


def test_sorting_newest_first_null_ts_last_and_limit(db, out_dir):
    _seed_ca(db)
    _order(db, "o1", "partially_filled", RECENT - timedelta(minutes=30))
    _snapshot(out_dir, {"paper_stuck_exits": [dict(_STUCK, last_rejected_at=(NOW - timedelta(minutes=1)).isoformat())]})
    out = tc.get_today_changes(now=NOW, limit=200)
    ts = [e["ts"] for e in out["events"]]
    non_null = [t for t in ts if t is not None]
    assert non_null == sorted(non_null, reverse=True)
    first_null = ts.index(None)
    assert all(t is None for t in ts[first_null:]) and all(t is not None for t in ts[:first_null])
    # every attention row is current state; every info row is news
    assert all(e["standing"] is (e["severity"] == "attention") for e in out["events"])
    assert out["truncated_info"] == 0


def test_limit_never_truncates_attention_events(db, out_dir):
    _seed_ca(db)
    for i in range(5):
        _order(db, f"o{i}", "partially_filled", RECENT - timedelta(minutes=i))
    _snapshot(out_dir, {"paper_stuck_exits": [dict(_STUCK, last_rejected_at=(NOW - timedelta(days=1)).isoformat())]})
    full = tc.get_today_changes(now=NOW, limit=200)
    n_att = full["needs_attention_count"]
    n_info = sum(1 for e in full["events"] if e["severity"] == "info")
    assert n_att >= 3 and n_info >= 6 and full["truncated_info"] == 0
    limited = tc.get_today_changes(now=NOW, limit=2)
    att = [e for e in limited["events"] if e["severity"] == "attention"]
    info = [e for e in limited["events"] if e["severity"] == "info"]
    assert len(att) == n_att and len(info) == 2
    assert limited["truncated_info"] == n_info - 2
    assert limited["needs_attention_count"] == n_att
    # the kept info events are the newest ones, and overall order is preserved
    assert info == [e for e in full["events"] if e["severity"] == "info"][:2]
    assert limited["events"] == [e for e in full["events"] if e in att or e in info]


def test_event_fields_exact(db, out_dir):
    _order(db, "o1", "partially_filled", RECENT)
    (e,) = tc.get_today_changes(now=NOW)["events"]
    assert set(e) == {"ts", "kind", "severity", "standing", "title", "detail", "symbol",
                      "strategy_id", "link"}


def test_payload_top_level_keys(db, out_dir):
    out = tc.get_today_changes(now=NOW)
    assert set(out) == {"generated_at", "since", "needs_attention_count", "attention_complete", "truncated_info",
                       "events", "sources", "notes"}
    assert set(out["sources"]) == {"corporate_actions", "partial_fills", "stuck_exits",
                                   "rule_adoptions", "agentic"}


# --- route -----------------------------------------------------------------

def test_route_200_with_real_sources(_open_read_tier, db, out_dir):
    _seed_ca(db)
    _snapshot(out_dir, "{corrupt")  # a corrupt snapshot must not 500
    resp = client.get("/today/changes?limit=50")
    assert resp.status_code == 200
    body = resp.json()
    assert body["sources"]["stuck_exits"]["ok"] is False
    assert body["sources"]["corporate_actions"]["ok"] is True
    assert body["needs_attention_count"] >= 1 and isinstance(body["notes"], list)


def test_route_bad_since_is_200_with_note(_open_read_tier, db, out_dir):
    resp = client.get("/today/changes?since=garbage")
    assert resp.status_code == 200 and len(resp.json()["notes"]) == 1


def test_route_limit_validated(_open_read_tier):
    assert client.get("/today/changes?limit=0").status_code == 422
    assert client.get("/today/changes?limit=201").status_code == 422


def test_route_never_500_when_helper_raises(_open_read_tier, monkeypatch):
    monkeypatch.setattr(tc, "get_today_changes", mock.Mock(side_effect=RuntimeError("module broke")))
    resp = client.get("/today/changes")
    assert resp.status_code == 200
    body = resp.json()
    assert body["events"] == [] and body["needs_attention_count"] is None
    assert body["attention_complete"] is False
    assert "module broke" in body["notes"][0]


def test_route_401_on_wrong_read_token():
    with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
        resp = client.get("/today/changes", headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 401


# --- audit fixes: failed source is unknown, attention completeness ----------

def test_failed_source_count_is_none_and_attention_incomplete(db, out_dir):
    PaperCorporateAction.__table__.drop(db.engine)
    out = tc.get_today_changes(now=NOW)
    assert out["sources"]["corporate_actions"] == {
        "ok": False, "reason": out["sources"]["corporate_actions"]["reason"], "count": None}
    assert out["attention_complete"] is False
    assert isinstance(out["needs_attention_count"], int)


def test_attention_complete_ignores_non_attention_source_failures(db, out_dir, monkeypatch):
    def boom(since):
        raise RuntimeError("x")

    monkeypatch.setattr(tc, "_SOURCES", tuple(
        (n, boom if n == "partial_fills" else (lambda since: ([], None))) for n, _ in tc._SOURCES))
    out = tc.get_today_changes(now=NOW)
    assert out["sources"]["partial_fills"]["count"] is None
    assert out["attention_complete"] is True
