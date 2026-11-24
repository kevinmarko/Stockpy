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



# =============================================================================
# Entry studies (kind="entry", S3)
# =============================================================================

S3 = get_study("s3_entry_rules")
# Small read point so the synthetic book stays readable; same rules/arms as S3.
ENT_TODAY = date(2027, 1, 29)
DAYS = rpt.session_days(S3.start_date, ENT_TODAY)  # 43 sessions over 10 ISO weeks
ENT = replace(S3, planned_days=len(DAYS), min_divergent_weeks=2, min_agreement_entries=5, bootstrap_draws=2000)
W = 0.05


def _flat_spy(days=None, price=100.0):
    """A flat benchmark: every excess return equals the leg's net return."""
    days = days or rpt.session_days(date(2026, 9, 1), date(2027, 6, 1))
    return pd.Series(price, index=pd.to_datetime(days))


def _e_leg(study, arm, day, sym, weight, net, *, status="closed", last_price=None, hold=2.0,
           exit_day=None, last_seen=None):
    ts = pd.Timestamp(f"{day.isoformat()} 10:00", tz="America/New_York").tz_convert("UTC")
    xd = exit_day or day
    x_ts = pd.Timestamp(f"{xd.isoformat()} 11:00", tz="America/New_York").tz_convert("UTC")
    seen = (pd.Timestamp(f"{last_seen.isoformat()} 12:00", tz="America/New_York").tz_convert("UTC")
            if last_seen is not None else None)
    return {
        "study_id": study.study_id, "arm": arm, "symbol": sym, "source_entry_ts": ts, "opened_at": ts,
        "source_entry_price": 100.0, "qty": 2.0, "market_cap": 3e12, "weight": weight,
        "atr_multiple": 2.5, "status": status, "net_ret": net if status == "closed" else None,
        "close_reason": "signal_sell" if status == "closed" else None,
        "exit_cycle_id": f"x-{sym}" if status == "closed" else None,
        "exit_ts": x_ts if status == "closed" else None,
        "exit_price": (100.0 * (1.0 + net)) if (status == "closed" and net is not None) else None,
        "last_price": last_price, "last_seen_at": seen, "holding_days": hold if status == "closed" else None,
    }


def _a_net_e(i: int) -> float:
    return 0.01 * ((i * 7) % 5 - 2)  # -0.02 .. +0.02


def _entry_legs(study=ENT, days=DAYS, *, b_extra=0.02, b_noise=0.005, e_extra=-0.02, a_net=_a_net_e):
    """A: one leg a day. B: A plus an extra, better leg. C and G: identical to A.
    D: A's names at half weight. E: A plus an extra, losing leg. F: A on alternate days only."""
    rows = []
    for i, d in enumerate(days):
        sym, a = f"S{i}", a_net(i)
        rows.append(_e_leg(study, "A", d, sym, W, a))
        rows.append(_e_leg(study, "B", d, sym, W, a))
        rows.append(_e_leg(study, "B", d, f"X{i}", W, b_extra + b_noise * ((i % 3) - 1)))
        rows.append(_e_leg(study, "C", d, sym, W, a))
        rows.append(_e_leg(study, "D", d, sym, W / 2, a))
        rows.append(_e_leg(study, "E", d, sym, W, a))
        rows.append(_e_leg(study, "E", d, f"Y{i}", W, e_extra))
        if i % 2 == 0:
            rows.append(_e_leg(study, "F", d, sym, W, a))
        rows.append(_e_leg(study, "G", d, sym, W, a))
    return pd.DataFrame(rows)


def _decisions(legs, study=ENT, *, extra_live=(), drop_live=()):
    """Live ``taken`` rows mirroring arm A's entries (+ extras, - drops)."""
    out = []
    for leg in legs[legs["arm"] == study.control_arm].to_dict("records"):
        td = leg["source_entry_ts"].tz_convert("America/New_York").date().isoformat()
        if (leg["symbol"], td) in drop_live:
            continue
        out.append({"symbol": leg["symbol"], "trading_date": td, "outcome": "taken",
                    "strategy_id": "main_pipeline"})
    for sym, td in extra_live:
        out.append({"symbol": sym, "trading_date": td, "outcome": "taken", "strategy_id": "main_pipeline"})
    out.append({"symbol": "SKIP", "trading_date": DAYS[0].isoformat(), "outcome": "skipped",
                "strategy_id": "main_pipeline"})  # skipped rows never count
    return pd.DataFrame(out)


def _obs(days=DAYS):
    return {d.isoformat() for d in days}


def _e_report(legs, *, decisions="mirror", study=ENT, today=ENT_TODAY, observed="all", benchmark="flat",
              leg_closes=None):
    """Same-session legs need no stored leg close (entry price -> exit price);
    with no stored history every beta falls back to 1 (counted)."""
    dec = _decisions(legs, study) if isinstance(decisions, str) else decisions
    obs = _obs() if isinstance(observed, str) else observed
    bench = _flat_spy() if isinstance(benchmark, str) else benchmark
    return rpt.build_report(study, legs, None, today, dec, observed_sessions=obs, benchmark=bench,
                            leg_closes={} if leg_closes is None else leg_closes)


# -- helpers -----------------------------------------------------------------------

def test_holm_adjust_step_down_and_unavailable_arms():
    adj = rpt.holm_adjust({"B": 0.001, "C": 0.02, "D": 0.04, "E": 0.5, "F": None})
    assert adj["B"] == pytest.approx(5 * 0.001)  # m = 5: unavailable F stays in the family
    assert adj["C"] == pytest.approx(4 * 0.02)
    assert adj["D"] == pytest.approx(max(4 * 0.02, 3 * 0.04))  # monotone: running max
    assert adj["E"] == pytest.approx(1.0) and adj["F"] is None
    assert rpt.holm_adjust({"B": 0.9, "C": 0.9})["B"] == 1.0  # capped at 1


def test_holm_thresholds_follow_the_step_down_rank():
    pv = {"B": 0.01, "C": 0.001, "D": None, "E": 0.01}
    thr = rpt.holm_thresholds(pv, 0.05)
    assert thr["C"] == pytest.approx(0.05 / 4) and thr["D"] is None
    # B and E tie: one shared order (by name), and both get the stricter threshold.
    assert rpt._holm_order(pv) == ["C", "B", "E"]
    assert thr["B"] == pytest.approx(0.05 / 3) and thr["E"] == pytest.approx(0.05 / 3)
    adj = rpt.holm_adjust(pv)
    assert adj["B"] == adj["E"] == pytest.approx(max(4 * 0.001, 3 * 0.01))


def test_profile_difference_names_the_one_change():
    assert rpt.profile_difference(S3, "B") == "sector cap 2 -> off"
    assert rpt.profile_difference(S3, "C") == "20d run-up cap off -> 0.1"
    assert rpt.profile_difference(S3, "D") == "regime size floor 0.25 -> 0.5"
    assert rpt.profile_difference(S3, "E") == "regime size floor 0.25 -> 1"
    assert rpt.profile_difference(S3, "F") == "regime veto False -> True"
    assert rpt.profile_difference(S3, "G") == "daily entry cap off -> 3"


def test_sign_flip_returns_a_one_sided_p_value_consistent_with_the_bound():
    # 12 week clusters: the raw-sum flip needs enough clusters to reach 0.05
    pos = rpt.sign_flip_lower_bound([0.01 + 0.001 * ((i * 5) % 7) for i in range(48)],
                                    [f"w{i // 4}" for i in range(48)],
                                    alpha=0.05, draws=4000, seed=3)
    assert pos["p_value"] is not None and pos["p_value"] < 0.05 and pos["lower_bound"] > 0
    neg = rpt.sign_flip_lower_bound([-0.01, -0.012, -0.009, -0.011, -0.013, -0.01, -0.012, -0.011],
                                    ["a", "a", "b", "b", "c", "c", "d", "d"],
                                    alpha=0.05, draws=4000, seed=3)
    assert neg["p_value"] > 0.9
    assert rpt.sign_flip_lower_bound([0.01] * 4, ["a", "a", "b", "b"], alpha=0.05, draws=100, seed=1)["p_value"] is None


def test_exact_sign_flip_p_matches_hand_counts():
    # |c| = 1 everywhere: total >= 2 needs >= 3 of 4 effective signs positive -> (4 + 1) / 16.
    assert rpt.exact_sign_flip_p([1.0, 1.0, 1.0, -1.0]) == pytest.approx(5 / 16)
    assert rpt.exact_sign_flip_p([1.0, 1.0, 1.0, 1.0]) == pytest.approx(1 / 16)  # min p = 2^-k
    # zero clusters cannot change the total: they are left out of the enumeration
    assert rpt.exact_sign_flip_p([3.0, 0.0, 1.0, 2.0, 0.0]) == pytest.approx(1 / 8)
    # [3, -1, 2], total 4: only (+,+,+) = 4 and (+,-,+) = 6 reach it -> 2 / 8
    assert rpt.exact_sign_flip_p([3.0, -1.0, 2.0]) == pytest.approx(2 / 8)
    assert rpt.exact_sign_flip_p([0.0, 0.0]) is None


def test_entry_sign_flip_is_exact_up_to_16_clusters_then_monte_carlo():
    import itertools

    import numpy as np

    rng = np.random.default_rng(4)
    d = list(rng.normal(0.001, 0.01, size=30))
    cl = [f"w{i // 3}" for i in range(30)]  # 10 clusters
    r = rpt.entry_sign_flip_test(d, cl, alpha=0.05, draws=500, seed=1)
    sums = pd.Series(d).groupby(pd.Series(cl)).sum().to_numpy()
    brute = sum(1 for s in itertools.product((-1, 1), repeat=10) if np.dot(s, sums) >= sums.sum() - 1e-15) / 1024
    assert r["p_method"] == "exact" and r["p_value"] == pytest.approx(brute)
    assert r["min_p"] == pytest.approx(2 ** -10) and r["nonzero_clusters"] == 10
    big = rpt.entry_sign_flip_test(list(rng.normal(0, 0.01, 60)), [f"w{i // 3}" for i in range(60)],
                                   alpha=0.05, draws=500, seed=1)
    assert big["p_method"] == "monte_carlo" and big["min_p"] == pytest.approx(1 / 501)
    none = rpt.entry_sign_flip_test([0.0] * 6, ["a", "a", "b", "b", "c", "c"], alpha=0.05, draws=100, seed=1)
    assert none["p_value"] is None and "no non-zero" in none["reason"]


def test_session_days_skip_weekends_and_are_bounded():
    days = rpt.session_days(date(2026, 11, 25), date(2026, 12, 2))
    assert all(d.weekday() < 5 for d in days) and days[0] == date(2026, 11, 25) and days[-1] < date(2026, 12, 2)
    assert rpt.session_days(date(2026, 12, 2), date(2026, 12, 2)) == []


# -- progress ----------------------------------------------------------------------

def test_entry_progress_only_before_the_read_point():
    days = DAYS[:8]
    legs = _entry_legs(days=days)
    rep = _e_report(legs, today=days[-1] + pd.Timedelta(days=1).to_pytimedelta(), observed=_obs(days))
    assert rep["kind"] == "entry" and rep["read_point"] is False
    assert rep["results"] is None and rep["recommended_arm"] is None
    assert rep["divergent_days_per_arm"]["C"] == 0 and rep["divergent_days_per_arm"]["B"] == len(days)
    assert rep["divergent_weeks_per_arm"]["B"] == len({rpt._week_key(d) for d in days})
    blob = json.dumps(rep, default=str)
    for word in ("mean_d", "lower_bound", "verdict", "p_holm"):
        assert word not in blob
    text = rpt.format_report(rep)
    assert "progress only" in text and "mean D" not in text and "[regime veto False -> True]" in text


def test_legs_entered_today_are_left_out_of_the_read():
    legs = _entry_legs()
    extra = pd.DataFrame([_e_leg(ENT, "A", ENT_TODAY, "TODAYSYM", W, 0.5)])
    rep = _e_report(pd.concat([legs, extra], ignore_index=True), observed=_obs() | {ENT_TODAY.isoformat()})
    assert rep["legs_entered_today_excluded"] == 1 and rep["sessions"] == len(DAYS)
    assert "TODAYSYM" not in json.dumps(rep["shadow_agreement"])


# -- the read ----------------------------------------------------------------------

def test_entry_read_adopts_the_clear_winner_and_keeps_the_rest():
    legs = _entry_legs()
    rep = _e_report(legs)
    assert rep["read_point"] and rep["read_point_reason"] == "planned observed sessions reached"
    assert rep["shadow_agreement"]["rate"] == pytest.approx(1.0)
    res = rep["results"]
    b = res["B"]
    assert b["verdict"] == rpt.VERDICT_ADOPT and b["holm_reject"] and b["drawdown_ok"] is True
    assert b["mean_d"] > 0 and b["p_holm"] >= b["p_value"]
    # Every one of B's 10 weeks is positive: the exact p is the smallest attainable, 2^-10.
    assert b["p_method"] == "exact" and b["p_value"] == pytest.approx(2 ** -10)
    assert b["p_holm"] == pytest.approx(6 * b["p_value"])  # B has the smallest p; 6 treatment arms
    assert b["lower_bound_note"] == rpt.LOWER_BOUND_NOTE
    assert rep["recommended_arm"] == "B"
    # C and G are identical to A: no divergent week -> NOT_MEASURED, never ADOPT or KEEP.
    for arm in "CG":
        assert res[arm]["verdict"] == rpt.VERDICT_NOT_MEASURED and res[arm]["divergent_weeks"] == 0, arm
    # E adds losing legs: KEEP. F skips days: KEEP. D halves A's weights, and A's
    # weekly sums are mostly exactly 0 here, so D has 4 non-zero weeks: its smallest
    # attainable p (1/16) is above its Holm threshold -> NOT_MEASURED.
    for arm in "EF":
        assert res[arm]["verdict"] == rpt.VERDICT_KEEP, arm
    assert res["D"]["verdict"] == rpt.VERDICT_NOT_MEASURED and res["D"]["nonzero_week_clusters"] <= 4
    assert "smallest attainable p" in res["D"]["verdict_reason"]
    assert res["E"]["mean_d"] < 0 and res["E"]["holm_reject"] is False
    text = rpt.format_report(rep)
    assert "Holm-adjusted p" in text and "verdict: ADOPT" in text and "Recommended arm: B" in text
    assert "unadjusted display bound, not the test" in text


def _series(days, prices):
    return pd.Series(list(prices), index=pd.to_datetime(list(days)))


def _book_inputs(sym_prices, spy_prices, days, today):
    spy = rpt.StoredCloses(_series(days, spy_prices), today)
    sym = rpt.StoredCloses(_series(days, sym_prices), today)
    cal = rpt.session_days(days[0], today)
    return sym, spy, cal, {d: i for i, d in enumerate(cal)}, cal[-1]


def test_leg_book_is_daily_mark_to_market_minus_beta_times_spy():
    days = DAYS[:6]
    sym, spy, cal, pos, last = _book_inputs([100, 102, 101, 104, 103, 105], [400, 404, 402, 406, 406, 410],
                                             days, DAYS[6])
    leg = _e_leg(ENT, "B", days[1], "X", 0.05, None, exit_day=days[3])
    leg.update(source_entry_price=101.0, exit_price=103.0, net_ret=103.0 / 101.0 - 1.0 - 0.002)
    b = rpt._leg_book(leg, sym, spy, 1.5, cal, pos, last)
    assert b["unmeasured"] is None and b["span"] == list(days[1:4]) and not b["mtm"]
    w = 0.05
    exp1 = w * ((102 / 101 - 1) - 1.5 * (404 / 400 - 1))           # entry price -> close
    exp2 = w * ((101 / 102 - 1) - 1.5 * (402 / 404 - 1))           # close -> close
    exp3 = w * ((103 / 101 - 1) - 1.5 * (406 / 402 - 1)) + w * (-0.002)  # close -> exit price, + cost
    assert b["values"][days[1]] == pytest.approx(exp1)
    assert b["values"][days[2]] == pytest.approx(exp2)
    assert b["values"][days[3]] == pytest.approx(exp3)


def test_divergent_day_compares_symbol_and_weight_sets():
    d = DAYS[2]
    same = {"A": [_e_leg(ENT, "A", d, "X", 0.05, 0.0)], "C": [_e_leg(ENT, "C", d, "X", 0.05, 0.01)]}
    assert rpt._day_set(same["A"]) == rpt._day_set(same["C"])  # returns differ, decisions do not
    diff_w = [_e_leg(ENT, "D", d, "X", 0.025, 0.0)]
    assert rpt._day_set(same["A"]) != rpt._day_set(diff_w)  # a weight-only difference IS divergence
    assert rpt._day_set([]) == rpt._day_set([])


def test_unmeasurable_legs_are_excluded_and_counted_never_zero():
    days = DAYS[:4]
    sym, spy, cal, pos, last = _book_inputs([100, 101, 102, 103], [400] * 4, days, DAYS[4])
    row_lost = _e_leg(ENT, "B", days[1], "L", W, None, status="row_lost")
    no_weight = _e_leg(ENT, "B", days[1], "N", None, 0.03)
    for leg in (row_lost, no_weight):
        b = rpt._leg_book(leg, sym, spy, 1.0, cal, pos, last)
        assert b["unmeasured"] and b["values"] == {}
    rx = [{"key": ("L", days[1]), "sym": "L", "wkey": W, "beta": None, "beta_fallback": True,
           "book": rpt._leg_book(row_lost, sym, spy, 1.0, cal, pos, last)}]
    out = rpt._paired_book(rx, [], list(days[1:]))
    assert out["legs"] == 0 and out["legs_unmeasured"] == 1 and set(out["d"]) == {0.0}


def test_open_legs_are_marked_at_the_last_completed_session_close_not_todays_bar():
    days = DAYS[:6]
    today = days[5]
    # A stored bar dated today (a partial intraday bar) is ignored.
    sym = rpt.StoredCloses(_series(days, [100, 101, 103, 102, 104, 150]), today)
    spy = rpt.StoredCloses(_series(days, [400] * 6), today)
    assert sym.last == days[4] and sym.get(today) is None
    cal = rpt.session_days(days[0], today)
    pos = {d: i for i, d in enumerate(cal)}
    leg = _e_leg(ENT, "B", days[1], "O", W, None, status="open", last_price=999.0)
    leg["source_entry_price"] = 100.5
    b = rpt._leg_book(leg, sym, spy, 1.0, cal, pos, cal[-1])
    assert b["mtm"] and b["span"][-1] == days[4] and not b["pending"]
    gross = sum(b["values"].values()) / W
    from execution.rule_shadow import leg_returns

    _g, net = leg_returns(100.5, 104.0, qty=2.0, market_cap=3e12)
    # Daily simple returns 100.5 -> 101 -> 103 -> 102 -> 104 plus the round-trip cost (last_price unused).
    daily = (101 / 100.5 - 1) + (103 / 101 - 1) + (102 / 103 - 1) + (104 / 102 - 1)
    assert gross == pytest.approx(daily + (net - (104 / 100.5 - 1)))
    # A closed leg that exits today is still marked at the last completed close.
    closed_today = _e_leg(ENT, "B", days[1], "O", W, 0.4, exit_day=today)
    bt = rpt._leg_book(closed_today, sym, spy, 1.0, cal, pos, cal[-1])
    assert bt["mtm"] and bt["span"][-1] == days[4]


def test_a_losing_week_beyond_1_5x_controls_blocks_adopt():
    # A never loses a week (loss 0); B wins every other week but has one losing week.
    days = rpt.session_days(ENT.start_date, date(2027, 2, 26))
    legs = _entry_legs(days=days, a_net=lambda i: 0.01)
    bad_week = rpt._week_key(days[20])
    rows = []
    for i, d in enumerate(days):
        if rpt._week_key(d) == bad_week:  # B's extra leg loses that week
            rows.append(_e_leg(ENT, "B", d, f"X{i}", W, -0.01))
        else:
            rows.append(_e_leg(ENT, "B", d, f"X{i}", W, 0.04 + 0.002 * (i % 3)))
    legs = legs[~((legs["arm"] == "B") & legs["symbol"].str.startswith("X"))]
    legs = pd.concat([legs, pd.DataFrame(rows)], ignore_index=True)
    rep = _e_report(legs, today=date(2027, 2, 26), observed=_obs(days))
    b = rep["results"]["B"]
    assert b["holm_reject"] is True and b["drawdown_ok"] is False and b["worst_week_d"] < 0
    assert b["verdict"] == rpt.VERDICT_KEEP and "drawdown rule fails" in b["verdict_reason"]
    assert rep["recommended_arm"] is None


def test_drawdown_limit_is_1_5x_the_controls_worst_losing_week():
    # Control loses a lot in one week; a smaller extra loss for B stays inside 1.5x.
    days = DAYS
    legs = _entry_legs(days=days, a_net=lambda i: -0.03 if i < 5 else 0.01)  # A's first week loses
    rep = _e_report(legs)
    b = rep["results"]["B"]
    assert b["worst_week_control_r"] < 0 and b["worst_week_d"] > 0  # B's D never loses a week
    assert b["drawdown_ok"] is True
    # E loses 5% x 2% = 0.1% a day -> ~0.5%/week of D; A's worst week is ~0.7% -> within 1.5x.
    assert rep["results"]["E"]["drawdown_ok"] is True


# -- agreement ---------------------------------------------------------------------

def test_agreement_is_the_jaccard_of_a_entries_and_live_taken():
    legs = _entry_legs()
    n = len(DAYS)
    live_drop = {("S0", DAYS[0].isoformat())}
    rep = _e_report(legs, decisions=_decisions(legs, extra_live=[("ZZZ", DAYS[1].isoformat())], drop_live=live_drop))
    ag = rep["shadow_agreement"]
    assert (ag["live_taken"], ag["shadow_entries"]) == (n, n)  # -1 drop, +1 extra live
    assert (ag["only_live"], ag["only_shadow"]) == (1, 1)
    assert ag["matches"] == n - 1 and ag["comparable"] == n + 1
    assert ag["rate"] == pytest.approx((n - 1) / (n + 1))


def test_low_agreement_makes_every_verdict_shadow_invalid():
    legs = _entry_legs()
    other = [(f"Q{i}", d.isoformat()) for i, d in enumerate(DAYS)]
    dec = _decisions(legs.iloc[0:0].assign(), extra_live=other)  # live entered other names
    rep = _e_report(legs, decisions=dec)
    assert rep["shadow_agreement"]["rate"] == pytest.approx(0.0)
    assert {r["verdict"] for r in rep["results"].values()} == {rpt.VERDICT_SHADOW_INVALID}
    assert rep["recommended_arm"] is None


def test_too_few_live_entries_means_no_verdict_and_no_freeze(tmp_path):
    legs = _entry_legs()
    dec = _decisions(legs).head(3)
    rep = _e_report(legs, decisions=dec)
    assert rep["shadow_agreement"]["rate"] is None and "live taken entries" in rep["shadow_agreement"]["reason"]
    assert all(r["verdict"] is None for r in rep["results"].values())
    path = tmp_path / "s3_read.json"
    out = rpt.freeze_or_load_read(ENT, rep, path)
    assert not path.exists() and "shadow agreement unavailable" in out["read_pending"]
    assert "READ PENDING" in rpt.format_report(out)


def test_unreadable_decisions_mean_agreement_unavailable_and_no_freeze(tmp_path):
    legs = _entry_legs()
    rep = _e_report(legs, decisions=None)
    assert rep["shadow_agreement"]["rate"] is None and "unreadable" in rep["shadow_agreement"]["reason"]
    path = tmp_path / "s3_read.json"
    rpt.freeze_or_load_read(ENT, rep, path)
    assert not path.exists()
    # Unreadable data: never frozen, results withheld, exit-2 marker set.
    full = rpt.freeze_or_load_read(ENT, _e_report(legs), path, data_unavailable="shadow legs unreadable: locked")
    assert not path.exists() and full["results"] is None and full["data_unavailable"]
    text = rpt.format_report(full)
    assert "DATA UNAVAILABLE" in text and "READ PENDING" in text


def test_the_entry_read_is_frozen_once_and_reprinted(tmp_path):
    legs = _entry_legs()
    path = tmp_path / "s3_read.json"
    first = rpt.freeze_or_load_read(ENT, _e_report(legs), path)
    assert path.exists() and first["frozen_read_path"] == str(path)
    worse = _entry_legs(b_extra=-0.05)
    later = rpt.freeze_or_load_read(ENT, _e_report(worse), path)
    assert later["results"]["B"]["mean_d"] == pytest.approx(first["results"]["B"]["mean_d"])
    assert "Frozen read" in rpt.format_report(later) and "verdict: ADOPT" in rpt.format_report(later)


# -- hard stop and degenerate input ---------------------------------------------------

def test_hard_stop_without_enough_divergent_weeks_is_not_measured():
    study = replace(ENT, hard_stop_weeks=1, min_divergent_weeks=1000, planned_days=1000)
    legs = _entry_legs(study)
    rep = _e_report(legs, study=study, decisions=_decisions(legs, study))
    assert rep["read_point"] and rep["read_point_reason"] == "hard stop reached"
    assert {r["verdict"] for r in rep["results"].values()} == {rpt.VERDICT_NOT_MEASURED}
    assert rep["recommended_arm"] is None


def test_an_empty_ledger_never_adopts(tmp_path):
    study = replace(ENT, hard_stop_weeks=1)
    rep = _e_report(pd.DataFrame(), study=study, decisions=pd.DataFrame(columns=["symbol"]))
    assert rep["read_point"]
    assert all(r["verdict"] != rpt.VERDICT_ADOPT for r in (rep["results"] or {}).values())
    assert rep["recommended_arm"] is None
    # Hard stop + too few live entries: every arm NOT_MEASURED, and the read may freeze.
    assert {r["verdict"] for r in rep["results"].values()} == {rpt.VERDICT_NOT_MEASURED}
    assert rpt.read_pending_reason(rep) is None
    out = rpt.freeze_or_load_read(study, rep, tmp_path / "s3_read.json")
    assert (tmp_path / "s3_read.json").exists() and out.get("read_pending") is None


def test_exit_study_report_is_unchanged_by_the_entry_branch():
    legs = _cohort(SMALL, 24)
    rep = rpt.build_report(SMALL, legs, _real(legs), TODAY)
    assert "kind" not in rep and "sessions" not in rep
    assert "pairs" in rep["results"]["B"] and "verdict" in rep["results"]["B"]
    assert rpt.format_report(rep).startswith("S2:")


def test_load_entry_decisions_strict_failure_is_unavailable_and_missing_log_is_empty(monkeypatch):
    from data import entry_decision_store as eds

    class Boom:
        def __init__(self, *a, **k):
            pass

        def read_frame(self, *a, **k):
            raise RuntimeError("database is locked")

    monkeypatch.setattr(eds, "EntryDecisionStore", Boom)
    df, err = rpt._load_entry_decisions(date(2026, 11, 25))
    assert df is None and "unreadable" in err and "locked" in err

    class Missing(Boom):
        def read_frame(self, *a, **k):
            raise RuntimeError("(sqlite3.OperationalError) no such table: entry_decisions")

    monkeypatch.setattr(eds, "EntryDecisionStore", Missing)
    df, err = rpt._load_entry_decisions(date(2026, 11, 25))
    assert err is None and df is not None and df.empty


def test_main_entry_study_json_on_the_isolated_db(capsys):
    from data.entry_decision_store import EntryDecision, EntryDecisionRecorder, EntryDecisionStore

    from data.rule_shadow_store import RuleShadowStore

    RuleShadowStore()._ensure_table()  # an empty legs table so the strict legs read succeeds
    st = EntryDecisionStore()  # conftest redirects to a temp DB
    rec = EntryDecisionRecorder("c1", pd.Timestamp("2026-11-25 15:00", tz="UTC").to_pydatetime())
    rec.record(EntryDecision("AAA", "taken", "submitted"))
    st.write_cycle(rec)
    assert rpt.main(["--study", "s3_entry_rules", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out[0]["study_id"] == "s3_entry_rules" and out[0]["kind"] == "entry"
    assert out[0]["read_point"] is False and out[0]["results"] is None
    assert out[0]["shadow_agreement"]["live_taken"] <= 1


# -- Fable fixes -------------------------------------------------------------------

def test_p_value_is_calibrated_under_the_null():
    import numpy as np

    rng = np.random.default_rng(11)
    clusters = [f"w{c}" for c in range(12) for _ in range(5)]
    rejects05 = rejects01 = trials = 0
    for k in range(400):
        # True mean 0 (the sample mean is NOT forced to 0), with week effects.
        d = rng.normal(0.0, 0.01, size=len(clusters)) + rng.normal(0.0, 0.0015, size=12).repeat(5)
        r = rpt.sign_flip_lower_bound(list(d), clusters, alpha=0.05, draws=300, seed=k)
        trials += 1
        rejects05 += r["p_value"] <= 0.05
        rejects01 += r["p_value"] <= 0.01
    # 400 trials: the standard error of a 5% rate is ~1.1 points.
    assert rejects05 / trials <= 0.065, rejects05 / trials
    assert rejects01 / trials <= 0.02, rejects01 / trials


def test_raw_flip_p_differs_from_the_centred_version_on_a_skewed_example():
    d = [0.001] * 20 + [0.05, -0.02, 0.0, 0.003] * 5
    clusters = [f"w{i // 4}" for i in range(len(d))]
    r = rpt.sign_flip_lower_bound(d, clusters, alpha=0.05, draws=4000, seed=5)
    import numpy as np

    arr = np.asarray(d)
    mean = arr.mean()
    resid = pd.Series(arr - mean).groupby(pd.Series(clusters)).sum().to_numpy()
    signs = np.random.default_rng(5).choice(np.array([-1.0, 1.0]), size=(4000, len(resid)))
    centred_p = (1 + np.count_nonzero((signs * resid[None, :]).sum(axis=1) / len(d) >= mean)) / 4001
    assert r["p_value"] != pytest.approx(centred_p, abs=1e-9)
    # the display bound is still the centred one: unchanged for S2
    assert r["lower_bound"] < r["mean"]


def _rec(leg, book, w=W):
    sym = str(leg["symbol"]).upper()
    d = leg["source_entry_ts"].tz_convert("America/New_York").date()
    return {"key": (sym, d), "sym": sym, "wkey": w, "beta": 1.0, "beta_fallback": False, "book": book}


def test_missing_leg_close_drops_that_leg_day_from_both_books():
    days = DAYS[:5]
    today = DAYS[5]
    closes = {"X": _series(days, [100, 101, 102, 103, 104]), "Y": _series([days[0], days[1], days[3], days[4]],
                                                                          [50, 51, 52, 53])}
    spy = rpt.StoredCloses(_series(days, [400] * 5), today)
    cal = rpt.session_days(days[0], today)
    pos = {d: i for i, d in enumerate(cal)}

    def rec(arm, sym, w):
        leg = _e_leg(ENT, arm, days[1], sym, w, 0.0, exit_day=days[4])
        leg["source_entry_price"] = float(closes[sym].iloc[0])
        sc = rpt.StoredCloses(closes[sym], today)
        return _rec(leg, rpt._leg_book(leg, sc, spy, 1.0, cal, pos, cal[-1]), w)

    a = [rec("A", "X", W), rec("A", "Y", W)]
    x = [rec("B", "X", W), rec("B", "Y", W), rec("B", "X2" if False else "X", 2 * W)]
    # Y has no close on days[2] (inside its stored range): its days[2] and days[3]
    # returns are unmeasurable and are dropped from BOTH books, counted.
    assert a[1]["book"]["dropped"] == {days[2], days[3]} and not a[1]["book"]["pending"]
    out = rpt._paired_book(x, a, list(days[1:]))
    assert out["leg_days_dropped"] == 4  # Y's two leg-days, in each book
    assert out["lost_share_arm"] == pytest.approx(0.0)  # B's only divergent leg is the 2W X leg
    assert out["divergent_legs"] == 1


def test_unmeasured_pairs_are_counted_in_the_report():
    legs = _entry_legs()
    mask = (legs["arm"] == "B") & (legs["symbol"] == "S3")
    legs.loc[mask, ["status", "net_ret"]] = ["row_lost", None]
    rep = _e_report(legs)
    assert rep["results"]["B"]["legs_unmeasured"] == 1
    assert rep["results"]["C"]["legs_unmeasured"] == 0
    assert rep["book"]["legs_unmeasured"]["B"] == 1
    # with no stored history every beta fell back to 1, and that is counted
    assert rep["results"]["B"]["beta_fallback"] == rep["results"]["B"]["legs"] + 1


# -- wave-1 statistics fixes (S3) ------------------------------------------------------

def _spy(prices: dict) -> pd.Series:
    return pd.Series(list(prices.values()), index=pd.to_datetime(list(prices)))


def test_beta_is_estimated_before_entry_and_shrunk_toward_one():
    import numpy as np

    rng = np.random.default_rng(3)
    hist = rpt.session_days(date(2026, 3, 2), date(2026, 11, 25))
    m = rng.normal(0.0, 0.01, len(hist))
    spy_c = 400 * np.cumprod(1 + m)
    sym_c = 100 * np.cumprod(1 + 1.8 * m + rng.normal(0, 0.001, len(hist)))
    today = date(2026, 12, 1)
    spy = rpt.StoredCloses(_series(hist, spy_c), today)
    sym = rpt.StoredCloses(_series(hist, sym_c), today)
    beta, se2 = rpt.estimate_beta(sym, spy, date(2026, 11, 25))
    assert beta == pytest.approx(1.8, abs=0.03) and 0 < se2 < 1e-3
    # Strictly before the entry session: a crash on the entry day does not move it.
    sym_c2 = sym_c.copy()
    sym_c2[-1] *= 0.5
    sym2 = rpt.StoredCloses(_series(hist, sym_c2), today)
    assert rpt.estimate_beta(sym2, spy, hist[-1]) == pytest.approx(rpt.estimate_beta(sym, spy, hist[-1]))
    # Fewer than 60 returns: no beta (the book uses 1 and counts the fallback).
    short = rpt.StoredCloses(_series(hist[-40:], sym_c[-40:]), today)
    assert rpt.estimate_beta(short, spy, date(2026, 11, 25)) is None


def test_vasicek_shrinks_toward_the_books_own_mean_beta_not_toward_one():
    # A high-beta book: every raw beta near 1.5, one noisy outlier.
    raw = {i: (1.5 + 0.05 * ((i % 5) - 2), 0.01) for i in range(12)}
    raw[99] = (3.0, 1.0)  # very noisy: pulled hard toward the book's mean
    raw[100] = None
    out = rpt.vasicek_betas(raw)
    mean = sum(v[0] for v in raw.values() if v) / 13
    assert out[100] is None
    assert abs(out[99] - mean) < abs(3.0 - mean) and out[99] > 1.4  # toward ~1.6, not toward 1
    assert all(abs(out[i] - raw[i][0]) < 0.05 for i in range(12))  # precise betas barely move
    # Too few legs for a cross-section: raw betas are kept.
    few = {i: (1.5, 0.5) for i in range(rpt.BETA_VASICEK_MIN_LEGS - 1)}
    assert rpt.vasicek_betas(few) == {i: 1.5 for i in few}


def test_pending_closes_only_while_the_last_stored_bar_is_fresh():
    today = DAYS[10]
    fresh = rpt.StoredCloses(_series(DAYS[:9], [100] * 9), today)  # last bar 1 session before the last
    assert fresh.missing_kind(DAYS[9]) == "pending"
    assert fresh.missing_kind(DAYS[3]) == "gap"  # inside the stored range: final
    stale = rpt.StoredCloses(_series(DAYS[:4], [100] * 4), today)  # bars stopped 6 sessions ago
    assert stale.missing_kind(DAYS[9]) == "gap"  # never pends forever
    assert rpt.StoredCloses(None, today).missing_kind(DAYS[9]) == "gap"


def test_benchmark_gaps_and_pending_closes_keep_the_read_honest(tmp_path):
    legs = _entry_legs()
    multi = [_e_leg(ENT, arm, DAYS[3], "G", W, 0.01, exit_day=DAYS[6]) for arm in ("A", "B")]
    legs = pd.concat([legs, pd.DataFrame(multi)], ignore_index=True)
    g_closes = {"G": _series(DAYS, [100.0] * len(DAYS))}
    # SPY's last stored bar is the day before the last completed session: pending.
    rep = _e_report(legs, benchmark=_flat_spy(DAYS[:-1]), leg_closes=g_closes)
    assert rep["results"] is None and "not stored yet" in rep["benchmark_unavailable"]
    out = rpt.freeze_or_load_read(ENT, rep, tmp_path / "r.json")
    assert not (tmp_path / "r.json").exists() and "benchmark unavailable" in out["read_pending"]
    assert "BENCHMARK UNAVAILABLE" in rpt.format_report(out)
    none = _e_report(legs, benchmark=None)
    assert none["results"] is None and "no stored SPY closes" in none["benchmark_unavailable"]
    no_legs = rpt.build_report(ENT, legs, None, ENT_TODAY, _decisions(legs), observed_sessions=_obs(),
                               benchmark=_flat_spy(), leg_closes=None)
    assert no_legs["results"] is None and "stored closes unavailable" in no_legs["benchmark_unavailable"]
    # A SPY gap inside the stored range is final: that session is dropped for every leg, counted.
    holey = _flat_spy().drop(pd.Timestamp(DAYS[5]))
    rep2 = _e_report(legs, benchmark=holey, leg_closes=g_closes)
    assert rep2["results"] is not None
    assert rep2["results"]["B"]["leg_days_dropped"] > 0


def test_market_drift_and_high_beta_are_not_an_arm_edge():
    """An arm that only adds high-beta long exposure (zero rule edge) in a steady
    up market: unadjusted it looks like an edge; the beta-adjusted book does not."""
    import numpy as np

    rng = np.random.default_rng(5)
    hist = rpt.session_days(date(2026, 4, 1), date(2027, 3, 31))
    i0 = hist.index(ENT.start_date)
    m = rng.normal(0.003, 0.004, len(hist))  # a steady, low-volatility up market
    spy = _series(hist, 400 * np.cumprod(1 + m))
    closes, rows = {}, []
    for i, d in enumerate(DAYS):
        sym = f"X{i}"
        c = 100 * np.cumprod(1 + 1.5 * m + rng.normal(0, 0.002, len(hist)))
        closes[sym] = _series(hist, c)
        x = hist[i0 + i + 10]
        leg = _e_leg(ENT, "B", d, sym, W, 0.0, exit_day=x)
        e = i0 + i
        leg.update(source_entry_price=float(c[e - 1]), exit_price=float(c[e + 10]),
                   net_ret=float(c[e + 10] / c[e - 1] - 1 - 0.002))
        rows.append(leg)
    for i, d in enumerate(DAYS):
        rows.append(_e_leg(ENT, "A", d, f"S{i}", W, float(m[i0 + i])))  # a same-session leg that moves with SPY
    legs = pd.DataFrame(rows)
    today = hist[i0 + len(DAYS) + 12]
    adj = _e_report(legs, benchmark=spy, leg_closes=closes, today=today)["results"]["B"]
    raw = _e_report(legs, benchmark=_flat_spy(hist), leg_closes=closes, today=today)["results"]["B"]
    assert raw["mean_d"] > 5e-4 and raw["holm_reject"]  # unadjusted: drift x beta looks like an edge
    assert not adj["holm_reject"] and adj["verdict"] != rpt.VERDICT_ADOPT and adj["beta_fallback"] == 0


NULL_SCENARIOS = {
    "beta 1.3 + drift": dict(beta_mean=1.3, mu=0.0008, style_sd=0.0, p_entry=0.25),
    "style 0.8%/day, 50% entry days": dict(beta_mean=1.0, mu=0.0, style_sd=0.008, p_entry=0.5),
    "beta 1.3 + style + drift + 50% entry days": dict(beta_mean=1.3, mu=0.0008, style_sd=0.008, p_entry=0.5),
}


def _null_rates(n_trials, seed, *, beta_mean, mu, style_sd, p_entry, cost=0.0):
    """Family ADOPT rate and raw per-arm rejection at 5% of the real entry read
    on zero-edge books, in the reviewer's design: each leg its own symbol with
    daily log return beta x market + style + 2% idio (beta ~ N(beta_mean, 0.3)),
    intraday entry and exit, 10-20 session holds, 60 read sessions;
    B = A + 0-3 extra legs on an entry day, D = 2x A's weight, E = 4x, G = A
    without the legs beyond 3 a day, C and F = A.

    Zero edge means a zero expected NET simple return beyond beta x SPY's: the
    log returns carry the -sigma^2/2 compensator and the default cost is 0.
    Without the compensator every leg earns +sigma^2/2 a day (+0.02%/day at 2%
    idio vol); with a cost and zero gross edge every leg loses the cost. Either
    is a real edge for an arm that holds more (or fewer) legs than A, and the
    test rightly detects it: ``cost=0.002`` makes G (fewer legs, less cost) a
    true winner. The documented table shows both."""
    import numpy as np

    study = replace(S3, bootstrap_draws=200, min_agreement_entries=1)
    cal = rpt.session_days(date(2026, 4, 1), date(2027, 8, 1))
    i0 = cal.index(S3.start_date)
    read = cal[i0:i0 + 60]
    today = cal[i0 + 90]
    T = len(cal)
    stamps = [pd.Timestamp(f"{d.isoformat()} 10:00", tz="America/New_York").tz_convert("UTC") for d in cal]
    observed = {d.isoformat() for d in read}

    def stored(c):  # a StoredCloses without the pandas round trip (keeps the test fast)
        sc = rpt.StoredCloses(None, today)
        sc.closes = {cal[k]: float(c[k]) for k in range(T) if cal[k] < today}
        sc.dates = sorted(sc.closes)
        sc.last = sc.dates[-1]
        return sc

    rng = np.random.default_rng(seed)
    arms = ("B", "D", "E", "G")
    raw = dict.fromkeys(arms, 0)
    family = 0
    for _ in range(n_trials):
        mkt = rng.normal(mu, 0.01, T)
        sty = rng.normal(0.0, style_sd, T)
        spy = stored(100.0 * np.exp(np.cumsum(mkt - 0.5 * 0.01 ** 2)))  # E[simple] = mu
        closes, rows, dec = {}, [], []

        def leg(i):
            sym = f"S{len(closes)}"
            b = rng.normal(beta_mean, 0.3)
            # E[exp(lr)] = exp(b * mu): beta x SPY's expected return, nothing more.
            comp = 0.5 * (style_sd ** 2 + 0.02 ** 2) + 0.5 * (b * b - b) * 0.01 ** 2
            lr = b * (mkt - 0.5 * 0.01 ** 2) + sty + rng.normal(0.0, 0.02, T) - comp
            c = 100.0 * np.exp(np.cumsum(lr))
            closes[sym] = stored(c)
            e, j = i0 + i, min(i0 + i + int(rng.integers(10, 21)), T - 1)
            return sym, e, j, c[e - 1] * np.exp(rng.random() * lr[e]), c[j - 1] * np.exp(rng.random() * lr[j])

        def row(arm, sym, e, j, p0, px, w):
            rows.append({"study_id": study.study_id, "arm": arm, "symbol": sym, "source_entry_ts": stamps[e],
                         "opened_at": stamps[e], "source_entry_price": p0, "qty": 1.0, "market_cap": 3e12,
                         "weight": w, "status": "closed", "net_ret": px / p0 - 1.0 - cost, "exit_price": px,
                         "exit_ts": stamps[j] + pd.Timedelta(hours=2)})

        for i in range(len(read)):
            if rng.random() >= p_entry:
                continue
            a_legs = [leg(i) for _ in range(int(rng.integers(1, 7)))]
            for k, lg in enumerate(a_legs):
                for arm in "ABCF":
                    row(arm, *lg, 0.02)
                row("D", *lg, 0.04)
                row("E", *lg, 0.08)
                if k < 3:
                    row("G", *lg, 0.02)
                dec.append({"symbol": lg[0], "trading_date": cal[lg[1]].isoformat(), "outcome": "taken",
                            "strategy_id": "main_pipeline"})
            for _ in range(int(rng.integers(0, 4))):
                row("B", *leg(i), 0.02)
        res = rpt.build_report(study, pd.DataFrame(rows), None, today, pd.DataFrame(dec),
                               observed_sessions=observed, benchmark=spy, leg_closes=closes)["results"]
        family += any(r["verdict"] == rpt.VERDICT_ADOPT for r in res.values())
        for a in arms:
            raw[a] += res[a]["p_value"] is not None and res[a]["p_value"] <= 0.05
    return family / n_trials, {a: raw[a] / n_trials for a in arms}


@pytest.mark.parametrize("scenario", sorted(NULL_SCENARIOS))
def test_null_rejection_under_beta_style_and_drift(scenario):
    """The reviewer's harder nulls (zero rule edge) through the real read: the
    calendar-time, beta-adjusted book keeps the family ADOPT rate and the raw
    per-arm 5% rejection near nominal. Seeded and small (fast); the 400-trial
    run behind the documented rates is the ``slow`` test below."""
    family, raw = _null_rates(60, 11, **NULL_SCENARIOS[scenario])
    assert family <= 0.06, family
    assert max(raw.values()) <= 0.12, raw  # 60 trials: ~3 sigma above 5%


@pytest.mark.slow
@pytest.mark.parametrize("scenario", sorted(NULL_SCENARIOS))
def test_null_rejection_under_beta_style_and_drift_400_trials(scenario):
    # The run behind the documented table. At 400 trials one 5% rate has a
    # binomial SE of 1.1 points, so the bound is 5% + ~2.7 SE: the highest
    # seeded rate here is G's 7.2%; 1,500 trials put G at 5.1-5.9%.
    family, raw = _null_rates(400, 7, **NULL_SCENARIOS[scenario])
    assert family <= 0.06, family
    assert max(raw.values()) <= 0.08, raw


def test_only_observed_sessions_count():
    legs = _entry_legs()
    gap = DAYS[10:16]  # the study did not run these sessions
    obs = _obs([d for d in DAYS if d not in set(gap)])
    study = replace(ENT, planned_days=len(DAYS) - len(gap))
    rep = _e_report(legs, observed=obs, study=study)
    assert rep["unobserved_sessions"] == len(gap) and rep["sessions"] == len(DAYS) - len(gap)
    assert rep["legs_outside_observed_sessions"] == int(
        legs["source_entry_ts"].apply(lambda t: t.tz_convert("America/New_York").date() in set(gap)).sum())
    assert "did not run unpaused" in rpt.format_report(rep)
    # A live decision row on an unobserved session is no longer evidence the study ran.
    extra = pd.concat([_decisions(legs), pd.DataFrame([{"symbol": "Q", "trading_date": gap[0].isoformat(),
                                                         "outcome": "skipped", "strategy_id": "main_pipeline"}])])
    assert _e_report(legs, decisions=extra, observed=obs, study=study)["unobserved_sessions"] == len(gap)
    # The agreement's live and shadow sets are both restricted to observed sessions.
    ag = rep["shadow_agreement"]
    assert ag["live_taken"] == ag["shadow_entries"] == len(DAYS) - len(gap) and ag["rate"] == pytest.approx(1.0)
    # Only legs entered on observed sessions are in the book (B holds 2 legs a session).
    assert rep["book"]["legs"]["B"] == 2 * (len(DAYS) - len(gap))


def test_unobserved_sessions_do_not_count_toward_the_read_point():
    study = replace(ENT, planned_days=len(DAYS))
    legs = _entry_legs(study)
    rep = _e_report(legs, study=study, decisions=_decisions(legs, study), observed=_obs(DAYS[:-3]))
    assert rep["sessions"] == len(DAYS) - 3 and rep["read_point"] is False
    assert _e_report(legs, study=study, decisions=_decisions(legs, study))["read_point"] is True


def test_unavailable_observed_sessions_keep_the_read_pending_even_at_the_hard_stop(tmp_path):
    study = replace(ENT, hard_stop_weeks=1)
    legs = _entry_legs(study)
    rep = rpt.build_report(study, legs, None, ENT_TODAY, _decisions(legs, study),
                           observed_sessions=None, observed_error="RuleShadowStore.observed_sessions is not available",
                           benchmark=_flat_spy())
    assert rep["read_point"] and rep["sessions"] is None and rep["results"] is None
    assert rep["divergent_weeks_per_arm"] is None and rep["unobserved_sessions"] is None
    out = rpt.freeze_or_load_read(study, rep, tmp_path / "r.json")
    assert not (tmp_path / "r.json").exists() and "observed sessions unavailable" in out["read_pending"]
    assert "Observed ET sessions: UNAVAILABLE" in rpt.format_report(out)


def test_divergent_weeks_are_per_arm_and_gate_measurement():
    legs = _entry_legs()
    # D differs from A (weights only) on sessions of exactly one ISO week.
    one_week = rpt._week_key(DAYS[7])
    keep_w = legs["source_entry_ts"].apply(
        lambda t: rpt._week_key(t.tz_convert("America/New_York").date()) == one_week)
    legs.loc[(legs["arm"] == "D") & ~keep_w, "weight"] = W
    rep = _e_report(legs)
    assert rep["divergent_weeks_per_arm"]["D"] == 1 and rep["divergent_weeks_per_arm"]["B"] == 10
    d = rep["results"]["D"]
    assert d["verdict"] == rpt.VERDICT_NOT_MEASURED and "1 divergent weeks < 2" in d["verdict_reason"]
    assert rep["results"]["B"]["verdict"] == rpt.VERDICT_ADOPT


def test_an_arm_that_cannot_reach_its_holm_threshold_is_not_measured():
    # B diverges on 3 weeks, all positive: the smallest attainable exact p is 1/8,
    # above any Holm threshold (<= 0.05): NOT_MEASURED, not KEEP.
    legs = _entry_legs()
    weeks = sorted({rpt._week_key(d) for d in DAYS})[:3]
    in_weeks = legs["source_entry_ts"].apply(
        lambda t: rpt._week_key(t.tz_convert("America/New_York").date()) in weeks)
    legs = legs[~((legs["arm"] == "B") & legs["symbol"].str.startswith("X") & ~in_weeks)]
    rep = _e_report(legs)
    b = rep["results"]["B"]
    assert b["divergent_weeks"] == 3 and b["min_attainable_p"] == pytest.approx(1 / 8)
    assert b["verdict"] == rpt.VERDICT_NOT_MEASURED and "smallest attainable p" in b["verdict_reason"]


def test_recommended_arm_is_the_smallest_holm_p_then_the_smaller_abs_mean():
    legs = _entry_legs()
    # Make C a second, larger winner with the same all-positive weeks as B.
    c_extra = [_e_leg(ENT, "C", d, f"Z{i}", W, 0.04) for i, d in enumerate(DAYS)]
    legs = pd.concat([legs, pd.DataFrame(c_extra)], ignore_index=True)
    rep = _e_report(legs)
    b, c = rep["results"]["B"], rep["results"]["C"]
    assert b["verdict"] == c["verdict"] == rpt.VERDICT_ADOPT
    assert b["p_holm"] == pytest.approx(c["p_holm"]) and c["mean_d"] > b["mean_d"] > 0
    assert rep["recommended_arm"] == "B"  # tie on Holm p: the smaller |mean D|, closer to control
    # A smaller Holm p beats a smaller |mean D|: drop B to 9 positive weeks.
    first_week = rpt._week_key(DAYS[0])
    xb = (legs["arm"] == "B") & legs["symbol"].str.startswith("X") & legs["source_entry_ts"].apply(
        lambda t: rpt._week_key(t.tz_convert("America/New_York").date()) == first_week)
    rep2 = _e_report(legs[~xb])
    assert rep2["results"]["B"]["p_value"] > rep2["results"]["C"]["p_value"]
    assert rep2["results"]["B"]["verdict"] == rpt.VERDICT_ADOPT and rep2["recommended_arm"] == "C"
    assert "smaller |mean D|" in rpt.format_report(rep)


def test_e_is_recommended_only_if_d_is_adopt_too():
    def res(verdict, p, mean):
        return {"verdict": verdict, "p_holm": p, "mean_d": mean}

    keep = res(rpt.VERDICT_KEEP, 0.5, 0.0)
    results = {a: keep for a in "BCFG"}
    results["E"] = res(rpt.VERDICT_ADOPT, 0.006, 0.003)
    results["D"] = res(rpt.VERDICT_NOT_MEASURED, 0.5, 0.001)
    arm, note = rpt.recommend_arm(S3, results)
    assert arm is None and "arm E not recommended" in note and "D" in note
    results["D"] = res(rpt.VERDICT_ADOPT, 0.006, 0.001)
    arm, note = rpt.recommend_arm(S3, results)
    assert arm == "D" and note is None  # same Holm p: the smaller |mean D| (D, not the more leveraged E)
    results["E"] = res(rpt.VERDICT_ADOPT, 0.004, 0.003)
    assert rpt.recommend_arm(S3, results)[0] == "E"  # D is ADOPT too, and E's Holm p is smaller
    assert rpt._sizing_only_floor(S3, "E") == 1.0 and rpt._sizing_only_floor(S3, "B") is None


def test_lost_evidence_over_the_divergent_legs_blocks_adopt():
    legs = _entry_legs()
    lost = (legs["arm"] == "B") & legs["symbol"].isin([f"X{i}" for i in range(0, len(DAYS), 3)])
    legs.loc[lost, ["status", "net_ret"]] = ["row_lost", None]
    rep = _e_report(legs)
    b = rep["results"]["B"]
    # 15 of B's 43 divergent legs (its extra X legs) are lost: 35% > 10%, though only
    # 15 of B's 86 legs (17%) and none of A's.
    assert b["lost_evidence_share_arm"] == pytest.approx(15 / 43) and b["lost_evidence_share_control"] is None
    assert b["holm_reject"] and b["lost_evidence_blocks_adopt"]
    assert b["verdict"] == rpt.VERDICT_KEEP and "lost evidence" in b["verdict_reason"]
    assert rep["recommended_arm"] is None
    # Losing legs that are NOT divergent (shared with A at the same weight) does not count for B.
    legs2 = _entry_legs()
    shared = legs2["symbol"].isin(["S0"]) & legs2["arm"].isin(["A", "B"])
    legs2.loc[shared, ["status", "net_ret"]] = ["row_lost", None]
    assert _e_report(legs2)["results"]["B"]["lost_evidence_share_arm"] == pytest.approx(0.0)


def test_agreement_needs_min_agreement_entries_and_never_pends_past_the_hard_stop(tmp_path):
    legs = _entry_legs()
    dec = _decisions(legs).head(4)  # 4 live entries < 5 needed
    before = _e_report(legs, decisions=dec)
    assert before["shadow_agreement"]["insufficient_entries"] is True
    assert all(r["verdict"] is None for r in before["results"].values())
    assert rpt.read_pending_reason(before) is not None
    study = replace(ENT, hard_stop_weeks=1)
    at_stop = _e_report(legs, decisions=dec, study=study)
    assert {r["verdict"] for r in at_stop["results"].values()} == {rpt.VERDICT_NOT_MEASURED}
    assert rpt.read_pending_reason(at_stop) is None
    # Unreadable decisions at the hard stop still pend: that is a gap, not a finding.
    unread = _e_report(legs, decisions=None, study=study)
    assert rpt.read_pending_reason(unread) is not None


def test_main_observed_sessions_missing_pends_and_raising_is_data_unavailable(monkeypatch, tmp_path, capsys):
    from data import rule_shadow_store as rss

    rss.RuleShadowStore()._ensure_table()
    frozen = tmp_path / "frozen"
    frozen.mkdir()
    monkeypatch.setattr(rpt, "frozen_read_path", lambda study: frozen / f"{study.study_id}.json")
    monkeypatch.setattr(rpt, "weeks_elapsed", lambda study, today: 99.0)  # hard stop reached
    monkeypatch.delattr(rss.RuleShadowStore, "observed_sessions", raising=False)
    assert rpt.main(["--study", "s3_entry_rules", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)[0]
    assert out["sessions"] is None and "not available" in out["sessions_unavailable"]
    assert "observed sessions unavailable" in out["read_pending"] and not list(frozen.iterdir())

    def boom(self, study_id):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(rss.RuleShadowStore, "observed_sessions", boom, raising=False)
    assert rpt.main(["--study", "s3_entry_rules"]) == 2
    assert "DATA UNAVAILABLE" in capsys.readouterr().out and not list(frozen.iterdir())


def test_main_passes_observed_sessions_and_stored_spy(monkeypatch):
    from data import rule_shadow_store as rss

    rss.RuleShadowStore()._ensure_table()
    seen = {}
    monkeypatch.setattr(rss.RuleShadowStore, "observed_sessions",
                        lambda self, study_id, *, strict=False: seen.setdefault("id", study_id) and {"2026-11-25"}, raising=False)
    monkeypatch.setattr(rpt, "_load_benchmark_closes", lambda symbol, since, today: seen.setdefault("sym", symbol))
    real_build = rpt.build_report

    def spy_build(*a, **k):
        seen["kwargs"] = k
        return real_build(*a, **k)

    monkeypatch.setattr(rpt, "build_report", spy_build)
    assert rpt.main(["--study", "s3_entry_rules", "--json"]) == 0
    assert seen["id"] == "s3_entry_rules" and seen["sym"] == "SPY"
    assert seen["kwargs"]["observed_sessions"] == {"2026-11-25"} and seen["kwargs"]["benchmark"] == "SPY"
    assert seen["kwargs"]["leg_closes"] == {}  # no legs yet: nothing to read


def test_observed_sessions_are_read_strictly_so_a_db_error_is_unavailable():
    """A DB error in the store must surface as DATA UNAVAILABLE, never as an
    empty set (no observed sessions) that a hard-stop read could freeze."""

    import scripts.rule_study_report as rsr
    from execution.rule_studies import get_study

    calls = []

    class _Store:
        def observed_sessions(self, study_id, *, strict=False):
            calls.append(strict)
            if strict:
                raise RuntimeError("db locked")
            return set()

    got, reason, raised = rsr._load_observed_sessions(_Store(), get_study("s3_entry_rules"))
    assert calls == [True]
    assert got is None and raised is True and "db locked" in reason


def test_the_read_uses_only_the_first_planned_sessions():
    legs = _entry_legs()
    study = replace(ENT, planned_days=20)
    rep = _e_report(legs, study=study)
    assert rep["sessions"] == len(DAYS) and rep["read_sessions"] == 20
    assert rep["read_window"] == [DAYS[0].isoformat(), DAYS[19].isoformat()]
    assert rep["book"]["legs"]["A"] == 20 and rep["entries"] == 20
    assert rep["shadow_agreement"]["live_taken"] == 20
    # Sessions after the first 20 never move the read: change their legs, same result.
    later = legs["source_entry_ts"].apply(lambda t: t.tz_convert("America/New_York").date() > DAYS[19])
    moved = legs.copy()
    moved.loc[later & (moved["arm"] == "B"), "net_ret"] = -0.5
    moved.loc[later & (moved["arm"] == "B"), "exit_price"] = 50.0
    a, b = rep["results"]["B"], _e_report(moved, study=study)["results"]["B"]
    assert a["mean_d"] == pytest.approx(b["mean_d"]) and a["p_value"] == pytest.approx(b["p_value"])


def test_a_pending_entry_read_prints_no_d_p_or_verdict(tmp_path):
    legs = _entry_legs()
    dec = _decisions(legs).head(3)  # agreement unavailable: the read pends
    rep = _e_report(legs, decisions=dec)
    assert rep["results"] is not None  # computed internally to decide it pends
    out = rpt.freeze_or_load_read(ENT, rep, tmp_path / "r.json")
    assert out["read_pending"] and out["results"] is None and out["recommended_arm"] is None
    blob = json.dumps(out, default=str)
    for word in ("mean_d", "p_value", "p_holm", "verdict"):
        assert word not in blob
    text = rpt.format_report(out)
    assert "READ PENDING" in text and "mean D" not in text and "Holm-adjusted p" not in text
    # A read whose freeze could not be written is not frozen either: nothing shown.
    full = _e_report(legs)
    blocked = tmp_path / "file"
    blocked.write_text("x")
    out2 = rpt.freeze_or_load_read(ENT, full, blocked / "r.json")
    assert out2["frozen_read_error"] and out2["results"] is None


def test_transient_unable_to_open_is_unavailable_not_an_empty_log(monkeypatch, tmp_path):
    from data import entry_decision_store as eds

    class Transient:
        def __init__(self, *a, **k):
            pass

        def read_frame(self, *a, **k):
            raise RuntimeError("(sqlite3.OperationalError) unable to open database file")

    monkeypatch.setattr(eds, "EntryDecisionStore", Transient)
    present = tmp_path / "present.db"
    present.write_bytes(b"")
    monkeypatch.setattr(eds, "resolve_database_url", lambda: f"sqlite:///{present}")
    df, err = rpt._load_entry_decisions(date(2026, 11, 25))
    assert df is None and "unreadable" in err  # the file exists: a transient fault, DATA UNAVAILABLE
    monkeypatch.setattr(eds, "resolve_database_url", lambda: f"sqlite:///{tmp_path / 'absent.db'}")
    df, err = rpt._load_entry_decisions(date(2026, 11, 25))
    assert err is None and df is not None and df.empty  # confirmed absent: a log never created
    monkeypatch.setattr(eds, "resolve_database_url", lambda: "postgresql://u@h/db")
    assert rpt._load_entry_decisions(date(2026, 11, 25))[0] is None  # not a file: never "absent"


# =============================================================================
# Stage 2: exploratory paper-sleeve vs shadow block (S3)
# =============================================================================

def _sl(realized, unrealized, *, first="2026-12-01T15:00:00+00:00", closed=1, open_=0):
    return {"first_fill": first, "realized": realized, "unrealized": unrealized,
            "closed": closed, "open": open_}


_NO_FILL = {"first_fill": None, "realized": None, "unrealized": None, "closed": 0, "open": 0}


def _sleeves(a=(100.0, 0.0), **others):
    out = {arm: dict(_NO_FILL) for arm in ENT.arm_ids}
    out["A"] = _sl(*a)
    for arm, v in others.items():
        out[arm] = v
    return out


def _e_report_sleeves(legs, sleeves=None, sleeves_error=None, today=ENT_TODAY, observed=None):
    return rpt.build_report(ENT, legs, None, today, _decisions(legs), observed_sessions=observed or _obs(),
                            benchmark=_flat_spy(), leg_closes={}, sleeves=sleeves, sleeves_error=sleeves_error)


def test_sleeve_block_maths(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "RULE_ARM_SLEEVE_CASH", 5000.0)
    block = rpt._sleeve_block(ENT, _sleeves(a=(100.0, 50.0), B=_sl(200.0, 50.0, closed=2, open_=1)), None, None)
    arms = block["arms"]
    assert arms["A"]["pnl"] == {"realized": 100.0, "unrealized": 50.0, "total": 150.0}
    assert arms["A"]["return"] == pytest.approx(0.03)
    assert arms["B"]["return"] == pytest.approx(0.05) and arms["B"]["sleeve_d"] == pytest.approx(0.02)
    assert arms["B"]["note"] is None and arms["B"]["open"] == 1 and arms["B"]["first_fill"]
    # A has no sleeve_d against itself; arms without a fill have nothing measured.
    assert arms["A"]["sleeve_d"] is None and arms["C"]["return"] is None and arms["C"]["has_fill"] is False
    assert block["sleeve_cash"] == 5000.0 and "never changes a verdict" in block["note"]


def test_sleeve_start_dates_that_differ_are_noted():
    late = _sl(10.0, 0.0, first="2026-12-09T15:00:00+00:00")
    arms = rpt._sleeve_block(ENT, _sleeves(B=late), None, None)["arms"]
    assert arms["B"]["sleeve_d"] is not None
    assert "start dates differ" in arms["B"]["note"] and "2026-12-09" in arms["B"]["note"]


def test_sleeve_d_is_none_when_either_side_is_unmeasured():
    # A has no fill at all
    none_a = _sleeves(B=_sl(50.0, 0.0))
    none_a["A"] = dict(_NO_FILL)
    arms = rpt._sleeve_block(ENT, none_a, None, None)["arms"]
    assert arms["B"]["sleeve_d"] is None and "no fill yet" in arms["B"]["note"]
    # A's open mark is unmeasured
    arms = rpt._sleeve_block(ENT, _sleeves(a=(100.0, None), B=_sl(50.0, 0.0)), None, None)["arms"]
    assert arms["A"]["pnl"]["total"] is None and arms["A"]["return"] is None
    assert arms["B"]["return"] is not None and arms["B"]["sleeve_d"] is None
    # X's own mark is unmeasured: never marked at cost, never zero
    arms = rpt._sleeve_block(ENT, _sleeves(B=_sl(50.0, None, closed=1, open_=1)), None, None)["arms"]
    assert arms["B"]["pnl"]["unrealized"] is None and arms["B"]["sleeve_d"] is None


@pytest.mark.parametrize("sleeve_x, mean_d, expected", [
    (_sl(300.0, 0.0), 0.002, True),     # sleeve ahead of A, shadow D positive
    (_sl(-300.0, 0.0), -0.002, True),
    (_sl(300.0, 0.0), -0.002, False),
    (_sl(-300.0, 0.0), 0.002, False),
    (_sl(100.0, 0.0), 0.002, None),     # sleeve D exactly 0 (same return as A)
    (_sl(300.0, 0.0), 0.0, None),       # shadow D exactly 0
    (_sl(300.0, 0.0), None, None),      # shadow D unmeasured
    (_sl(300.0, None), 0.002, None),    # sleeve unmeasured
])
def test_sleeve_agrees_truth_table(sleeve_x, mean_d, expected):
    results = {arm: {"mean_d": mean_d if arm == "B" else None} for arm in ENT.treatment_arms}
    x = rpt._sleeve_block(ENT, _sleeves(a=(100.0, 0.0), B=sleeve_x), None, results)["arms"]["B"]
    assert x["sleeve_agrees"] is expected
    assert x["shadow_sign"] == (None if mean_d is None else (0 if mean_d == 0 else (1 if mean_d > 0 else -1)))


def test_sleeve_block_never_computes_the_shadow_sign_without_results():
    arms = rpt._sleeve_block(ENT, _sleeves(B=_sl(300.0, 0.0)), None, None)["arms"]
    assert all(a["shadow_sign"] is None and a["sleeve_agrees"] is None for a in arms.values())


def test_sleeves_never_change_a_verdict_or_the_recommendation():
    legs = _entry_legs()
    base = _e_report_sleeves(legs)
    assert "sleeves" not in base  # no sleeve input: nothing read, nothing shown
    # Sleeves that contradict the shadow on every arm still change nothing else.
    sl = _sleeves(a=(500.0, 0.0), **{arm: _sl(-500.0, 0.0) for arm in ENT.treatment_arms})
    rep = _e_report_sleeves(legs, sl)
    assert rep["sleeves"]["arms"]["B"]["sleeve_agrees"] is False  # the shadow adopts B, the sleeve lost
    stripped = {k: v for k, v in rep.items() if k != "sleeves"}
    assert json.dumps(stripped, default=str, sort_keys=True) == json.dumps(base, default=str, sort_keys=True)
    assert rep["recommended_arm"] == "B" and rep["results"]["B"]["verdict"] == rpt.VERDICT_ADOPT


def test_sleeve_block_shows_in_progress_but_hides_the_shadow_sign():
    days = DAYS[:8]
    legs = _entry_legs(days=days)
    rep = _e_report_sleeves(legs, _sleeves(B=_sl(300.0, 0.0)), today=days[-1] + pd.Timedelta(days=1).to_pytimedelta(),
                            observed=_obs(days))
    assert rep["read_point"] is False and rep["results"] is None
    b = rep["sleeves"]["arms"]["B"]
    assert b["sleeve_d"] == pytest.approx(0.04) and b["shadow_sign"] is None and b["sleeve_agrees"] is None


def test_a_pending_or_unavailable_read_hides_the_shadow_sign(tmp_path):
    legs = _entry_legs()
    rep = _e_report_sleeves(legs, _sleeves(B=_sl(300.0, 0.0)))
    assert rep["sleeves"]["arms"]["B"]["shadow_sign"] == 1  # computed read, not yet frozen
    path = tmp_path / "read.json"
    out = rpt.freeze_or_load_read(ENT, rep, path, data_unavailable="shadow legs unreadable")
    assert out["results"] is None and not path.exists()
    assert out["sleeves"]["arms"]["B"]["shadow_sign"] is None and out["sleeves"]["arms"]["B"]["sleeve_agrees"] is None
    assert out["sleeves"]["arms"]["B"]["sleeve_d"] == pytest.approx(0.04)
    assert rep["sleeves"]["arms"]["B"]["shadow_sign"] == 1  # the input report is not mutated
    # Frozen: the block is kept as it was at freeze time, shadow sign included.
    frozen = rpt.freeze_or_load_read(ENT, rep, path)
    assert frozen["results"] is not None and frozen["sleeves"]["arms"]["B"]["sleeve_agrees"] is True
    assert rpt.freeze_or_load_read(ENT, rep, path)["sleeves"]["arms"]["B"]["sleeve_agrees"] is True


def test_compute_results_false_with_no_sleeves_adds_no_block():
    legs = _entry_legs()
    rep = rpt.build_report(ENT, legs, None, ENT_TODAY, _decisions(legs), observed_sessions=_obs(),
                           benchmark=_flat_spy(), leg_closes={}, compute_results=False)
    assert "sleeves" not in rep


def test_exit_study_output_is_byte_identical_and_has_no_sleeve_block():
    legs = _cohort(SMALL, 24)
    plain = rpt.build_report(SMALL, legs, _real(legs), TODAY)
    with_in = rpt.build_report(SMALL, legs, _real(legs), TODAY, sleeves=_sleeves(), sleeves_error="x")
    assert "sleeves" not in plain and "sleeves" not in with_in
    assert json.dumps(plain, default=str, sort_keys=True) == json.dumps(with_in, default=str, sort_keys=True)
    assert "Paper sleeves" not in rpt.format_report(with_in)


def test_cli_prints_a_short_paper_sleeves_section():
    legs = _entry_legs()
    rep = _e_report_sleeves(legs, _sleeves(a=(100.0, 50.0), B=_sl(200.0, 50.0, closed=2, open_=1),
                                           C=_sl(0.0, 0.0, first="2026-12-09T15:00:00+00:00")))
    text = rpt.format_report(rep)
    assert "Paper sleeves (exploratory" in text and "each started with 5,000" in text
    assert "arm A: since 2026-12-01, 1 closed / 0 open, realized +100.00, unrealized +50.00, total +150.00 = +3.00%" in text
    assert "arm B:" in text and "vs A +2.00% (shadow D sign agrees)" in text
    assert "arm D: no fill yet" in text and "note: sleeve start dates differ" in text
    # Progress-only reports show the section too, but no D sign.
    days = DAYS[:8]
    early = rpt.format_report(_e_report_sleeves(_entry_legs(days=days), _sleeves(B=_sl(300.0, 0.0)),
                                                today=days[-1] + pd.Timedelta(days=1).to_pytimedelta(),
                                                observed=_obs(days)))
    assert "Paper sleeves" in early and "progress only" in early and "agrees" not in early.lower()


def test_cli_prints_sleeves_unavailable_and_never_blocks():
    legs = _entry_legs()
    rep = _e_report_sleeves(legs, None, "sleeve P&L unreadable: RuntimeError: locked")
    assert rep["sleeves"]["unavailable"] and rep["sleeves"]["arms"] is None
    text = rpt.format_report(rep)
    assert "sleeves unavailable: sleeve P&L unreadable: RuntimeError: locked" in text
    assert rep["results"]["B"]["verdict"] == rpt.VERDICT_ADOPT  # the read is untouched


class _Pos:
    def __init__(self, sid, upl, est=False):
        self.strategy_id, self.unrealized_pl, self.mark_is_estimated = sid, upl, est


def _fake_store(monkeypatch, closed=(), opens=(), entry_ts=None, boom=None):
    from data import paper_account_store as pas

    class FakeStore:
        def __init__(self, *a, **k):
            if boom:
                raise RuntimeError(boom)

        def get_full_closed_trades(self, symbol=None, limit=100):
            return list(closed)

        def get_open_positions(self):
            return list(opens)

        def open_position_entry_ts_by_strategy(self, ids):
            return dict(entry_ts or {})

    monkeypatch.setattr(pas, "PaperAccountStore", FakeStore)


def test_load_sleeve_pnl_reads_each_arms_rows(monkeypatch):
    sid_a, sid_b = "rulearm/s3_entry_rules/A", "rulearm/s3_entry_rules/B"
    closed = [
        {"strategy_id": sid_a, "realized_pnl": 12.5, "entry_ts": "2026-12-03T15:00:00+00:00"},
        {"strategy_id": sid_a, "realized_pnl": -2.5, "entry_ts": "2026-12-02T15:00:00+00:00"},
        {"strategy_id": "main_pipeline", "realized_pnl": 999.0, "entry_ts": "2026-11-01T15:00:00+00:00"},
    ]
    opens = [_Pos(sid_b, 7.0), _Pos("main_pipeline", 5.0), _Pos("module/momentum", 1.0)]
    _fake_store(monkeypatch, closed, opens,
                entry_ts={(sid_b, "XYZ"): pd.Timestamp("2026-12-01 15:00").to_pydatetime()})
    out, err = rpt._load_sleeve_pnl(S3)
    assert err is None
    assert out["A"]["realized"] == 10.0 and out["A"]["unrealized"] == 0.0 and out["A"]["closed"] == 2
    assert out["A"]["first_fill"].startswith("2026-12-02")
    assert out["B"]["unrealized"] == 7.0 and out["B"]["open"] == 1 and out["B"]["first_fill"].startswith("2026-12-01")
    assert out["B"]["realized"] == 0.0
    for arm in "CDEFG":
        assert out[arm] == {"first_fill": None, "realized": None, "unrealized": None, "closed": 0, "open": 0}


def test_load_sleeve_pnl_marks_estimated_or_missing_values_unmeasured(monkeypatch):
    sid = "rulearm/s3_entry_rules/A"
    _fake_store(monkeypatch, closed=[{"strategy_id": sid, "realized_pnl": None, "entry_ts": None}],
                opens=[_Pos(sid, 3.0, est=True)])
    out, err = rpt._load_sleeve_pnl(S3)
    assert err is None
    assert out["A"]["realized"] is None and out["A"]["unrealized"] is None  # never zero, never cost
    assert out["A"]["first_fill"] is None and out["A"]["closed"] == 1 and out["A"]["open"] == 1
    block = rpt._sleeve_block(S3, out, None, None)
    assert block["arms"]["A"]["has_fill"] is True and block["arms"]["A"]["return"] is None


def test_load_sleeve_pnl_failure_returns_the_reason(monkeypatch):
    _fake_store(monkeypatch, boom="db locked")
    out, err = rpt._load_sleeve_pnl(S3)
    assert out is None and "db locked" in err


def test_main_loads_sleeves_for_entry_studies_only_and_passes_them(monkeypatch):
    from data import rule_shadow_store as rss

    rss.RuleShadowStore()._ensure_table()
    loaded, seen = [], []
    monkeypatch.setattr(rpt, "_load_sleeve_pnl", lambda study: (loaded.append(study.study_id), (_sleeves(), None))[1])
    real_build = rpt.build_report
    monkeypatch.setattr(rpt, "build_report", lambda s, *a, **k: (seen.append((s.study_id, k)), real_build(s, *a, **k))[1])
    assert rpt.main(["--json"]) == 0
    assert loaded == ["s3_entry_rules"]  # the exit study never loads sleeves
    by_id = dict(seen)
    assert by_id["s3_entry_rules"]["sleeves"]["A"]["realized"] == 100.0 and by_id["s3_entry_rules"]["sleeves_error"] is None
    assert "sleeves" not in by_id["s2_atr_stop"]


def test_main_sleeve_failure_prints_unavailable_and_exits_zero(monkeypatch, capsys):
    from data import rule_shadow_store as rss

    rss.RuleShadowStore()._ensure_table()
    monkeypatch.setattr(rpt, "_load_sleeve_pnl", lambda study: (None, "sleeve P&L unreadable: boom"))
    assert rpt.main(["--study", "s3_entry_rules"]) == 0
    assert "sleeves unavailable: sleeve P&L unreadable: boom" in capsys.readouterr().out
