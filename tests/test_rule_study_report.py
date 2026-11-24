"""Tests for scripts/rule_study_report.py (pre-registered rule-study read)."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta

import pandas as pd
import pytest

from execution.rule_studies import get_study
from scripts import rule_study_report as rpt

S2 = get_study("s2_atr_stop")
# A small study so the synthetic cohorts stay readable; same rules as S2.
SMALL = replace(S2, planned_entries=24, min_divergent=6, min_comparable_closes=10, bootstrap_draws=2000)
TODAY = date(2026, 12, 30)  # inside the 26-week window


def _entry_ts(i: int) -> pd.Timestamp:
    # Two entries per ET week, starting Tue 2026-11-24 10:00 ET (15:00 UTC).
    return pd.Timestamp("2026-11-24 15:00", tz="UTC") + pd.Timedelta(days=7 * (i // 2) + (i % 2))


def _leg(study, arm, i, *, status="closed", net=0.0, reason="signal_sell", cycle=None,
         exit_ts=None, last_price=None, hold=3.0):
    ts = _entry_ts(i)
    return {
        "study_id": study.study_id, "arm": arm, "symbol": f"S{i}", "source_entry_ts": ts,
        "source_entry_price": 100.0, "qty": 2.0, "market_cap": 3e12, "atr_multiple": study.arms[arm],
        "status": status, "net_ret": net if status == "closed" else None,
        "close_reason": reason if status == "closed" else None,
        "exit_cycle_id": (cycle or f"c{i}") if status == "closed" else None,
        "exit_ts": (exit_ts or ts + pd.Timedelta(days=3)) if status == "closed" else None,
        "last_price": last_price, "holding_days": hold if status == "closed" else None,
    }


def _a_net(i: int) -> float:
    return 0.01 * ((i * 7) % 5 - 2)  # -0.02 .. +0.02, varied


def _cohort(study, n, *, b_shift=0.01, c_shift=-0.01, b_noise=0.004, c_noise=0.0):
    """A signal-closes; B and C stop out in other cycles (divergent)."""
    rows = []
    for i in range(n):
        a = _a_net(i)
        rows.append(_leg(study, "A", i, net=a))
        rows.append(_leg(study, "B", i, net=a + b_shift + b_noise * ((i % 3) - 1),
                         reason="stop_atr", cycle=f"b{i}"))
        rows.append(_leg(study, "C", i, net=a + c_shift + c_noise * ((i % 3) - 1),
                         reason="stop_atr", cycle=f"x{i}"))
    return pd.DataFrame(rows)


def _real(legs, *, reason=None, study=SMALL):
    """Real main_pipeline closes that mirror the A-shadow (or with ``reason``)."""
    out = []
    for leg in legs[legs["arm"] == study.control_arm].to_dict("records"):
        out.append({
            "strategy_id": "main_pipeline", "symbol": leg["symbol"],
            "entry_ts": leg["source_entry_ts"].isoformat(),
            "exit_ts": leg["exit_ts"].isoformat() if leg["exit_ts"] is not None else None,
            "close_reason": reason or leg["close_reason"],
        })
    return out


# -- before the read point ---------------------------------------------------

def test_progress_only_before_the_read_point():
    legs = _cohort(SMALL, 10)
    rep = rpt.build_report(SMALL, legs, _real(legs), TODAY)
    assert rep["read_point"] is False and rep["results"] is None and rep["recommended_arm"] is None
    assert rep["entries"] == 10 and rep["legs_per_arm"]["A"]["closed"] == 10
    assert rep["divergent_pairs_in_cohort"] == {"B": 10, "C": 10}
    blob = json.dumps(rep, default=str)
    assert "mean_d" not in blob and "lower_bound" not in blob and "verdict" not in blob
    text = rpt.format_report(rep)
    assert "progress only" in text and "mean d" not in text


def test_read_point_needs_divergent_pairs_too():
    legs = _cohort(SMALL, 24)
    same = legs.copy()
    for arm in ("B", "C"):
        m = same["arm"] == arm
        same.loc[m, "close_reason"] = "signal_sell"
        same.loc[m, "exit_cycle_id"] = [f"c{i}" for i in range(24)]
    rep = rpt.build_report(SMALL, same, _real(same), TODAY)
    assert rep["entries"] == 24 and rep["read_point"] is False


# -- verdicts ------------------------------------------------------------------

def test_adopt_and_keep_with_recommended_arm():
    legs = _cohort(SMALL, 24)
    rep = rpt.build_report(SMALL, legs, _real(legs), TODAY)
    assert rep["read_point"] and rep["shadow_agreement"]["rate"] == pytest.approx(1.0)
    b, c = rep["results"]["B"], rep["results"]["C"]
    assert b["verdict"] == rpt.VERDICT_ADOPT and b["lower_bound"] > 0 and b["tail_no_worse"]
    assert b["mean_d"] == pytest.approx(0.01, abs=1e-3)
    assert c["verdict"] == rpt.VERDICT_KEEP and c["mean_d"] == pytest.approx(-0.01)
    assert rep["recommended_arm"] == "B"
    assert "verdict: ADOPT" in rpt.format_report(rep)


def test_highest_lower_bound_wins_when_both_arms_qualify():
    legs = _cohort(SMALL, 24, b_shift=0.01, c_shift=0.02, c_noise=0.004)  # C needs spread for a bound
    rep = rpt.build_report(SMALL, legs, _real(legs), TODAY)
    assert rep["results"]["B"]["verdict"] == rep["results"]["C"]["verdict"] == rpt.VERDICT_ADOPT
    assert rep["recommended_arm"] == "C"


def test_shadow_invalid_when_agreement_below_threshold():
    legs = _cohort(SMALL, 24)
    real = _real(legs, reason="stop_atr")  # real A stopped; the shadow says signal
    rep = rpt.build_report(SMALL, legs, real, TODAY)
    ag = rep["shadow_agreement"]
    assert ag["rate"] == pytest.approx(0.0) and ag["comparable"] == 24
    assert {r["verdict"] for r in rep["results"].values()} == {rpt.VERDICT_SHADOW_INVALID}
    assert rep["recommended_arm"] is None


def test_exit_date_mismatch_counts_against_agreement():
    legs = _cohort(SMALL, 24)
    real = _real(legs)
    for r in real[:3]:
        r["exit_ts"] = (pd.Timestamp(r["exit_ts"]) + pd.Timedelta(days=1)).isoformat()
    ag = rpt.build_report(SMALL, legs, real, TODAY)["shadow_agreement"]
    assert ag["matches"] == 21 and ag["rate"] == pytest.approx(21 / 24)
    rep = rpt.build_report(SMALL, legs, real, TODAY)
    assert rep["results"]["B"]["verdict"] == rpt.VERDICT_SHADOW_INVALID  # 87.5% < 90%


def test_no_verdict_when_agreement_unavailable():
    legs = _cohort(SMALL, 24)
    for real in ([], None, _real(legs)[:9]):
        rep = rpt.build_report(SMALL, legs, real, TODAY)
        assert rep["shadow_agreement"]["rate"] is None and rep["shadow_agreement"]["reason"]
        assert all(r["verdict"] is None for r in rep["results"].values())
        assert rep["recommended_arm"] is None
        assert "unavailable" in rpt.format_report(rep)


def test_flatten_closes_leave_the_agreement_denominator_but_stay_in_d():
    legs = _cohort(SMALL, 24)
    real = _real(legs)
    for r in real[:10]:
        r["close_reason"] = "flatten"
    rep = rpt.build_report(SMALL, legs, real, TODAY)
    ag = rep["shadow_agreement"]
    assert ag["excluded_non_rule_close"] == 10 and ag["comparable"] == 14 and ag["rate"] == 1.0
    assert rep["results"]["B"]["pairs"] == 24
    # With too many excluded, agreement drops below the comparable minimum.
    for r in real[:20]:
        r["close_reason"] = "flatten"
    rep = rpt.build_report(SMALL, legs, real, TODAY)
    assert rep["shadow_agreement"]["rate"] is None and rep["results"]["B"]["verdict"] is None


def test_pending_today_is_not_a_mismatch():
    legs = _cohort(SMALL, 24)
    real = _real(legs)
    m = (legs["arm"] == "A") & (legs["symbol"] == "S0")
    legs.loc[m, ["status", "net_ret", "close_reason", "exit_cycle_id", "exit_ts"]] = ["open", None, None, None, None]
    legs.loc[m, "last_price"] = 101.0
    real[0]["exit_ts"] = pd.Timestamp(f"{TODAY} 18:00", tz="UTC").isoformat()
    ag = rpt.build_report(SMALL, legs, real, TODAY)["shadow_agreement"]
    assert ag["pending_today"] == 1 and ag["comparable"] == 23 and ag["rate"] == 1.0
    # A day later, the still-open shadow leg is a mismatch.
    ag = rpt.build_report(SMALL, legs, real, TODAY + timedelta(days=1))["shadow_agreement"]
    assert ag["pending_today"] == 0 and ag["comparable"] == 24 and ag["matches"] == 23


def test_underpowered_at_the_hard_stop():
    legs = _cohort(SMALL, 12)
    late = SMALL.start_date + timedelta(weeks=SMALL.hard_stop_weeks + 1)
    rep = rpt.build_report(SMALL, legs, _real(legs), late)
    assert rep["read_point"] and rep["read_point_reason"] == "hard stop reached"
    assert {r["verdict"] for r in rep["results"].values()} == {rpt.VERDICT_UNDERPOWERED}


def test_row_lost_and_open_legs_in_pairs():
    legs = _cohort(SMALL, 24)
    lost = (legs["arm"] == "B") & legs["symbol"].isin(["S0", "S1", "S2"])
    legs.loc[lost, ["status", "net_ret", "close_reason", "exit_cycle_id", "exit_ts"]] = [
        "row_lost", None, None, None, None]
    opened = (legs["arm"] == "B") & (legs["symbol"] == "S3")
    legs.loc[opened, ["status", "net_ret", "close_reason", "exit_cycle_id", "exit_ts"]] = [
        "open", None, None, None, None]
    legs.loc[opened, "last_price"] = 103.0
    unpriced = (legs["arm"] == "B") & (legs["symbol"] == "S4")
    legs.loc[unpriced, "net_ret"] = None
    rep = rpt.build_report(SMALL, legs, _real(legs), TODAY)
    b = rep["results"]["B"]
    assert b["dropped"] == {"row_lost": 3, "unpriced": 1, "missing_leg": 0}
    assert b["pairs"] == 20 and b["marked_to_market"] == 1
    assert rep["row_lost_share"]["B"] == pytest.approx(3 / 24)
    assert b["row_lost_warning"] is True and rep["results"]["C"]["row_lost_warning"] is False
    assert "WARNING: row_lost" in rpt.format_report(rep)


# -- inference -------------------------------------------------------------------

def test_bootstrap_is_seeded_and_deterministic():
    d = [0.01, -0.005, 0.02, 0.0, 0.015, -0.01, 0.03, 0.005]
    weeks = ["w1", "w1", "w2", "w2", "w3", "w3", "w4", "w4"]
    a = rpt.sign_flip_lower_bound(d, weeks, alpha=0.025, draws=5000, seed=7)
    b = rpt.sign_flip_lower_bound(d, weeks, alpha=0.025, draws=5000, seed=7)
    assert a == b and a["clusters"] == 4 and a["lower_bound"] < a["mean"]
    c = rpt.sign_flip_lower_bound(d, weeks, alpha=0.025, draws=5000, seed=8)
    assert c["mean"] == a["mean"]


def test_bootstrap_degenerate_and_small_inputs():
    r = rpt.sign_flip_lower_bound([0.01] * 6, ["w1", "w1", "w2", "w2", "w3", "w3"],
                                  alpha=0.025, draws=100, seed=1)
    assert r["lower_bound"] is None and r["mean"] == pytest.approx(0.01) and "degenerate" in r["reason"]
    # Two weeks, each {+0.04, -0.02}: zero residual spread, positive mean -> no bound, not mean.
    r = rpt.sign_flip_lower_bound([0.04, -0.02, 0.04, -0.02], ["w1", "w1", "w2", "w2"],
                                  alpha=0.025, draws=100, seed=1)
    assert r["lower_bound"] is None and r["mean"] == pytest.approx(0.01) and r["clusters"] == 2
    r = rpt.sign_flip_lower_bound([0.01, 0.02], ["w1", "w1"], alpha=0.025, draws=100, seed=1)
    assert r["lower_bound"] is None and r["mean"] == pytest.approx(0.015)
    r = rpt.sign_flip_lower_bound([], [], alpha=0.025, draws=100, seed=1)
    assert r["mean"] is None and r["lower_bound"] is None


def test_close_family():
    assert rpt.close_family("signal_risk_reduce") == "signal"
    assert rpt.close_family("stop_atr") == "stop"
    assert rpt.close_family("flatten") is None and rpt.close_family(None) is None


# -- CLI ---------------------------------------------------------------------------

def test_main_json_on_the_isolated_db(capsys):
    from data.rule_shadow_store import RuleShadowStore

    st = RuleShadowStore()  # conftest redirects to a temp DB
    st.open_legs([{"study_id": "s2_atr_stop", "arm": arm, "symbol": "AAPL",
                   "source_entry_ts": _entry_ts(0), "source_entry_price": 100.0, "qty": 1.0,
                   "atr_multiple": m, "entry_atr": 2.0, "atr_source": "entry_snapshot"}
                  for arm, m in S2.arms.items()], opened_at=_entry_ts(0))
    assert rpt.main(["--study", "s2_atr_stop", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out[0]["study_id"] == "s2_atr_stop" and out[0]["entries"] == 1
    assert out[0]["results"] is None and out[0]["read_point"] is False
    assert rpt.main([]) == 0
    assert "progress only" in capsys.readouterr().out


def test_never_seen_open_legs_are_marked_at_entry_not_dropped():
    legs = _cohort(SMALL, 24)
    fresh = legs["symbol"] == "S23"  # opened this session: no row seen yet
    legs.loc[fresh, ["status", "net_ret", "close_reason", "exit_cycle_id", "exit_ts", "last_price"]] = [
        "open", None, None, None, None, None]
    rep = rpt.build_report(SMALL, legs, _real(legs), TODAY)
    for arm in ("B", "C"):
        assert rep["results"][arm]["dropped"]["unpriced"] == 0
        assert rep["results"][arm]["pairs"] == 24


def test_underpowered_uses_the_read_point_divergence_count():
    # Read point reached by n and divergence; one divergent pair is unpriced.
    legs = _cohort(SMALL, 24)
    legs.loc[(legs["arm"] == "B") & (legs["symbol"] == "S5"), "net_ret"] = None
    rep = rpt.build_report(SMALL, legs, _real(legs), TODAY)
    assert rep["read_point_reason"] == "planned entries and divergent pairs reached"
    assert rep["results"]["B"]["verdict"] != rpt.VERDICT_UNDERPOWERED


def test_the_first_read_is_frozen_and_reprinted(tmp_path):
    path = tmp_path / "s2_read.json"
    legs = _cohort(SMALL, 10)
    progress = rpt.freeze_or_load_read(SMALL, rpt.build_report(SMALL, legs, _real(legs), TODAY), path)
    assert progress["read_point"] is False and not path.exists()
    legs = _cohort(SMALL, 24)
    first = rpt.freeze_or_load_read(SMALL, rpt.build_report(SMALL, legs, _real(legs), TODAY), path)
    assert path.exists() and first["frozen_read_path"] == str(path)
    # Legs keep moving after the read; the frozen read is what prints.
    moved = _cohort(SMALL, 24, b_shift=-0.05)
    later = rpt.freeze_or_load_read(
        SMALL, rpt.build_report(SMALL, moved, _real(moved), TODAY + timedelta(days=7)), path)
    assert later["results"]["B"]["mean_d"] == pytest.approx(first["results"]["B"]["mean_d"])
    assert later["today_et"] == first["today_et"]
    assert "Frozen read" in rpt.format_report(later)


def test_an_unreadable_frozen_read_is_reported_not_replaced(tmp_path):
    path = tmp_path / "s2_read.json"
    path.write_text("{not json")
    legs = _cohort(SMALL, 24)
    rep = rpt.freeze_or_load_read(SMALL, rpt.build_report(SMALL, legs, _real(legs), TODAY), path)
    assert rep["results"] is None and "frozen_read_error" in rep
    assert path.read_text() == "{not json"


def test_unavailable_inference_is_never_adopt(monkeypatch):
    legs = _cohort(SMALL, 24)
    monkeypatch.setattr(rpt, "sign_flip_lower_bound", lambda d, c, **k: {
        "n": len(d), "mean": 0.02, "lower_bound": None, "clusters": 2,
        "reason": "degenerate spread across week clusters: lower bound unavailable"})
    rep = rpt.build_report(SMALL, legs, _real(legs), TODAY)
    for arm in ("B", "C"):
        r = rep["results"][arm]
        assert r["verdict"] == rpt.VERDICT_KEEP and "inference unavailable" in r["verdict_reason"]
    assert rep["recommended_arm"] is None


def test_unreadable_data_is_not_frozen(tmp_path):
    path = tmp_path / "s2_read.json"
    legs = _cohort(SMALL, 24)
    rep = rpt.freeze_or_load_read(SMALL, rpt.build_report(SMALL, legs, _real(legs), TODAY), path,
                                  data_unavailable="shadow legs unreadable: locked")
    assert not path.exists() and rep["results"] is None and rep["data_unavailable"]
    assert "READ PENDING" in rpt.format_report(rep) and "DATA UNAVAILABLE" in rpt.format_report(rep)


def test_unavailable_agreement_at_the_hard_stop_is_not_frozen(tmp_path):
    path = tmp_path / "s2_read.json"
    legs = _cohort(SMALL, 24)
    rep = rpt.build_report(SMALL, legs, None, TODAY)  # real closes unreadable
    assert rep["read_point"] and rep["shadow_agreement"]["rate"] is None
    out = rpt.freeze_or_load_read(SMALL, rep, path)
    assert not path.exists() and "shadow agreement unavailable" in out["read_pending"]
    assert "READ PENDING" in rpt.format_report(out)
    # Once the data is readable, the next run freezes it.
    ok = rpt.freeze_or_load_read(SMALL, rpt.build_report(SMALL, legs, _real(legs), TODAY), path)
    assert path.exists() and "read_pending" not in ok


def test_main_exits_nonzero_and_freezes_nothing_when_legs_unreadable(monkeypatch, tmp_path, capsys):
    from data import rule_shadow_store as rss

    def boom(self, *a, **k):
        if k.get("strict"):
            raise RuntimeError("database is locked")
        return pd.DataFrame()

    monkeypatch.setattr(rss.RuleShadowStore, "read_frame", boom)
    monkeypatch.setattr(rpt, "frozen_read_path", lambda study: tmp_path / "read.json")
    monkeypatch.setattr(rpt, "weeks_elapsed", lambda study, today: 99.0)  # hard stop reached
    assert rpt.main(["--study", "s2_atr_stop"]) == 2
    assert "DATA UNAVAILABLE" in capsys.readouterr().out
    assert not (tmp_path / "read.json").exists()
