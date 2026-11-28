"""M1 blinding (operator answer 5, 2026-11-27): until M1's read is frozen, every
API response that serves module-sleeve outcomes computes them only over trips
entered on or before 2026-11-27 (already-seen data), server-side.

Proves, per served path, that a post-cutoff trip does NOT change the served
numbers before the freeze and DOES once ``m1_read.json`` is frozen; that an
unreadable read file keeps the blinding on (fail closed); and that the dynamic
weights' machine input (``signals/dynamic_weights._default_paper_loader``) is
unchanged. Plan: ``.claude/study_automation_d1_implementation_plan.md`` Part 3.
"""
from __future__ import annotations

import json
from datetime import datetime

import pytest
from sqlalchemy import insert

from execution import module_sleeve_study as m1
from settings import settings

SEEN = datetime(2026, 11, 20, 15, 0)       # naive UTC, ET 2026-11-20: already seen
LATER = datetime(2026, 12, 2, 15, 0)       # ET 2026-12-02: M1's sample
MOD = "module/macd_momentum"
CTRL = "module/control_random"


@pytest.fixture()
def out_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    return tmp_path


def _store():
    from data.paper_account_store import PaperAccountStore

    return PaperAccountStore()  # the conftest's per-test temp DB


def _insert(store, sid, entry, ret, *, n=1, sym="AAA"):
    from data.paper_account_store import PaperClosedTrade

    with store.engine.begin() as conn:
        for i in range(n):
            conn.execute(insert(PaperClosedTrade.__table__).values(
                strategy_id=sid, symbol=f"{sym}{i}", side="buy", qty=1.0, entry_ts=entry, entry_price=100.0,
                exit_ts=entry.replace(day=entry.day + 1), exit_price=100.0 * (1 + ret), commission=0.0,
                realized_pnl=100.0 * ret, realized_pnl_pct=ret, holding_period_days=1.0,
                close_reason="signal_sell"))


def _seed(store):
    _insert(store, MOD, SEEN, 0.02, n=6, sym="M")
    _insert(store, CTRL, SEEN, 0.01, n=6, sym="C")
    _insert(store, "main_pipeline", SEEN, 0.03, n=6, sym="P")


def _freeze(out_dir, *, valid=True):
    p = m1.read_path(out_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    body = {"study": m1.STUDY_ID, "kind": "m1_read", "modules": list(m1.M1_MODULES),
            "read_day": "2027-06-01", "passing": [], "underpowered": [], "control": {"n": 120, "mean_pct": 0.1},
            "results": {mod: {"strategy_id": f"module/{mod}", "verdict": m1.VERDICT_NOT_DETECTED,
                              "verdict_reason": "no edge detected", "n": 120, "n_control": 120,
                              "mean_pct": 0.2, "d_pct": 0.1, "p_holm": 0.9} for mod in m1.M1_MODULES}}
    p.write_text(json.dumps(body) if valid else "{not json", encoding="utf-8")


def _url():
    from data import paper_account_store as pas

    return pas.resolve_database_url()  # the conftest's per-test temp DB


def _po(**kw):
    from pilots.paper_outcomes import compute_paper_outcomes

    return compute_paper_outcomes(db_url=_url(), include_kelly_pace=False, **kw)


def _sleeve(po, sid):
    return next(m["sleeve"] for m in po["modules"] if m["sleeve"] and m["sleeve"]["strategy_id"] == sid)


def _strategy(po, sid):
    return next(s for s in po["strategies"] if s["strategy_id"] == sid)


# ---------------------------------------------------------------------------
# the one helper
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("ts,seen", [
    (datetime(2026, 11, 28, 4, 59), True),     # 23:59 ET on the 27th
    (datetime(2026, 11, 28, 5, 0), False),     # 00:00 ET on the 28th: M1's first entry day
    ("2026-11-27T20:00:00+00:00", True),
    ("2026-12-01T15:00:00", False),
    (None, False),                              # unknown entry: withheld (fail closed)
    ("garbage", False),
])
def test_entered_by_cutoff_boundary(ts, seen):
    assert m1.entered_by_cutoff(ts) is seen


def test_blinding_states(out_dir):
    b = m1.blinding()
    assert b["blinded"] is True and b["basis"] == m1.BASIS_SEEN and b["as_of_cutoff"] == "2026-11-27"
    assert b["m1_read_state"] == m1.M1_NOT_FROZEN and b["note"]
    _freeze(out_dir, valid=False)
    b = m1.blinding()
    assert b["blinded"] is True and b["m1_read_state"] == m1.M1_FROZEN_UNREADABLE and b["detail"]
    m1.read_path(out_dir).write_text(json.dumps({"study": "other"}), encoding="utf-8")
    assert m1.blinding()["blinded"] is True  # not this study's read
    _freeze(out_dir)
    b = m1.blinding()
    assert b["blinded"] is False and b["basis"] == m1.BASIS_ALL and b["as_of_cutoff"] is None


def test_withhold_only_module_sleeves():
    blind = {"blinded": True}
    assert m1.withhold(MOD, LATER, blind) and m1.withhold(CTRL, LATER, blind)
    assert not m1.withhold("main_pipeline", LATER, blind)
    assert not m1.withhold("rulearm/s3/B", LATER, blind)
    assert not m1.withhold(MOD, SEEN, blind)
    assert not m1.withhold(MOD, LATER, {"blinded": False})


# ---------------------------------------------------------------------------
# GET /strategy/paper-outcomes (pilots/paper_outcomes.py, blind_m1=True)
# ---------------------------------------------------------------------------
_FIGS = ("n_closed", "win_rate", "expectancy_pct", "sharpe_proxy", "total_realized_pnl")


def test_paper_outcomes_post_cutoff_trips_do_not_move_numbers_before_freeze(out_dir):
    store = _store()
    _seed(store)
    before = _po(blind_m1=True)
    _insert(store, MOD, LATER, 0.50, n=4, sym="ML")   # a huge later edge ...
    _insert(store, CTRL, LATER, -0.30, n=3, sym="CL")  # ... and a bad later control
    after = _po(blind_m1=True)
    for sid in (MOD, CTRL):
        assert {k: _strategy(after, sid)[k] for k in _FIGS} == {k: _strategy(before, sid)[k] for k in _FIGS}
    assert _sleeve(after, MOD)["excess_vs_control_pct"] == pytest.approx(0.01)
    assert _sleeve(after, MOD)["excess_vs_control_pct"] == _sleeve(before, MOD)["excess_vs_control_pct"]
    # counts are shown, outcomes are not
    s = _strategy(after, MOD)
    assert s["n_closed_total"] == 10 and s["n_withheld"] == 4 and s["n_closed"] == 6
    assert s["basis"] == m1.BASIS_SEEN and s["as_of_cutoff"] == "2026-11-27" and "withheld" in s["reason"]
    assert _sleeve(after, MOD)["n_withheld"] == 4 and _sleeve(after, MOD)["control_n_withheld"] == 3
    assert after["m1_blinding"]["blinded"] is True
    # main_pipeline is not M1 data: its later trips count
    _insert(store, "main_pipeline", LATER, 0.10, n=2, sym="PL")
    assert _strategy(_po(blind_m1=True), "main_pipeline")["n_closed"] == 8

    _freeze(out_dir)
    frozen = _po(blind_m1=True)
    assert _strategy(frozen, MOD)["n_closed"] == 10 and "basis" not in _strategy(frozen, MOD)
    assert _sleeve(frozen, MOD)["excess_vs_control_pct"] != pytest.approx(0.01)
    assert frozen["m1_blinding"]["blinded"] is False


def test_paper_outcomes_since_cannot_unblind(out_dir):
    """A ``since`` window after the cutoff leaves only withheld trips: nothing to measure,
    so total-minus-window subtraction recovers nothing."""
    store = _store()
    _seed(store)
    _insert(store, MOD, LATER, 0.50, n=6, sym="ML")
    _insert(store, CTRL, LATER, 0.01, n=6, sym="CL")
    po = _po(since="2026-12-01", blind_m1=True)
    s = _strategy(po, MOD)
    assert s["n_closed"] == 0 and s["n_withheld"] == 6
    assert all(s[k] is None for k in ("win_rate", "expectancy_pct", "sharpe_proxy", "total_realized_pnl"))
    assert _sleeve(po, MOD)["excess_vs_control_pct"] is None


def test_paper_outcomes_unreadable_read_keeps_blinding(out_dir):
    store = _store()
    _seed(store)
    _insert(store, MOD, LATER, 0.50, n=4, sym="ML")
    _freeze(out_dir, valid=False)
    po = _po(blind_m1=True)
    assert _strategy(po, MOD)["n_withheld"] == 4 and po["m1_blinding"]["m1_read_state"] == m1.M1_FROZEN_UNREADABLE


def test_paper_outcomes_blinding_check_failure_fails_closed(out_dir, monkeypatch):
    from pilots import paper_outcomes as po_mod

    def boom(*_a, **_k):
        raise RuntimeError("state unreadable")

    monkeypatch.setattr(m1, "blinding", boom)
    store = _store()
    _seed(store)
    _insert(store, MOD, LATER, 0.50, n=4, sym="ML")
    po = po_mod.compute_paper_outcomes(db_url=_url(), blind_m1=True, include_kelly_pace=False)
    assert po["m1_blinding"]["blinded"] is True and _strategy(po, MOD)["n_withheld"] == 4


def test_machine_input_is_not_blinded(out_dir, monkeypatch):
    """signals/dynamic_weights' paper loader keeps reading every trip (operator: the
    machine input stays as it is)."""
    import functools

    from pilots import paper_outcomes as po_mod
    from signals.dynamic_weights import _default_paper_loader

    # Point the loader's default DB at the per-test ledger; it still passes no blind_m1.
    monkeypatch.setattr(po_mod, "compute_paper_outcomes",
                        functools.partial(po_mod.compute_paper_outcomes, db_url=_url()))

    store = _store()
    _seed(store)
    before = _default_paper_loader(["macd_momentum"])["macd_momentum"]
    _insert(store, MOD, LATER, 0.50, n=4, sym="ML")
    after = _default_paper_loader(["macd_momentum"])["macd_momentum"]
    assert after["n_closed"] == before["n_closed"] + 4
    assert after["excess_vs_control_pct"] > before["excess_vs_control_pct"]


# ---------------------------------------------------------------------------
# GET /strategy/experiments (+ /detail): module rows and the sleeve drawer
# ---------------------------------------------------------------------------
def _row(out, sid):
    return next(r for r in out["rows"] if r["sleeve_id"] == sid)


_ROW_FIGS = ("win_rate", "expectancy_pct", "sharpe_proxy", "total_realized_pnl", "metrics_n")


def test_experiment_rows_blinded_before_freeze(out_dir):
    from pilots.experiments import compute_experiments

    store = _store()
    _seed(store)
    before = compute_experiments()
    _insert(store, MOD, LATER, 0.50, n=4, sym="ML")
    after = compute_experiments()
    a, b = _row(after, MOD), _row(before, MOD)
    assert {k: a[k] for k in _ROW_FIGS} == {k: b[k] for k in _ROW_FIGS}
    assert a["control"]["excess_pct"] == b["control"]["excess_pct"] == pytest.approx(0.01)
    assert a["n_closed"] == 10 and a["metrics_n"] == 6 and a["n_withheld"] == 4  # counts shown
    assert a["basis"] == m1.BASIS_SEEN and a["as_of_cutoff"] == "2026-11-27"
    assert a["status"] == "collecting" and "already seen" in a["status_reason"]
    assert a["m1_trips"] == 4  # M1's own count: the later trips
    assert after["m1"]["read_state"] == "collecting"

    _freeze(out_dir)
    frozen = compute_experiments()
    f = _row(frozen, MOD)
    assert f["basis"] == m1.BASIS_ALL and f["metrics_n"] == 10 and f["n_withheld"] is None
    assert f["control"]["excess_pct"] != pytest.approx(0.01)
    assert f["m1_verdict"] == m1.VERDICT_NOT_DETECTED and f["status"] == "decided"
    assert frozen["m1"]["read_state"] == "frozen"


def test_sleeve_drawer_blinded_before_freeze(out_dir):
    from pilots.experiments import compute_experiment_detail

    store = _store()
    _seed(store)
    before = compute_experiment_detail(MOD)
    _insert(store, MOD, LATER, 0.50, n=4, sym="ML")
    _insert(store, CTRL, LATER, -0.30, n=3, sym="CL")
    after = compute_experiment_detail(MOD)
    assert after["trades"] == before["trades"] and len(after["trades"]) == 6
    assert after["equity_curve"] == before["equity_curve"]
    assert after["control_curve"] == before["control_curve"] and len(after["control_curve"]) == 6
    assert after["m1_blinding"]["blinded"] is True and after["m1_blinding"]["n_withheld"] == 4
    assert "withheld until M1's read is frozen" in after["reason"]
    # the control's own drawer too
    ctrl = compute_experiment_detail(CTRL)
    assert len(ctrl["trades"]) == 6 and ctrl["m1_blinding"]["n_withheld"] == 3

    _freeze(out_dir)
    frozen = compute_experiment_detail(MOD)
    assert len(frozen["trades"]) == 10 and len(frozen["control_curve"]) == 9
    assert "m1_blinding" not in frozen


def test_non_module_drawer_untouched(out_dir):
    from pilots.experiments import compute_experiment_detail

    store = _store()
    _insert(store, "main_pipeline", LATER, 0.03, n=3, sym="P")
    d = compute_experiment_detail("main_pipeline")
    assert len(d["trades"]) == 3 and "m1_blinding" not in d


# ---------------------------------------------------------------------------
# GET /pilots/paper-broker/closed-trades and the position detail's closed trades
# ---------------------------------------------------------------------------
def test_closed_trade_blotter_redacts_later_module_trips(out_dir):
    from pilots.paper_broker import get_closed_trades

    store = _store()
    _seed(store)
    _insert(store, MOD, LATER, 0.50, n=1, sym="ML")
    _insert(store, "main_pipeline", LATER, 0.05, n=1, sym="PL")
    rows = get_closed_trades(limit=500)
    later = [r for r in rows if r["strategy_id"] == MOD and r["symbol"] == "ML0"]
    assert len(later) == 1
    assert all(later[0][k] is None for k in ("realized_pnl", "realized_pnl_pct", "exit_price"))
    assert later[0]["outcome_withheld"] == m1.WITHHELD_REASON
    assert later[0]["entry_price"] == 100.0 and later[0]["exit_ts"]  # the trip itself is listed
    pipe = next(r for r in rows if r["symbol"] == "PL0")
    assert pipe["realized_pnl"] == pytest.approx(5.0) and "outcome_withheld" not in pipe
    seen = next(r for r in rows if r["strategy_id"] == MOD and r["symbol"] == "M0")
    assert seen["realized_pnl"] == pytest.approx(2.0)

    _freeze(out_dir)
    later = next(r for r in get_closed_trades(limit=500) if r["symbol"] == "ML0")
    assert later["realized_pnl"] == pytest.approx(50.0) and "outcome_withheld" not in later


def test_redact_trade_rows_does_not_mutate():
    rows = [{"strategy_id": MOD, "entry_ts": "2026-12-02T15:00:00", "realized_pnl": 9.0, "exit_price": 1.0}]
    out = m1.redact_trade_rows(rows, {"blinded": True})
    assert out[0]["realized_pnl"] is None and rows[0]["realized_pnl"] == 9.0


# ---------------------------------------------------------------------------
# GET /strategy/dynamic-weights and the state API's GET /state
# ---------------------------------------------------------------------------
def _dw_snapshot(out_dir):
    block = {"mode": "shadow", "status": "ok", "computed_for": "2026-12-03", "scope_notes": [],
             "modules": [{"module": "macd_momentum", "base_weight": 1.0, "proposed_weight": 1.1,
                          "applied_weight": 1.0, "multiplier": 1.1, "pinned": False,
                          "paper": {"strategy_id": MOD, "n_closed": 40, "excess_vs_control_pct": 0.012,
                                    "prior_n": 30.0, "factor": 1.17, "reason": None},
                          "reasons": ["live IC positive (t_NW +2.00, n_eff 9.0)",
                                      "paper sleeve excess +1.20% (n 40) shrunk to +0.69%; factor 1.171"]}]}
    p = out_dir / "state_snapshot.json"
    p.write_text(json.dumps({"dynamic_signal_weights": block, "signals": []}), encoding="utf-8")
    return p


def test_dynamic_weights_reader_hides_paper_excess_until_freeze(out_dir):
    from pilots.dynamic_weights import dynamic_weights

    p = _dw_snapshot(out_dir)
    out = dynamic_weights(str(p))
    mod = out["modules"][0]
    assert mod["paper"]["excess_vs_control_pct"] is None and mod["paper"]["factor"] is None
    assert mod["paper"]["n_closed"] == 40 and mod["paper"]["withheld_reason"]  # count stays
    assert not any("+1.20%" in r for r in mod["reasons"]) and mod["reasons"][0].startswith("live IC")
    assert mod["multiplier"] == 1.1  # the live weight itself is shown (see the walkthrough)
    assert out["m1_blinding"]["blinded"] is True
    assert "+1.20%" in p.read_text(encoding="utf-8")  # the file on disk is untouched
    _freeze(out_dir)
    mod = dynamic_weights(str(p))["modules"][0]
    assert mod["paper"]["excess_vs_control_pct"] == pytest.approx(0.012) and "+1.20%" in mod["reasons"][1]


def test_state_api_hides_paper_excess_until_freeze(out_dir, monkeypatch):
    from fastapi.testclient import TestClient

    from api import state_api

    _dw_snapshot(out_dir)
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    monkeypatch.setattr(state_api, "_state_snapshot_path", lambda: out_dir / "state_snapshot.json")
    client = TestClient(state_api.app, client=("127.0.0.1", 50000))
    body = client.get("/state").json()
    mod = body["dynamic_signal_weights"]["modules"][0]
    assert mod["paper"]["excess_vs_control_pct"] is None and "+1.20%" not in json.dumps(body)
    _freeze(out_dir)
    body = client.get("/state").json()
    assert body["dynamic_signal_weights"]["modules"][0]["paper"]["excess_vs_control_pct"] == pytest.approx(0.012)
