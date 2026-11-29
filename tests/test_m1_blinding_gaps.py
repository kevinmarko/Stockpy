"""M1 blinding gaps (batch review 11): the operator read paths that 1e9920ce
(#1543) left serving M1's sample, each proven blinded before the freeze and
open after it, and failing closed when the blinding state cannot be read.

* ``GET /pilots/paper-broker/trades/{id}/retrospective``: a withheld module
  trip keeps the record's shape with its outcome, excursion, exit context and
  narrative withheld.
* ``GET /pilots/paper-broker/retrospective/insights``: withheld trips are left
  out of every cohort (with or without a ``module/*`` filter) and counted.
* ``GET /strategy/report-card``: withheld trips are dropped before bucketing,
  with a per-bucket count; every non-module bucket is unchanged.

Machine consumers are not touched here (``tests/test_m1_blinding.py`` pins them).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert

from execution import module_sleeve_study as m1
from pilots import m1_blind
from settings import settings

SEEN = datetime(2026, 11, 20, 15, 0)  # noqa: DTZ001 -- naive UTC (as stored), ET 2026-11-20: already seen
LATER = datetime(2026, 12, 2, 15, 0)  # noqa: DTZ001 -- ET 2026-12-02: M1's sample
MOD = "module/macd_momentum"
CTRL = "module/control_random"


@pytest.fixture()
def out_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    return tmp_path


def _freeze(out_dir):
    p = m1.read_path(out_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    body = {"study": m1.STUDY_ID, "kind": "m1_read", "modules": list(m1.M1_MODULES),
            "read_day": "2027-06-01", "passing": [], "underpowered": [], "control": {"n": 120, "mean_pct": 0.1},
            "results": {mod: {"strategy_id": f"module/{mod}", "verdict": m1.VERDICT_NOT_DETECTED,
                              "verdict_reason": "no edge detected", "n": 120, "n_control": 120,
                              "mean_pct": 0.2, "d_pct": 0.1, "p_holm": 0.9} for mod in m1.M1_MODULES}}
    p.write_text(json.dumps(body), encoding="utf-8")


def _break_blinding(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("state unreadable")

    monkeypatch.setattr(m1, "blinding", boom)


def _store():
    from data.paper_account_store import PaperAccountStore

    return PaperAccountStore()  # the conftest's per-test temp DB


def _insert(store, sid, entry, ret, *, n=1, sym="AAA") -> list:
    from data.paper_account_store import PaperClosedTrade

    ids = []
    with store.engine.begin() as conn:
        for i in range(n):
            res = conn.execute(insert(PaperClosedTrade.__table__).values(
                strategy_id=sid, symbol=f"{sym}{i}", side="buy", qty=1.0, entry_ts=entry, entry_price=100.0,
                exit_ts=entry + timedelta(days=1), exit_price=100.0 * (1 + ret), commission=0.0,
                realized_pnl=100.0 * ret, realized_pnl_pct=ret, holding_period_days=1.0,
                close_reason="signal_sell"))
            ids.append(int(res.inserted_primary_key[0]))
    return ids


@pytest.fixture()
def client(monkeypatch):
    from api.pilots_api import app
    from data import historical_store

    def _no_bars(*_a, **_k):  # no hold-period bars: the composer's optional store is None (no live fallback)
        raise RuntimeError("no historical store in this test")

    monkeypatch.setattr(historical_store, "HistoricalStore", _no_bars)
    return TestClient(app, client=("127.0.0.1", 50000))


@pytest.fixture()
def auth(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "m1-gaps-token")
    return {"Authorization": "Bearer m1-gaps-token"}


# ---------------------------------------------------------------------------
# 2a. one trade's retrospective
# ---------------------------------------------------------------------------
def _retro(client, auth, trade_id):
    r = client.get(f"/pilots/paper-broker/trades/{trade_id}/retrospective", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def _assert_withheld(rec, reason=m1.WITHHELD_REASON):
    assert rec["outcome_withheld"] == reason
    for k in ("exit_price", "realized_pnl", "realized_pnl_pct", "exit_context"):
        assert rec[k] is None, k
    assert rec["exit_context_status"] == m1_blind.STATUS_WITHHELD
    for k in ("excursion", "evaluation"):
        exc = rec[k]
        assert exc["evaluation_status"] == m1_blind.STATUS_WITHHELD
        assert all(exc[f] is None for f in ("mae", "mfe", "edge_ratio", "realized_slippage"))
    assert "withheld" in rec["narrative"] and rec["narrative"] == rec["narrative_text"]
    # no outcome number anywhere in the narrative
    assert "13" not in rec["narrative"] and "%" not in rec["narrative"]


def test_retrospective_withholds_a_later_module_trip(out_dir, client, auth):
    store = _store()
    (later,) = _insert(store, MOD, LATER, 0.13)
    (seen,) = _insert(store, MOD, SEEN, 0.02, sym="S")
    (main,) = _insert(store, "main_pipeline", LATER, 0.13, sym="P")

    rec = _retro(client, auth, later)
    _assert_withheld(rec)
    # shape and the pre-outcome facts are kept
    assert rec["trade_id"] == later and rec["strategy_id"] == MOD and rec["entry_price"] == 100.0
    assert rec["exit_ts"] is not None and "calibration" in rec and "snapshot" in rec

    for tid in (seen, main):
        rec = _retro(client, auth, tid)
        assert "outcome_withheld" not in rec
        assert rec["realized_pnl"] is not None and rec["exit_price"] is not None


def test_retrospective_opens_after_freeze(out_dir, client, auth):
    (later,) = _insert(_store(), CTRL, LATER, 0.13)
    _freeze(out_dir)
    rec = _retro(client, auth, later)
    assert "outcome_withheld" not in rec
    assert rec["realized_pnl"] == pytest.approx(13.0)


def test_retrospective_failed_check_withholds_every_module_trip(out_dir, client, auth, monkeypatch):
    store = _store()
    (seen,) = _insert(store, MOD, SEEN, 0.02, sym="S")
    (main,) = _insert(store, "main_pipeline", LATER, 0.02, sym="P")
    _break_blinding(monkeypatch)
    _assert_withheld(_retro(client, auth, seen), reason=m1_blind.FALLBACK_REASON)
    assert "outcome_withheld" not in _retro(client, auth, main)


def test_redact_retrospective_does_not_mutate_and_passes_others():
    rec = {"trade_id": 1, "strategy_id": MOD, "entry_ts": LATER.isoformat(), "symbol": "X", "side": "BUY",
           "exit_price": 101.0, "realized_pnl": 1.0, "realized_pnl_pct": 0.01, "exit_context": {"a": 1},
           "excursion": {"mae": 0.1, "bridge_reached": True}, "narrative": "won 1%"}
    check, info = (lambda sid, ts: True), {"reason": "r"}
    out = m1_blind.redact_retrospective(rec, check, info)
    assert rec["realized_pnl"] == 1.0 and rec["excursion"]["mae"] == 0.1  # input untouched
    assert out["realized_pnl"] is None and out["excursion"]["bridge_reached"] is True
    assert out["outcome_withheld"] == "r" and "evaluation" not in out
    assert m1_blind.redact_retrospective(rec, lambda sid, ts: False, info) is rec
    assert m1_blind.redact_retrospective(None) is None


# ---------------------------------------------------------------------------
# 2b. retrospective insights
# ---------------------------------------------------------------------------
def _insights(client, auth, **params):
    r = client.get("/pilots/paper-broker/retrospective/insights", headers=auth, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _cohort_trades(body):
    return sum(int(body[c]["total_trades"]) for c in ("automated_cohort", "manual_cohort", "unrecorded_cohort"))


@pytest.mark.parametrize("params", [{}, {"strategy_id": MOD}])
def test_insights_leave_out_later_module_trips(out_dir, client, auth, params):
    store = _store()
    _insert(store, MOD, LATER, 0.13, n=4, sym="L")
    _insert(store, MOD, SEEN, 0.02, n=2, sym="S")
    if not params:
        _insert(store, "main_pipeline", LATER, 0.03, n=3, sym="P")

    body = _insights(client, auth, **params)
    assert body["m1_blinded"] is True
    assert body["m1_withheld_trips"] == 4
    assert body["m1_withheld_reason"] == m1.WITHHELD_REASON
    assert body["m1_as_of_cutoff"] == "2026-11-27"
    assert _cohort_trades(body) == (2 if params else 5)
    # unrecorded cohort P&L covers the seen module trips (+ main) only: 2 x $2 (+ 3 x $3)
    pnl = body["unrecorded_cohort"]["total_realized_pnl"]
    assert pnl == pytest.approx(4.0 if params else 13.0)

    _freeze(out_dir)
    body = _insights(client, auth, **params)
    assert body["m1_blinded"] is False and body["m1_withheld_trips"] == 0
    assert body["m1_withheld_reason"] is None
    assert _cohort_trades(body) == (6 if params else 9)


def test_insights_failed_check_leaves_out_every_module_trip(out_dir, client, auth, monkeypatch):
    store = _store()
    _insert(store, MOD, SEEN, 0.02, n=2, sym="S")
    _insert(store, "main_pipeline", SEEN, 0.03, n=3, sym="P")
    _break_blinding(monkeypatch)
    body = _insights(client, auth)
    assert body["m1_withheld_trips"] == 2 and body["m1_withheld_reason"] == m1_blind.FALLBACK_REASON
    assert _cohort_trades(body) == 3


# ---------------------------------------------------------------------------
# 3. Strategy Report Card (regression for the reviewer's rc_leak.py repro)
# ---------------------------------------------------------------------------
def _report_card(monkeypatch, trades):
    from pilots import strategy_report_card as rc

    class FakeStore:
        def __init__(self, *a, **k):
            pass

        def get_full_closed_trades(self, limit=100):
            return trades

    class FakeValidation:
        def __init__(self, *a, **k):
            pass

        def get_latest_per_strategy(self):
            return {}

    monkeypatch.setattr(rc, "PaperAccountStore", FakeStore)
    monkeypatch.setattr(rc, "ValidationHistoryStore", FakeValidation)
    return {r["pilot_id"]: r for r in rc.strategy_report_card_rows()}


def _trips(sid, entry, n, pnl0=10.0):
    return [{"strategy_id": sid, "symbol": f"S{i}", "entry_ts": entry,
             "exit_ts": f"2026-12-{3 + i % 20:02d}T15:00:00+00:00",
             "realized_pnl": pnl0 * (i + 1), "realized_pnl_pct": 0.01 * (i + 1)} for i in range(n)]


def _rc_trades():
    return (_trips("module/momentum", "2026-12-02T15:00:00+00:00", 40)        # M1's sample
            + _trips("module/momentum", "2026-11-20T15:00:00+00:00", 12, 1.0)  # already seen
            + _trips(CTRL, "2026-12-02T15:00:00+00:00", 15)                    # all withheld
            + _trips("main_pipeline", "2026-12-02T15:00:00+00:00", 20)
            + _trips("my-manual-bucket", "2026-12-02T15:00:00+00:00", 11))


def test_report_card_drops_later_module_trips_before_bucketing(out_dir, monkeypatch):
    from pilots.strategy_report_card import _actual_side

    rows = _report_card(monkeypatch, _rc_trades())
    mom = rows["module/momentum"]
    assert mom["actual"]["trade_count"] == 12
    assert mom["actual"]["total_realized_pnl_usd"] == pytest.approx(sum(range(1, 13)))  # the seen trips only
    assert mom["actual"] == _actual_side(_trips("module/momentum", "2026-11-20T15:00:00+00:00", 12, 1.0))
    blk = mom["m1_blinding"]
    assert blk["withheld_trade_count"] == 40 and blk["reason"] == m1.WITHHELD_REASON
    assert blk["as_of_cutoff"] == "2026-11-27" and blk["basis"] == m1.BASIS_SEEN
    assert "2026-11-27" in blk["note"] and "40" in blk["note"]

    # a bucket whose every trip is withheld still shows, with no outcome
    ctrl = rows[CTRL]
    assert ctrl["actual"]["trade_count"] == 0 and ctrl["actual"]["win_rate"] is None
    assert ctrl["actual"]["total_realized_pnl_usd"] is None
    assert ctrl["m1_blinding"]["withheld_trade_count"] == 15


def test_report_card_non_module_buckets_unchanged(out_dir, monkeypatch):
    blinded = _report_card(monkeypatch, _rc_trades())
    _freeze(out_dir)
    frozen = _report_card(monkeypatch, _rc_trades())
    for pid, row in blinded.items():
        if pid.startswith("module/"):
            continue
        assert "m1_blinding" not in row
        assert json.dumps(row, sort_keys=True, default=str) == json.dumps(frozen[pid], sort_keys=True, default=str)


def test_report_card_after_freeze_reads_every_trip(out_dir, monkeypatch):
    _freeze(out_dir)
    rows = _report_card(monkeypatch, _rc_trades())
    assert rows["module/momentum"]["actual"]["trade_count"] == 52
    assert rows[CTRL]["actual"]["trade_count"] == 15
    assert all("m1_blinding" not in r for r in rows.values())


def test_report_card_failed_check_withholds_every_module_trip(out_dir, monkeypatch):
    _break_blinding(monkeypatch)
    rows = _report_card(monkeypatch, _rc_trades())
    mom = rows["module/momentum"]
    assert mom["actual"]["trade_count"] == 0
    assert mom["m1_blinding"]["withheld_trade_count"] == 52
    assert mom["m1_blinding"]["reason"] == m1_blind.FALLBACK_REASON
    assert rows["main_pipeline"]["actual"]["trade_count"] == 20


def test_report_card_endpoint_serves_the_blinded_rows(out_dir, monkeypatch, client, auth):
    _report_card(monkeypatch, _rc_trades())  # installs the fake stores
    r = client.get("/strategy/report-card", headers=auth)
    assert r.status_code == 200, r.text
    rows = {row["pilot_id"]: row for row in r.json()}
    assert rows["module/momentum"]["actual"]["trade_count"] == 12
    assert rows["module/momentum"]["m1_blinding"]["withheld_trade_count"] == 40
