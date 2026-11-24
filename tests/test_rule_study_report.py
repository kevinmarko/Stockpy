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
ENT = replace(S3, planned_days=20, min_divergent_weeks=2, min_agreement_entries=5, bootstrap_draws=2000)
ENT_TODAY = date(2027, 1, 29)
DAYS = rpt.session_days(ENT.start_date, ENT_TODAY)  # 43 sessions over 10 ISO weeks
W = 0.05


def _flat_spy(days=None, price=100.0):
    """A flat benchmark: every excess return equals the leg's net return."""
    days = days or rpt.session_days(ENT.start_date, date(2027, 6, 1))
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


def _e_report(legs, *, decisions="mirror", study=ENT, today=ENT_TODAY, observed="all", benchmark="flat"):
    dec = _decisions(legs, study) if isinstance(decisions, str) else decisions
    obs = _obs() if isinstance(observed, str) else observed
    bench = _flat_spy() if isinstance(benchmark, str) else benchmark
    return rpt.build_report(study, legs, None, today, dec, observed_sessions=obs, benchmark=bench)


# -- helpers -----------------------------------------------------------------------

def test_holm_adjust_step_down_and_unavailable_arms():
    adj = rpt.holm_adjust({"B": 0.001, "C": 0.02, "D": 0.04, "E": 0.5, "F": None})
    assert adj["B"] == pytest.approx(5 * 0.001)  # m = 5: unavailable F stays in the family
    assert adj["C"] == pytest.approx(4 * 0.02)
    assert adj["D"] == pytest.approx(max(4 * 0.02, 3 * 0.04))  # monotone: running max
    assert adj["E"] == pytest.approx(1.0) and adj["F"] is None
    assert rpt.holm_adjust({"B": 0.9, "C": 0.9})["B"] == 1.0  # capped at 1


def test_holm_thresholds_follow_the_step_down_rank():
    thr = rpt.holm_thresholds({"B": 0.01, "C": 0.001, "D": None, "E": 0.01}, 0.05)
    assert thr["C"] == pytest.approx(0.05 / 4) and thr["D"] is None
    assert thr["B"] == pytest.approx(0.05 / 3) and thr["E"] == pytest.approx(0.05 / 2)  # tie: by name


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
    assert res["D"]["verdict"] == rpt.VERDICT_NOT_MEASURED and res["D"]["nonzero_week_clusters"] == 4
    assert "smallest attainable p" in res["D"]["verdict_reason"]
    assert res["E"]["mean_d"] < 0 and res["E"]["holm_reject"] is False
    text = rpt.format_report(rep)
    assert "Holm-adjusted p" in text and "verdict: ADOPT" in text and "Recommended arm: B" in text
    assert "unadjusted display bound, not the test" in text


def test_daily_difference_is_weight_times_net_summed_per_session():
    # A single known day: A enters X at 5% / +2%, B enters X at 5% / +2% and Y at 2% / -1%.
    d = DAYS[3]
    legs = pd.DataFrame([
        _e_leg(ENT, "A", d, "X", 0.05, 0.02),
        _e_leg(ENT, "B", d, "X", 0.05, 0.02),
        _e_leg(ENT, "B", d, "Y", 0.02, -0.01),
    ])
    by = rpt.entry_day_legs(legs, ENT)
    ra = rpt._day_return(by["A"][d])
    rb = rpt._day_return(by["B"][d])
    assert ra[0] == pytest.approx(0.001) and rb[0] == pytest.approx(0.001 - 0.0002)
    assert (rb[0] - ra[0]) == pytest.approx(-0.0002)
    assert rpt._day_set(by["A"][d]) != rpt._day_set(by["B"][d])


def test_divergent_day_compares_symbol_and_weight_sets():
    d = DAYS[2]
    same = {"A": [_e_leg(ENT, "A", d, "X", 0.05, 0.0)], "C": [_e_leg(ENT, "C", d, "X", 0.05, 0.01)]}
    assert rpt._day_set(same["A"]) == rpt._day_set(same["C"])  # returns differ, decisions do not
    diff_w = [_e_leg(ENT, "D", d, "X", 0.025, 0.0)]
    assert rpt._day_set(same["A"]) != rpt._day_set(diff_w)  # a weight-only difference IS divergence
    assert rpt._day_set([]) == rpt._day_set([])


def test_unmeasurable_legs_are_excluded_and_counted_never_zero():
    d = DAYS[1]
    row_lost = _e_leg(ENT, "B", d, "L", W, None, status="row_lost")
    no_weight = _e_leg(ENT, "B", d, "N", None, 0.03)
    ok = _e_leg(ENT, "B", d, "K", W, 0.02)
    tot, counted, unmeasured, marked = rpt._day_return([row_lost, no_weight, ok])
    assert tot == pytest.approx(W * 0.02) and counted == 1 and unmeasured == 2 and marked == 0
    assert rpt._day_return([row_lost]) == (0.0, 0, 1, 0)


def test_open_legs_use_the_s2_mark_to_market_rule():
    d = DAYS[1]
    lp = _e_leg(ENT, "B", d, "O", W, None, status="open", last_price=105.0)
    expected = rpt._leg_net(lp)[0]
    assert expected is not None and expected < 0.05  # net of both costs
    tot, counted, unmeasured, marked = rpt._day_return([lp])
    assert tot == pytest.approx(W * expected) and (counted, unmeasured, marked) == (1, 0, 1)
    # Never seen on a row: marked at its entry price (the cost drag only), not dropped.
    fresh = _e_leg(ENT, "B", d, "F", W, None, status="open", last_price=None)
    t2, c2, u2, m2 = rpt._day_return([fresh])
    assert c2 == 1 and u2 == 0 and m2 == 1 and t2 < 0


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


def test_unmeasured_leg_drops_the_symbol_from_both_sides():
    d = DAYS[1]
    a = [_e_leg(ENT, "A", d, "X", 0.05, 0.02), _e_leg(ENT, "A", d, "Y", 0.05, 0.04)]
    x = [_e_leg(ENT, "B", d, "X", 0.05, None, status="row_lost"), _e_leg(ENT, "B", d, "Y", 0.05, 0.04)]
    rx, ra, cx, mx, dropped = rpt._paired_day_returns(x, a)
    assert dropped == 1 and cx == 1
    assert rx == pytest.approx(0.05 * 0.04) and ra == pytest.approx(0.05 * 0.04)  # X gone from A too


def test_unmeasured_pairs_are_counted_in_the_report():
    legs = _entry_legs()
    mask = (legs["arm"] == "B") & (legs["symbol"] == "S3")
    legs.loc[mask, ["status", "net_ret"]] = ["row_lost", None]
    rep = _e_report(legs)
    assert rep["results"]["B"]["symbols_dropped"] == 1 and rep["results"]["B"]["legs_unmeasured"] == 1
    assert rep["results"]["C"]["symbols_dropped"] == 0
    assert "symbol-days dropped from both sides: 1" in rpt.format_report(rep)


# -- wave-1 statistics fixes (S3) ------------------------------------------------------

def _spy(prices: dict) -> pd.Series:
    return pd.Series(list(prices.values()), index=pd.to_datetime(list(prices)))


def test_leg_is_market_adjusted_over_its_own_holding_window():
    d0, d1, d2 = DAYS[2], DAYS[6], DAYS[8]
    bench = rpt.BenchmarkCloses(_spy({d0: 100.0, d1: 103.0, d2: 110.0}))
    closed = _e_leg(ENT, "B", d0, "X", W, 0.05, exit_day=d1)
    val, mtm, miss = rpt._leg_measure(closed, bench)
    assert miss is None and mtm is False and val == pytest.approx(0.05 - 0.03)  # net - SPY(d0 -> d1)
    # An open leg runs to the session of its last mark.
    open_leg = _e_leg(ENT, "B", d0, "O", W, None, status="open", last_price=108.0, last_seen=d2)
    net = rpt._leg_net(open_leg)[0]
    assert rpt._leg_measure(open_leg, bench)[0] == pytest.approx(net - 0.10)
    # Never marked: valued at its entry price over an empty window (SPY return 0).
    fresh = _e_leg(ENT, "B", d0, "F", W, None, status="open")
    assert rpt._leg_measure(fresh, bench)[0] == pytest.approx(rpt._leg_net(fresh)[0])
    # Same-session exit: an empty window, excess = net.
    assert rpt._leg_measure(_e_leg(ENT, "B", d0, "S", W, 0.01), bench)[0] == pytest.approx(0.01)
    tot = rpt._day_return([closed], bench)[0]
    assert tot == pytest.approx(W * 0.02)


def test_missing_benchmark_close_is_unmeasured_never_zero():
    d0, gap, d2 = DAYS[2], DAYS[4], DAYS[8]
    bench = rpt.BenchmarkCloses(_spy({d0: 100.0, d2: 110.0}))  # no close on `gap`
    leg = _e_leg(ENT, "B", d0, "X", W, 0.05, exit_day=gap)
    assert rpt._leg_measure(leg, bench) == (None, False, "no_benchmark")
    a = [_e_leg(ENT, "A", d0, "X", W, 0.05, exit_day=d2)]
    rx, ra, cx, _m, dropped = rpt._paired_day_returns([leg], a, bench)
    assert (rx, ra, cx, dropped) == (0.0, 0.0, 0, 1)  # dropped from both sides
    # Past the benchmark's last stored bar the close may simply not be stored yet.
    late = _e_leg(ENT, "B", d0, "Y", W, 0.05, exit_day=DAYS[10])
    assert rpt._leg_measure(late, bench)[2] == "benchmark_pending"


def test_benchmark_gaps_and_pending_closes_keep_the_read_honest(tmp_path):
    multi = [_e_leg(ENT, arm, DAYS[-3], "M", W, 0.01, exit_day=DAYS[-1]) for arm in ("A", "B")]
    multi += [_e_leg(ENT, arm, DAYS[3], "G", W, 0.01, exit_day=DAYS[5]) for arm in ("A", "B")]
    legs = pd.concat([_entry_legs(), pd.DataFrame(multi)], ignore_index=True)
    spy = _flat_spy(DAYS[:-1])  # SPY's last stored bar is the day before the last session
    rep = _e_report(legs, benchmark=spy)
    assert rep["results"] is None and "not stored yet" in rep["benchmark_unavailable"]
    out = rpt.freeze_or_load_read(ENT, rep, tmp_path / "r.json")
    assert not (tmp_path / "r.json").exists() and "benchmark unavailable" in out["read_pending"]
    assert "BENCHMARK UNAVAILABLE" in rpt.format_report(out)
    none = _e_report(legs, benchmark=None)
    assert none["results"] is None and "no stored SPY closes" in none["benchmark_unavailable"]
    # A gap inside the stored range is final: those legs are dropped and counted.
    holey = _flat_spy().drop(pd.Timestamp(DAYS[5]))
    rep2 = _e_report(legs, benchmark=holey)
    assert rep2["results"] is not None and rep2["benchmark_misses"]["no_benchmark"] == 2  # G in A and B
    assert rep2["results"]["B"]["symbols_dropped"] == 1  # G dropped from both sides of that session
    assert rep2["results"]["C"]["symbols_dropped"] == 1  # A's G leg has no partner measure either


def test_market_drift_is_not_an_arm_edge():
    """An arm that only adds long exposure (zero rule edge) earns the market's
    drift; market adjustment takes it out, so it is not adopted."""
    rows, closes = [], {}
    px = 100.0
    for i, d in enumerate(DAYS + rpt.session_days(ENT_TODAY, date(2027, 3, 1))):
        closes[d] = px
        px *= 1.004  # a steady up market
    sess = list(closes)
    for i, d in enumerate(DAYS):
        x = sess[i + 10]
        mkt = closes[x] / closes[d] - 1.0
        idio = 0.002 * (1 if i % 2 else -1)
        rows.append(_e_leg(ENT, "A", d, f"S{i}", W, mkt + idio, exit_day=x))
        rows.append(_e_leg(ENT, "B", d, f"S{i}", W, mkt + idio, exit_day=x))
        rows.append(_e_leg(ENT, "B", d, f"X{i}", W, mkt - idio, exit_day=x))
    legs = pd.DataFrame(rows)
    adj = _e_report(legs, benchmark=_spy(closes))["results"]["B"]
    raw = _e_report(legs, benchmark=_flat_spy())["results"]["B"]
    assert raw["mean_d"] > 0.001 and raw["verdict"] == rpt.VERDICT_ADOPT  # unadjusted: drift looks like edge
    assert abs(adj["mean_d"]) < 1e-4 and adj["verdict"] != rpt.VERDICT_ADOPT


def test_null_rejection_with_overlapping_holds_and_a_market_factor():
    """Zero rule edge, a common market factor with drift, beta 1, 10-15 session
    holds, ~12 week clusters: with market adjustment the 5% test rejects at
    most ~7% (unadjusted it over-rejects, which is why the legs are adjusted)."""
    import numpy as np

    sess = rpt.session_days(ENT.start_date, date(2027, 4, 30))
    read = sess[:60]
    stamps = [pd.Timestamp(f"{d.isoformat()} 10:00", tz="America/New_York").tz_convert("UTC") for d in sess]
    rng = np.random.default_rng(20261124)
    n_trials, rej_adj, rej_raw = 500, 0, 0
    for _ in range(n_trials):
        closes = 100.0 * np.exp(np.cumsum(rng.normal(0.0008, 0.01, size=len(sess))))
        bench = rpt.BenchmarkCloses(pd.Series(closes, index=pd.to_datetime(sess)))
        d_adj, d_raw = [], []
        for i in range(len(read)):
            a_legs, b_legs = [], []

            def leg(arm, sym):
                j = min(i + int(rng.integers(10, 16)), len(sess) - 1)
                net = closes[j] / closes[i] - 1.0 + rng.normal(0.0, 0.03)  # beta 1, zero edge
                return {"symbol": sym, "arm": arm, "status": "closed", "net_ret": net, "weight": W,
                        "source_entry_ts": stamps[i], "exit_ts": stamps[j]}

            if rng.random() < 0.5:
                la = leg("A", f"S{i}")
                a_legs.append(la)
                b_legs.append(dict(la, arm="B"))
            if rng.random() < 0.4:
                b_legs.append(leg("B", f"X{i}"))  # B's extra long exposure
            rx, ra, *_ = rpt._paired_day_returns(b_legs, a_legs, bench)
            d_adj.append(rx - ra)
            rx, ra, *_ = rpt._paired_day_returns(b_legs, a_legs, None)
            d_raw.append(rx - ra)
        wk = [rpt._week_key(d) for d in read]
        for dl, is_adj in ((d_adj, True), (d_raw, False)):
            p = rpt.entry_sign_flip_test(dl, wk, alpha=0.05, draws=200, seed=1)["p_value"]
            if p is not None and p <= 0.05:
                if is_adj:
                    rej_adj += 1
                else:
                    rej_raw += 1
    assert rej_adj / n_trials <= 0.07, rej_adj / n_trials
    assert rej_raw / n_trials >= 0.15, rej_raw / n_trials


def test_only_observed_sessions_count():
    legs = _entry_legs()
    gap = DAYS[10:16]  # the study did not run these sessions
    obs = _obs([d for d in DAYS if d not in set(gap)])
    rep = _e_report(legs, observed=obs)
    assert rep["unobserved_sessions"] == len(gap) and rep["sessions"] == len(DAYS) - len(gap)
    assert rep["legs_outside_observed_sessions"] == int(
        legs["source_entry_ts"].apply(lambda t: t.tz_convert("America/New_York").date() in set(gap)).sum())
    assert "did not run unpaused" in rpt.format_report(rep)
    # A live decision row on an unobserved session is no longer evidence the study ran.
    extra = pd.concat([_decisions(legs), pd.DataFrame([{"symbol": "Q", "trading_date": gap[0].isoformat(),
                                                         "outcome": "skipped", "strategy_id": "main_pipeline"}])])
    assert _e_report(legs, decisions=extra, observed=obs)["unobserved_sessions"] == len(gap)
    # The agreement's live and shadow sets are both restricted to observed sessions.
    ag = rep["shadow_agreement"]
    assert ag["live_taken"] == ag["shadow_entries"] == len(DAYS) - len(gap) and ag["rate"] == pytest.approx(1.0)
    # The D series runs on observed sessions only.
    assert rep["results"]["B"]["days"] == len(DAYS) - len(gap)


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


def test_recommended_arm_is_the_smallest_holm_p_then_the_larger_mean():
    legs = _entry_legs()
    # Make C a second, larger winner with the same all-positive weeks as B.
    c_extra = [_e_leg(ENT, "C", d, f"Z{i}", W, 0.04) for i, d in enumerate(DAYS)]
    legs = pd.concat([legs, pd.DataFrame(c_extra)], ignore_index=True)
    rep = _e_report(legs)
    b, c = rep["results"]["B"], rep["results"]["C"]
    assert b["verdict"] == c["verdict"] == rpt.VERDICT_ADOPT
    assert b["p_holm"] == pytest.approx(c["p_holm"]) and c["mean_d"] > b["mean_d"]
    assert rep["recommended_arm"] == "C"
    # A smaller Holm p beats a larger mean: drop C to 9 positive weeks (p 2^-9 > 2^-10).
    first_week = rpt._week_key(DAYS[0])
    zc = (legs["arm"] == "C") & legs["symbol"].str.startswith("Z") & legs["source_entry_ts"].apply(
        lambda t: rpt._week_key(t.tz_convert("America/New_York").date()) == first_week)
    rep2 = _e_report(legs[~zc])
    assert rep2["results"]["C"]["p_value"] > rep2["results"]["B"]["p_value"]
    assert rep2["results"]["C"]["verdict"] == rpt.VERDICT_ADOPT and rep2["recommended_arm"] == "B"


def test_row_lost_above_the_registered_share_blocks_adopt():
    legs = _entry_legs()
    lost = (legs["arm"] == "B") & legs["symbol"].str.startswith("X") & legs["symbol"].isin(
        [f"X{i}" for i in range(0, len(DAYS), 3)])
    legs.loc[lost, ["status", "net_ret"]] = ["row_lost", None]
    rep = _e_report(legs)
    b = rep["results"]["B"]
    assert rep["row_lost_share"]["B"] > ENT.max_row_lost_share
    assert b["holm_reject"] and b["row_lost_blocks_adopt"]
    assert b["verdict"] == rpt.VERDICT_KEEP and "row_lost" in b["verdict_reason"]
    assert rep["recommended_arm"] is None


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
