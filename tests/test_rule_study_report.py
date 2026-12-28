"""Tests for scripts/rule_study_report.py (pre-registered rule-study read)."""
from __future__ import annotations

import bisect
import functools
import json
from dataclasses import replace
from datetime import date, timedelta

import pandas as pd
import pytest

from execution.rule_shadow import leg_returns
from execution.rule_studies import get_study
from scripts import rule_study_report as rpt
from settings import settings

S2 = get_study("s2_atr_stop")
# A small study so the synthetic cohorts stay readable; same rules as S2.
SMALL = replace(S2, planned_entries=24, min_divergent=6, min_comparable_closes=10, bootstrap_draws=2000)
TODAY = date(2026, 12, 30)  # inside the 26-week window


@pytest.fixture(autouse=True)
def _pinned_cli_clock_and_output(monkeypatch, tmp_path):
    """``rpt.main()`` reads the wall clock: past a study's hard stop it freezes a read
    under OUTPUT_DIR, which the whole run shares, and a frozen study opens no more
    shadow legs in later tests. Pin the CLI's date and give each test its own dir."""
    monkeypatch.setattr(rpt, "_today_et", lambda: TODAY)
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "output"))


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

# The synthetic entry books and the sleeve simulations below were calibrated on
# the 2026-11-25 calendar from midnight ET. Pin the fixtures' calendar so they
# stay the same books: amendment 8 re-based the registered S3 to start at an
# instant inside 2026-11-25 (rebased_at), which the fixture leaves out (the
# registered date and instant are pinned in tests/test_rule_studies.py; the
# re-base's own filtering is tested in tests/test_s3_no_caps_rebase.py with the real instant).
S3 = replace(get_study("s3_entry_rules"), start_date=date(2026, 11, 25), rebased_at=None)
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
    # Amendment 8: the control has no caps; B, C and G each put one back.
    assert rpt.profile_difference(S3, "B") == "sector cap off -> 2"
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
    assert b["p_holm"] == pytest.approx(7 * b["p_value"])  # B has the smallest p; 7 treatment arms (H added)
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


def test_open_sleeve_leg_with_unknown_fees_is_estimated_not_dropped():
    """An open sleeve leg whose real entry fees are unknown is booked exactly
    like a shadow leg (cost-model entry + exit) and flagged, so one unknown fee
    never makes the arm permanently unmeasurable (contradicts None)."""
    days = DAYS[:6]
    today = days[5]
    sym = rpt.StoredCloses(_series(days, [100, 101, 103, 102, 104, 150]), today)
    spy = rpt.StoredCloses(_series(days, [400] * 6), today)
    cal = rpt.session_days(days[0], today)
    pos = {d: i for i, d in enumerate(cal)}
    shadow = _e_leg(ENT, "B", days[1], "O", W, None, status="open")
    shadow["source_entry_price"] = 100.5
    want = rpt._leg_book(shadow, sym, spy, 1.0, cal, pos, cal[-1])
    for bad in (None, float("nan"), -1.0):
        sleeve = dict(shadow, **{rpt.SLEEVE_ENTRY_FEES_KEY: bad})
        got = rpt._leg_book(sleeve, sym, spy, 1.0, cal, pos, cal[-1])
        assert got["unmeasured"] is None and got["fees_estimated"] is True
        assert got["values"] == pytest.approx(want["values"])
    assert want["fees_estimated"] is False
    # Known fees: the real entry fees, only the exit cost estimated (not flagged).
    known = rpt._leg_book(dict(shadow, **{rpt.SLEEVE_ENTRY_FEES_KEY: 0.0}), sym, spy, 1.0, cal, pos, cal[-1])
    assert known["unmeasured"] is None and known["fees_estimated"] is False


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


def _stored_closes(cal, today, c):
    """A ``StoredCloses`` of the close array ``c`` (one close per session of ``cal``)
    without the pandas round trip (keeps the simulations fast). Exactly
    ``{cal[k]: float(c[k]) for k in range(len(cal)) if cal[k] < today}``: ``cal`` is
    ``rpt.session_days`` output (sorted, unique), so the sessions before ``today``
    are a prefix and ``dates`` is that prefix."""
    sc = rpt.StoredCloses(None, today)
    k = bisect.bisect_left(cal, today)
    sc.dates = cal[:k]
    sc.closes = dict(zip(sc.dates, c[:k].tolist()))
    sc.last = sc.dates[-1]
    return sc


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
    exit_stamps = [s + pd.Timedelta(hours=2) for s in stamps]
    observed = {d.isoformat() for d in read}

    def stored(c):
        return _stored_closes(cal, today, c)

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
                         "exit_ts": exit_stamps[j]})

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
                        lambda self, study_id, *, strict=False, since=None: seen.setdefault("id", study_id) and {"2026-11-25"}, raising=False)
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
        def observed_sessions(self, study_id, *, strict=False, since=None):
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
# Stage 2: the paper-sleeve read (S3), on the shadow's method
# =============================================================================

CASH = 5000.0
WINDOW = [DAYS[0].isoformat(), DAYS[-1].isoformat()]


def _sid(arm, study=ENT):
    return f"rulearm/{study.study_id}/{arm}"


@functools.lru_cache(maxsize=None)  # pure, and the simulations ask for the same (session, time) many times
def _utc(day, hhmm):
    return (pd.Timestamp(f"{day.isoformat()} {hhmm}", tz="America/New_York").tz_convert("UTC")
            .tz_localize(None).isoformat())


def _closed_row(arm, sym, day, entry, exit_, *, qty=1.0, fees=0.0, exit_day=None, side="BUY"):
    return {"strategy_id": _sid(arm), "symbol": sym, "side": side, "qty": qty,
            "entry_ts": _utc(day, "10:00"), "entry_price": entry,
            "exit_ts": _utc(exit_day or day, "15:00"), "exit_price": exit_,
            "realized_pnl": (exit_ - entry) * qty - fees, "close_reason": "signal_sell"}


def _sleeve_legs(closed=(), opens=None, entry_ts=None, fees=None, study=ENT):
    return rpt.sleeve_legs_from_rows(study, list(closed), opens or {}, entry_ts or {}, fees or {})


def _calendar(window, today=ENT_TODAY):
    """The book calendar window of a read starting at ``window[0]``: through
    the last completed session before ``today``."""
    return [window[0], rpt.session_days(date.fromisoformat(window[0]), today)[-1].isoformat()]


def _frozen_shadow(mean_d=None, window=None, today=ENT_TODAY):
    """A frozen shadow read as freeze_or_load_read prints it (results per arm,
    its today_et and book calendar)."""
    window = window or WINDOW
    return {"frozen_read_path": "/tmp/s3_read.json", "read_window": window, "today_et": today.isoformat(),
            "book": {"calendar_window": _calendar(window, today)},
            "results": {arm: {"mean_d": (mean_d or {}).get(arm)} for arm in ENT.treatment_arms}}


def _coverage(days=DAYS, arms="ABCFG", attempted=10, study=ENT, entry_reason=None):
    """The runner's cycle_ran rows: every run arm covered on every session."""
    return [{"session_date": d.isoformat(), "strategy_id": _sid(a, study), "reason": "cycle_ran", "count": 0,
             "attempted": attempted, "entry_reason": entry_reason, "cycle_id": f"c-{d}"}
            for d in days for a in arms]


FULL = object()


def _sleeve_read(legs, shadow=None, *, capacity=FULL, capacity_error=None, observed=None, today=ENT_TODAY,
                 benchmark="flat", leg_closes=None, extra_capacity=(), **kw):
    if capacity is FULL:
        capacity = _coverage() + list(extra_capacity)
    return rpt.build_sleeve_read(
        ENT, shadow, today, sleeve_legs=legs, observed_sessions=_obs() if observed is None else observed,
        benchmark=_flat_spy() if isinstance(benchmark, str) else benchmark,
        leg_closes={} if leg_closes is None else leg_closes,
        capacity=None if capacity is None else list(capacity), capacity_error=capacity_error,
        sleeve_cash=CASH, **kw)


def _winning_b(days=DAYS, a_ret=0.0, b_extra=0.01):
    """A: one flat leg a day; B: A plus one extra leg that gains b_extra (same session)."""
    rows = []
    for i, d in enumerate(days):
        rows.append(_closed_row("A", f"S{i}", d, 100.0, 100.0 * (1 + a_ret), qty=10.0))
        rows.append(_closed_row("B", f"S{i}", d, 100.0, 100.0 * (1 + a_ret), qty=10.0))
        rows.append(_closed_row("B", f"X{i}", d, 100.0, 100.0 * (1 + b_extra + 0.002 * ((i % 3) - 1)), qty=10.0))
        rows.append(_closed_row("C", f"S{i}", d, 100.0, 100.0 * (1 + a_ret), qty=10.0))
    return rows


def test_run_arms_skip_the_sizing_only_arms():
    from execution.rule_arm_sleeves import sizing_only_arms

    assert sizing_only_arms(S3) == {"D", "E"}  # the runner's rule, not hard-coded letters
    assert rpt.sleeve_run_arms(S3) == ("A", "B", "C", "F", "G", "H")
    assert rpt._sizing_only_floor(S3, "D") is not None and rpt._sizing_only_floor(S3, "E") is not None
    assert rpt.sleeve_strategy_ids(S3) == [f"rulearm/s3_entry_rules/{a}" for a in "ABCFGH"]


def test_sleeve_legs_from_rows_use_real_fills_and_fees():
    d = DAYS[0]
    closed = [_closed_row("A", "AAA", d, 100.0, 103.0, qty=2.0, fees=1.0),
              _closed_row("B", "SHRT", d, 100.0, 90.0, side="SELL"),
              _closed_row("D", "DDD", d, 100.0, 101.0)]  # a sizing-only arm: never a sleeve leg
    opens = {_sid("B"): [{"symbol": "bbb", "qty": 4.0, "avg_entry_price": 50.0}]}
    legs = _sleeve_legs(closed, opens, {(_sid("B"), "BBB"): _utc(d, "10:30")}, {(_sid("B"), "BBB"): 0.4})
    assert set(legs) == {"A", "B", "C", "F", "G", "H"}
    (a,) = legs["A"]
    assert a["notional"] == 200.0 and a["net_ret"] == pytest.approx((6.0 - 1.0) / 200.0)
    assert a["status"] == "closed" and a["exit_price"] == 103.0
    short, bbb = legs["B"]
    assert short["status"].startswith("short")  # never a sleeve leg: the book leaves it unmeasured
    assert bbb["status"] == "open" and bbb["notional"] == 200.0 and bbb[rpt.SLEEVE_ENTRY_FEES_KEY] == 0.4
    # Unknown open fees stay None (never charged 0; the book estimates them).
    legs = _sleeve_legs(opens=opens, entry_ts={(_sid("B"), "BBB"): _utc(d, "10:30")})
    assert legs["B"][0][rpt.SLEEVE_ENTRY_FEES_KEY] is None


def _beta_world(beta=1.0, mu=0.0025, start=date(2026, 4, 1), end=date(2027, 3, 1), names=()):
    """SPY drifting ``mu`` a session (a +-5% market over the read) and names
    that move exactly beta x SPY: zero edge, every excess return 0."""
    import numpy as np

    cal = rpt.session_days(start, end)
    rng = np.random.default_rng(3)
    m = rng.normal(mu, 0.01, len(cal))
    spy = pd.Series(400.0 * np.cumprod(1 + m), index=pd.to_datetime(cal))
    closes = {n: pd.Series(100.0 * np.cumprod(1 + beta * m), index=pd.to_datetime(cal)) for n in names}
    return cal, spy, closes


@pytest.mark.parametrize("mu", [0.0025, -0.0025])
def test_sleeve_book_is_market_adjusted_so_a_market_move_is_not_an_edge(mu):
    """B holds twice A's exposure to beta-1.5 names in a +-5% market: raw P&L
    says B won (or lost) by ~the market move; the beta-adjusted book says 0."""
    days = DAYS[:10]
    names = [f"N{i}" for i in range(2 * len(days))]
    cal, spy, closes = _beta_world(beta=1.5, mu=mu, names=names)
    pos = {d: i for i, d in enumerate(cal)}
    rows, raw = [], {"A": 0.0, "B": 0.0}
    for i, d in enumerate(days):
        j = pos[d]
        for arm, syms in (("A", [names[2 * i]]), ("B", [names[2 * i], names[2 * i + 1]])):
            for s in syms:
                c = closes[s]
                p0, px = float(c.iloc[j - 1]), float(c.iloc[j + 5])  # entry at the prior close
                r = _closed_row(arm, s, d, p0, px, qty=1.0, exit_day=cal[j + 5])
                rows.append(r)
                raw[arm] += r["realized_pnl"] / CASH
    shadow = _frozen_shadow({"B": 0.001}, window=[days[0].isoformat(), days[-1].isoformat()])
    blk = _sleeve_read(_sleeve_legs(rows), shadow, observed=_obs(days), benchmark=spy, leg_closes=closes)
    b = blk["arms"]["B"]
    assert abs(raw["B"] - raw["A"]) > 1e-3  # the raw sleeve difference is the market move
    assert b["sleeve_d"] == pytest.approx(0.0, abs=2e-5) and b["beta_fallback"] == 0
    # Never a contradiction on a pure market move: the adjusted D has no
    # divergent weeks at all, so there is nothing to compare (None, not False).
    assert b["sleeve_contradicts"] is None and "too few divergent sleeve weeks" in b["contradicts_reason"]


def test_open_positions_pay_their_entry_fees_and_the_model_exit_cost():
    d = DAYS[-3]
    opens = {_sid("B"): [{"symbol": "OOO", "qty": 10.0, "avg_entry_price": 100.0}]}
    ets = {(_sid("B"), "OOO"): _utc(d, "10:00")}
    closes = {"OOO": _flat_spy(price=100.0)}

    def book(fees):
        blk = _sleeve_read(_sleeve_legs(opens=opens, entry_ts=ets, fees={(_sid("B"), "OOO"): fees}),
                           leg_closes=closes)
        return blk["arms"]["B"]

    free, paid = book(0.0), book(5.0)
    exit_cost = rpt._sleeve_open_cost(100.0, 100.0, 10.0, None, 0.0)
    assert exit_cost is not None and exit_cost < 0  # the model's exit cost is charged
    assert free["book_total"] == pytest.approx((1000.0 / CASH) * exit_cost)
    assert paid["book_total"] - free["book_total"] == pytest.approx(-5.0 / CASH)
    assert free["open"] == 1 and free["legs_unmeasured"] == 0
    assert free["legs_entry_fees_estimated"] == 0
    # Unknown fees: estimated with the cost model (entry + exit, like a shadow
    # leg) and counted, never 0 and never a permanently unmeasured arm.
    unknown = book(None)
    from execution.rule_shadow import leg_returns

    _g, net = leg_returns(100.0, 100.0, qty=10.0, market_cap=None)
    assert unknown["legs_unmeasured"] == 0 and unknown["unmeasured_reason"] is None
    assert unknown["legs_entry_fees_estimated"] == 1
    assert unknown["book_total"] == pytest.approx((1000.0 / CASH) * net)
    assert unknown["book_total"] < free["book_total"]  # the estimate charges an entry cost too


@pytest.mark.parametrize("shadow_mean, expected", [
    (0.002, False),    # sleeve agrees with the shadow
    (-0.002, True),    # sleeve on the other side, far beyond SLEEVE_CONTRADICT_SE
    (0.0, None),       # no shadow direction
    (None, None),      # shadow D unmeasured
])
def test_sleeve_contradicts_truth_table(shadow_mean, expected):
    blk = _sleeve_read(_sleeve_legs(_winning_b()), _frozen_shadow({"B": shadow_mean}))
    b = blk["arms"]["B"]
    assert b["sleeve_d"] > 0 and b["sleeve_d_se"] is not None and b["sleeve_d"] > 3 * b["sleeve_d_se"]
    assert b["sleeve_contradicts"] is expected
    assert (b["contradicts_reason"] is None) is (expected is not None)
    assert blk["pending"] is None and blk["status"] == rpt.SLEEVE_STATUS_PROGRESS  # ready to freeze


@pytest.mark.parametrize("loss, expected", [
    (-0.0100, False),  # sleeve D ~ -0.43 SE: inside SLEEVE_CONTRADICT_SE, not a contradiction
    (-0.0105, True),   # ~ -0.87 SE: beyond 0.5 SE (was inside the old 1.0 SE)
])
def test_contradicts_needs_more_than_contradict_se(loss, expected):
    # B's edge is noise around zero; only a sum beyond SLEEVE_CONTRADICT_SE contradicts.
    assert rpt.SLEEVE_CONTRADICT_SE == 0.5
    rows = []
    for i, d in enumerate(DAYS):
        rows.append(_closed_row("A", f"S{i}", d, 100.0, 100.0, qty=10.0))
        rows.append(_closed_row("B", f"S{i}", d, 100.0, 100.0, qty=10.0))
        rows.append(_closed_row("B", f"X{i}", d, 100.0, 100.0 * (1 + (0.01 if i % 2 else loss)), qty=10.0))
    b = _sleeve_read(_sleeve_legs(rows), _frozen_shadow({"B": 0.001}))["arms"]["B"]
    assert b["sleeve_d"] < 0 and abs(b["sleeve_d"]) < b["sleeve_d_se"]
    assert (abs(b["sleeve_d"]) > rpt.SLEEVE_CONTRADICT_SE * b["sleeve_d_se"]) is expected
    assert b["sleeve_contradicts"] is expected


@pytest.mark.parametrize("shadow_mean", [0.003, -0.003, 0.0, None])
def test_identical_arms_never_contradict(shadow_mean):
    blk = _sleeve_read(_sleeve_legs(_winning_b()), _frozen_shadow({"C": shadow_mean}))
    c = blk["arms"]["C"]  # C's sleeve traded exactly A's trades
    assert c["sleeve_d"] == 0.0 and c["sleeve_contradicts"] is not True
    assert c["sleeve_contradicts"] in (False, None)


def _short_row(arm, sym, day, exit_=95.0, qty=10.0):
    return _closed_row(arm, sym, day, 100.0, exit_, qty=qty, side="SELL")


def _untimed_row(arm, sym, day):
    return dict(_closed_row(arm, sym, day, 100.0, 101.0, qty=10.0), entry_ts=None)


def _nopnl_row(arm, sym, day, qty=10.0):
    """A closed sleeve trade with no realized P&L: never measurable, and the
    add-back cannot account for it (lost evidence that counts in the guard)."""
    return dict(_closed_row(arm, sym, day, 100.0, 100.0, qty=qty), realized_pnl=None)


def _noisy_b(days=DAYS, b_extra=0.01, fill=0.0001):
    """_winning_b with B filling A's shared names slightly off (a different
    weight on every shared key: fill notional over the cash)."""
    rows = []
    for i, d in enumerate(days):
        rows.append(_closed_row("A", f"S{i}", d, 100.0, 100.0, qty=10.0))
        rows.append(_closed_row("B", f"S{i}", d, 100.0 * (1 + fill), 100.0, qty=10.0))
        rows.append(_closed_row("B", f"X{i}", d, 100.0, 100.0 * (1 + b_extra + 0.002 * ((i % 3) - 1)), qty=10.0))
    return rows


def test_one_short_among_measured_legs_is_dropped_pairwise_not_a_dead_arm():
    """One never-measurable sleeve leg (a short) no longer removes the check
    from its arm: its key leaves both books and it counts as lost evidence."""
    shadow = _frozen_shadow({"B": -0.002})
    base = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["B"]
    assert base["sleeve_contradicts"] is True and base["lost_evidence_share"] == 0.0
    assert base["legs_measured"] == base["legs_total"] == base["legs"]
    blk = _sleeve_read(_sleeve_legs(_winning_b() + [_short_row("B", "SHRT", DAYS[5])]), shadow)
    b = blk["arms"]["B"]
    assert b["legs_unmeasured"] == 1 and b["legs"] == base["legs"] + 1
    assert b["legs_measured"] == base["legs_measured"] and b["legs_total"] == base["legs_total"] + 1
    assert b["unmeasured_reason"] == "arm B: 1 sleeve legs unmeasured"  # informational only
    assert b["lost_evidence_share_arm"] == pytest.approx(1 / 44)  # 1 of B's 44 divergent legs
    assert b["lost_evidence_share"] == pytest.approx(1 / 44) and b["legs_lost"] == 1  # pooled (A has none)
    assert b["legs_lost_unaccounted"] == 0 and b["unaccounted_share"] == 0.0  # the add-back booked its P&L
    assert b["lost_evidence_share_control"] is None
    assert b["sleeve_contradicts"] is True and b["contradicts_reason"] is None
    assert b["sleeve_d"] == base["sleeve_d"] and b["sleeve_d_se"] == base["sleeve_d_se"]
    assert b["book_total"] == base["book_total"]
    # The short's realized P&L (-5% x 0.2) is the add-back, never market-adjusted.
    assert b["dropped_raw_pnl"] == pytest.approx(-0.01) and b["addback_unadjusted"] == 1
    assert b["sleeve_d_with_dropped"] == pytest.approx(base["sleeve_d"] - 0.01)
    assert b["contradicts_fired"] == "both"
    assert blk["pending"] is None and blk["max_lost_evidence_share"] == rpt.SLEEVE_MAX_LOST_EVIDENCE_SHARE
    # The short's (symbol, entry session) key leaves BOTH books: A's measured
    # leg on that key (a +5% winner) no longer moves D ...
    a_leg = _closed_row("A", "SHRT", DAYS[5], 100.0, 105.0, qty=10.0)
    both = _sleeve_read(_sleeve_legs(_winning_b() + [_short_row("B", "SHRT", DAYS[5]), a_leg]), shadow)
    assert both["arms"]["B"]["sleeve_d"] == base["sleeve_d"]
    assert both["arms"]["A"]["book_total"] == pytest.approx(0.2 * 0.05)  # A's own book keeps it
    # ... while without the short it is A's leg alone and D falls by its return.
    only_a = _sleeve_read(_sleeve_legs(_winning_b() + [a_leg]), shadow)["arms"]["B"]
    assert only_a["sleeve_d"] == pytest.approx(base["sleeve_d"] - 0.2 * 0.05)
    # Both sides hold the key, so neither leg is divergent (a weight difference
    # on a shared key is fill noise); its P&L still enters the add-back, X - A.
    for qty in (10.0, 20.0):
        a_q = _closed_row("A", "SHRT", DAYS[5], 100.0, 105.0, qty=qty)
        b = _sleeve_read(_sleeve_legs(_winning_b() + [_short_row("B", "SHRT", DAYS[5]), a_q]), shadow)["arms"]["B"]
        assert b["sleeve_d"] == base["sleeve_d"] and b["legs_lost"] == 0
        assert b["lost_evidence_share"] == pytest.approx(0.0) and b["sleeve_contradicts"] is True
        assert b["dropped_raw_pnl"] == pytest.approx(-0.05 * 0.2 - 0.05 * qty * 100.0 / CASH)
        assert b["addback_legs"] == 2 and b["addback_unadjusted"] == 1  # A's long is adjusted (flat SPY)
    # One lost A-only leg: pooled 1 of 44 divergent legs, measured on the rest.
    b = _sleeve_read(_sleeve_legs(_winning_b() + [_short_row("A", "ASHT", DAYS[5])]), shadow)["arms"]["B"]
    assert b["lost_evidence_share_control"] == 1.0 and b["lost_evidence_share"] == pytest.approx(1 / 44)
    assert b["sleeve_contradicts"] is True


@pytest.mark.parametrize("n_short, blocked", [(4, False), (5, True)])
def test_pooled_lost_evidence_share_above_ten_percent_withholds_contradicts(n_short, blocked):
    # The sleeve agrees with the shadow (no contradiction): only then may lost
    # evidence withhold the read, turning that False into None.
    rows = _winning_b() + [_nopnl_row("B", f"SH{i}", DAYS[i]) for i in range(n_short)]
    blk = _sleeve_read(_sleeve_legs(rows), _frozen_shadow({"B": 0.002}))
    b = blk["arms"]["B"]
    share = n_short / (43 + n_short)  # 4/47 = 8.5%, 5/48 = 10.4%
    assert b["unaccounted_share"] == pytest.approx(share) and b["unaccounted_weight_share"] == pytest.approx(share)
    assert b["legs_lost"] == b["legs_lost_unaccounted"] == n_short and b["dropped_open_legs"] == n_short
    assert b["sleeve_d"] is not None  # measured on the surviving legs
    text = rpt.format_report(dict(_e_report(_entry_legs()), sleeves=blk))
    assert (f"[lost evidence {n_short} legs ({n_short} not accounted for: {share:.1%} of divergent legs / "
            f"{share:.1%} of notional); all lost: {share:.1%} / {share:.1%}") in text
    assert "left out of the book (dropped pairwise): arm B:" in text
    if blocked:
        assert b["sleeve_contradicts"] is None and b["contradicts_reason"].startswith("lost evidence")
        assert "10.4% of divergent legs" in b["contradicts_reason"]
    else:
        assert b["sleeve_contradicts"] is False and b["contradicts_reason"] is None


def test_lost_evidence_never_turns_a_contradiction_into_none():
    """W1: a book that contradicts the shadow stays True however much
    evidence is lost; the lost-evidence guard can only withhold a False."""
    rows = _winning_b() + [_nopnl_row("B", f"SH{i}", DAYS[i]) for i in range(8)]  # 8/51 = 15.7% lost
    b = _sleeve_read(_sleeve_legs(rows), _frozen_shadow({"B": -0.002}))["arms"]["B"]
    assert b["unaccounted_share"] == pytest.approx(8 / 51) and b["legs_lost_unaccounted"] == 8
    assert b["sleeve_contradicts"] is True and b["contradicts_fired"] == "book"
    assert b["contradicts_reason"] is None
    # The same lost evidence with a book that agrees: None, with the reason.
    b = _sleeve_read(_sleeve_legs(rows), _frozen_shadow({"B": 0.002}))["arms"]["B"]
    assert b["sleeve_contradicts"] is None and b["contradicts_reason"].startswith("lost evidence")


def test_lost_legs_the_add_back_accounts_for_do_not_withhold_the_read():
    """Five dropped shorts with a realized P&L: 10.4% of the divergent legs
    are lost, but the add-back books every one, so none counts in the guard."""
    rows = _winning_b() + [_short_row("B", f"SH{i}", DAYS[i], exit_=100.0) for i in range(5)]
    b = _sleeve_read(_sleeve_legs(rows), _frozen_shadow({"B": -0.002}))["arms"]["B"]
    assert b["legs_lost"] == 5 and b["lost_evidence_share"] == pytest.approx(5 / 48)
    assert b["legs_lost_unaccounted"] == 0 and b["unaccounted_share"] == 0.0 and b["addback_legs"] == 5
    assert b["sleeve_contradicts"] is True and b["contradicts_reason"] is None


def _winning_b_on(extra_days):
    """_winning_b with B's extra (divergent) legs only on ``extra_days``."""
    keep = {f"X{DAYS.index(d)}" for d in extra_days}
    return [r for r in _winning_b() if not r["symbol"].startswith("X") or r["symbol"] in keep]


def test_lost_evidence_needs_at_least_two_lost_legs():
    """B has 8 divergent legs (one every sixth session) and agrees with the
    shadow. One unaccounted A leg (1 of 9 = 11.1%) never withholds the read;
    two (2 of 10 = 20%) do."""
    shadow = _frozen_shadow({"B": 0.002})
    rows = _winning_b_on(DAYS[::6])
    one = _sleeve_read(_sleeve_legs(rows + [_nopnl_row("A", "AS0", DAYS[1])]), shadow)["arms"]["B"]
    assert one["legs_lost_unaccounted"] == 1 and one["unaccounted_share"] == pytest.approx(1 / 9)
    assert one["sleeve_contradicts"] is False
    two = _sleeve_read(_sleeve_legs(rows + [_nopnl_row("A", f"AS{i}", DAYS[i]) for i in (1, 2)]),
                       shadow)["arms"]["B"]
    assert two["legs_lost_unaccounted"] == 2 and two["sleeve_contradicts"] is None
    assert two["contradicts_reason"].startswith("lost evidence")


def test_a_trade_without_entry_time_is_lost_evidence_of_its_arm():
    shadow = _frozen_shadow({"B": -0.002, "C": -0.002})
    base = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["B"]
    b = _sleeve_read(_sleeve_legs(_winning_b() + [_untimed_row("B", "NT", DAYS[3])]), shadow)["arms"]["B"]
    assert b["legs_without_entry_time"] == 1 and b["legs"] == base["legs"]  # never placed on a day
    assert b["legs_total"] == base["legs_total"] + 1
    assert b["lost_evidence_share_arm"] == pytest.approx(1 / 44)  # numerator AND denominator
    assert b["sleeve_contradicts"] is True and b["sleeve_d"] == base["sleeve_d"]
    assert b["dropped_raw_pnl"] == pytest.approx(0.01 * 0.2) and b["addback_unadjusted"] == 1  # no session
    assert "1 sleeve trades without an entry time" in b["unmeasured_reason"]
    # Five untimed trades with a realized P&L: lost, but accounted for by the add-back.
    rows = _winning_b() + [_untimed_row("B", f"NT{i}", DAYS[i]) for i in range(5)]
    b = _sleeve_read(_sleeve_legs(rows), shadow)["arms"]["B"]
    assert b["lost_evidence_share"] == pytest.approx(5 / 48) and b["legs_lost_unaccounted"] == 0
    assert b["sleeve_contradicts"] is True
    # Five untimed trades without one: unaccounted, 10.4% > 10% (a book that agrees: None).
    rows = _winning_b() + [dict(_untimed_row("B", f"NT{i}", DAYS[i]), realized_pnl=None) for i in range(5)]
    b = _sleeve_read(_sleeve_legs(rows), _frozen_shadow({"B": 0.002}))["arms"]["B"]
    assert b["unaccounted_share"] == pytest.approx(5 / 48) and b["sleeve_contradicts"] is None
    # A's untimed trade is lost evidence in every pair (pooled with the arm's legs).
    blk = _sleeve_read(_sleeve_legs(_winning_b() + [_untimed_row("A", "NTA", DAYS[3])]), shadow)
    assert blk["arms"]["B"]["lost_evidence_share"] == pytest.approx(1 / 44)
    assert blk["arms"]["B"]["sleeve_contradicts"] is True
    assert blk["arms"]["C"]["lost_evidence_share_control"] == 1.0 and blk["arms"]["C"]["legs_lost"] == 1


def test_sleeve_divergence_is_by_key_not_by_fill_noise_weight():
    """Shared names filled at slightly different prices are not divergent in
    the sleeve read, so they never pad the lost-share denominator."""
    shadow = _frozen_shadow({"B": -0.002})
    b = _sleeve_read(_sleeve_legs(_noisy_b()), shadow)["arms"]["B"]
    assert b["divergent_legs"] == 43  # B's X legs only, not 43 + 2 x 43 weight-mismatched S legs
    # Under the shadow's (key, weight) rule the 5 shorts would be 5/134 = 3.7%;
    # by key they are 5 of 48 divergent legs: 10.4% > 10%.
    rows = _noisy_b() + [_nopnl_row("B", f"SH{i}", DAYS[i]) for i in range(5)]
    b = _sleeve_read(_sleeve_legs(rows), _frozen_shadow({"B": 0.002}))["arms"]["B"]
    assert b["unaccounted_share"] == pytest.approx(5 / 48) and b["sleeve_contradicts"] is None


def test_fill_noise_alone_is_not_a_divergent_week():
    """B holds exactly A's names at slightly different fills: D is non-zero
    every week, but no leg diverges by key, so there are no divergent weeks."""
    rows = []
    for i, d in enumerate(DAYS):
        rows.append(_closed_row("A", f"S{i}", d, 100.0, 101.0, qty=10.0))
        rows.append(_closed_row("B", f"S{i}", d, 100.05, 101.0 + 0.3 * ((i % 3) - 1), qty=10.0))
    b = _sleeve_read(_sleeve_legs(rows), _frozen_shadow({"B": -0.002}))["arms"]["B"]
    assert abs(b["sleeve_d"]) > 0 and b["weeks"] == 10 and b["divergent_legs"] == 0
    assert b["nonzero_weeks"] == 0 and b["sleeve_contradicts"] is None
    assert "too few divergent sleeve weeks" in b["contradicts_reason"]


def test_an_untimed_trade_drops_its_symbol_from_both_books_and_divergent_sets():
    shadow = _frozen_shadow({"B": -0.002})
    base = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["B"]
    a_q = _closed_row("A", "Q", DAYS[2], 100.0, 110.0, qty=10.0)  # A's twin of B's untimed Q
    b = _sleeve_read(_sleeve_legs(_winning_b() + [a_q, _untimed_row("B", "Q", DAYS[2])]), shadow)["arms"]["B"]
    assert b["dropped_symbols"] == ["Q"]
    assert b["sleeve_d"] == base["sleeve_d"]  # A's +10% Q leg left A's book in this pair
    # A's dropped Q leaves A's divergent set (neither numerator nor denominator);
    # B's untimed trade stays lost on B's side.
    assert b["lost_evidence_share_control"] is None
    assert b["lost_evidence_share_arm"] == pytest.approx(1 / 44) and b["legs_lost"] == 1
    # Add-back: B's untimed Q (+1% x 0.2, raw) minus A's dropped Q (+10% x 0.2, flat SPY).
    assert b["dropped_raw_pnl"] == pytest.approx(0.002 - 0.02)
    assert b["sleeve_contradicts"] is True and b["contradicts_fired"] == "both"
    # No twin on the other side: nothing is dropped, only the untimed trade counts.
    b = _sleeve_read(_sleeve_legs(_winning_b() + [_untimed_row("B", "NT", DAYS[2])]), shadow)["arms"]["B"]
    assert b["dropped_symbols"] == [] and b["sleeve_contradicts"] is True


def test_dropped_notional_share_above_ten_percent_withholds_contradicts():
    shadow = _frozen_shadow({"B": 0.002})  # a book that agrees: lost evidence may withhold it
    big = _nopnl_row("B", "BIG", DAYS[4], qty=100.0)
    # One big lost leg: 18.9% of the divergent notional, but a single lost leg.
    b = _sleeve_read(_sleeve_legs(_winning_b() + [big]), shadow)["arms"]["B"]
    assert b["unaccounted_weight_share"] == pytest.approx(10000.0 / 53000.0) and b["sleeve_contradicts"] is False
    # Two lost legs: 2 of 45 legs (4.4%) but 11000 of 54000 notional (20.4%).
    small = _nopnl_row("B", "SML", DAYS[5])
    b = _sleeve_read(_sleeve_legs(_winning_b() + [big, small]), shadow)["arms"]["B"]
    assert b["unaccounted_share"] == pytest.approx(2 / 45)
    assert b["unaccounted_weight_share"] == pytest.approx(11000.0 / 54000.0)
    assert b["sleeve_contradicts"] is None and "20.4% of divergent notional" in b["contradicts_reason"]


def test_unknown_divergent_notional_withholds_instead_of_passing():
    """W4: two lost legs whose notional is unknown (no quantity): the count
    share is only 2 of 45, but the notional guard cannot pass silently."""
    unk = [dict(_closed_row("B", f"UNK{i}", DAYS[3 + i], 100.0, 100.0, qty=10.0), qty=None) for i in range(2)]
    b = _sleeve_read(_sleeve_legs(_winning_b() + unk), _frozen_shadow({"B": 0.002}))["arms"]["B"]
    assert b["unaccounted_share"] == pytest.approx(2 / 45) and b["unaccounted_weight_share"] is None
    assert b["divergent_notional_unknown"] is True
    assert b["sleeve_contradicts"] is None and "divergent notional unknown" in b["contradicts_reason"]
    # It still never withholds a contradiction.
    b = _sleeve_read(_sleeve_legs(_winning_b() + unk), _frozen_shadow({"B": -0.002}))["arms"]["B"]
    assert b["sleeve_contradicts"] is True


def test_an_untimed_trade_realized_after_the_pin_is_not_added_back():
    """W5: an untimed closed trade that exits after the last book session is
    realized after the pin: no add-back, a dropped leg without a realized P&L."""
    late = dict(_untimed_row("B", "LATE", DAYS[3]), exit_ts=_utc(ENT_TODAY, "15:00"))
    b = _sleeve_read(_sleeve_legs(_winning_b() + [late]), _frozen_shadow({"B": 0.002}))["arms"]["B"]
    assert b["legs_without_entry_time"] == 1 and b["dropped_open_legs"] == 1
    assert b["dropped_raw_pnl"] is None and b["addback_legs"] == 0 and b["legs_lost_unaccounted"] == 1


def test_a_shared_key_with_a_leg_the_add_back_cannot_use_adds_nothing():
    """W3: B's short and A's trade without a net return share (SHK, session):
    the key is dropped from both books, adds nothing, and both legs are
    unaccounted (numerator and denominator)."""
    rows = _winning_b() + [_short_row("B", "SHK", DAYS[5]), _nopnl_row("A", "SHK", DAYS[5])]
    b = _sleeve_read(_sleeve_legs(rows), _frozen_shadow({"B": 0.002}))["arms"]["B"]
    assert b["shared_key_legs_unaccounted"] == 2 and b["legs_lost_unaccounted"] == 2
    assert b["unaccounted_share"] == pytest.approx(2 / 45)
    assert b["dropped_raw_pnl"] is None and b["addback_legs"] == 0  # B's short P&L is not added alone
    # Both legs realized: the key adds back both, X minus A.
    a_ok = _closed_row("A", "SHK", DAYS[5], 100.0, 105.0, qty=10.0)
    b = _sleeve_read(_sleeve_legs(_winning_b() + [_short_row("B", "SHK", DAYS[5]), a_ok]),
                     _frozen_shadow({"B": 0.002}))["arms"]["B"]
    assert b["shared_key_legs_unaccounted"] == 0 and b["addback_legs"] == 2
    assert b["dropped_raw_pnl"] == pytest.approx(-0.05 * 0.2 - 0.05 * 0.2)


def test_an_open_delisted_arm_only_loser_vetoes_through_a_stale_mark():
    """W2: B's open HLT (never sold) is dropped from the pair (A holds an
    untimed HLT trade). Its last stored close after entry (the last book
    session: a stored bar, not a halt) shows -60%: the stale mark adds it back
    and the sleeve contradicts a positive shadow."""
    opens = {_sid("B"): [{"symbol": "HLT", "qty": 10.0, "avg_entry_price": 100.0}]}
    ets = {(_sid("B"), "HLT"): _utc(DAYS[3], "10:00")}
    closes = {"HLT": pd.Series([100.0] * (len(DAYS) - 4) + [40.0], index=pd.to_datetime(DAYS[3:]))}
    shadow = _frozen_shadow({"B": 0.002})
    base = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["B"]
    assert base["sleeve_contradicts"] is False
    legs = _sleeve_legs(_winning_b() + [_untimed_row("A", "HLT", DAYS[2])], opens=opens, entry_ts=ets,
                        fees={(_sid("B"), "HLT"): 0.0})
    b = _sleeve_read(legs, shadow, leg_closes=closes)["arms"]["B"]
    assert b["dropped_symbols"] == ["HLT"] and b["addback_stale_marks"] == 1 and b["unpriced_open_legs"] == 0
    assert b["dropped_raw_pnl"] == pytest.approx(0.2 * (40.0 / 100.0 - 1.0) - 0.01 * 0.2)  # minus A's +1%
    assert b["sleeve_contradicts"] is True and b["contradicts_fired"] == "with_dropped"


@pytest.mark.parametrize("shadow_mean", [0.002, -0.002])
def test_a_halted_open_position_is_left_out_not_a_total_loss(shadow_mean):
    """Amendment 7: B's open HAL (never sold) has bars near its entry price
    that stop 5 completed sessions before the pin (more than
    CLOSE_PENDING_GRACE_SESSIONS: the runner's row_lost rule). Its value is
    unknown, so it is left out of both sides (adds nothing) and counts as one
    unaccounted lost leg; one leg is below SLEEVE_MIN_LOST_LEGS, so the read
    gives the same verdict as without it."""
    assert rpt.CLOSE_PENDING_GRACE_SESSIONS == 3
    opens = {_sid("B"): [{"symbol": "HAL", "qty": 10.0, "avg_entry_price": 100.0}]}
    ets = {(_sid("B"), "HAL"): _utc(DAYS[10], "10:00")}
    closes = {"HAL": pd.Series(100.5, index=pd.to_datetime(DAYS[10:-5]))}  # last bar DAYS[-6]
    legs = _sleeve_legs(_winning_b(), opens=opens, entry_ts=ets, fees={(_sid("B"), "HAL"): 0.0})
    shadow = _frozen_shadow({"B": shadow_mean})
    base = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["B"]
    blk = _sleeve_read(legs, shadow, leg_closes=closes)
    assert blk["pending"] is None  # 5 sessions old: a gap, not a pending close
    b = blk["arms"]["B"]
    assert b["unpriced_open_legs"] == 1 and b["unpriced_open_stale_close"] == 1
    assert b["addback_stale_marks"] == 0 and b["legs_lost_unaccounted"] == 1
    assert b["sleeve_d_with_dropped"] is None or b["sleeve_d_with_dropped"] == pytest.approx(b["sleeve_d"])
    assert b["sleeve_contradicts"] is base["sleeve_contradicts"]
    assert b["sleeve_contradicts"] is (shadow_mean < 0)  # B's book wins: only a negative shadow is contradicted


@pytest.mark.parametrize("shadow_mean", [0.002, -0.002])
def test_an_open_position_with_no_close_after_entry_is_left_out(shadow_mean):
    """Amendment 7: B's open NBR has no stored close at all: value unknown, so
    it adds nothing (no worst-case loss) and is one unaccounted lost leg."""
    opens = {_sid("B"): [{"symbol": "NBR", "qty": 10.0, "avg_entry_price": 100.0}]}
    ets = {(_sid("B"), "NBR"): _utc(DAYS[3], "10:00")}
    legs = _sleeve_legs(_winning_b(), opens=opens, entry_ts=ets, fees={(_sid("B"), "NBR"): 0.0})
    shadow = _frozen_shadow({"B": shadow_mean})
    base = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["B"]
    b = _sleeve_read(legs, shadow)["arms"]["B"]
    assert b["unpriced_open_legs"] == 1 and b["unpriced_open_stale_close"] == 0
    assert b["legs_lost_unaccounted"] == 1 and b["dropped_raw_pnl"] is None
    assert b["sleeve_contradicts"] is base["sleeve_contradicts"] is (shadow_mean < 0)


def _open_b_like(arm, sym, day, qty=10.0):
    return ({_sid(arm): [{"symbol": sym, "qty": qty, "avg_entry_price": 100.0}]},
            {(_sid(arm), sym): _utc(day, "10:00")}, {(_sid(arm), sym): 0.0})


def test_a_halted_position_keeps_its_loss_up_to_the_last_close():
    """Amendment 7 leaves out only the unknown part after the bars stop: a
    loss the book already saw (HAL down 40% before its halt) stays in D."""
    opens, ets, fees = _open_b_like("B", "HAL", DAYS[10])
    shadow = _frozen_shadow({"B": 0.002})
    base = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["B"]
    flat = {"HAL": pd.Series(100.0, index=pd.to_datetime(DAYS[10:-5]))}
    fell = {"HAL": pd.Series(60.0, index=pd.to_datetime(DAYS[10:-5]))}
    legs = _sleeve_legs(_winning_b(), opens=opens, entry_ts=ets, fees=fees)
    b_flat = _sleeve_read(legs, shadow, leg_closes=flat)["arms"]["B"]
    b_fell = _sleeve_read(legs, shadow, leg_closes=fell)["arms"]["B"]
    assert b_flat["sleeve_d"] == pytest.approx(base["sleeve_d"])
    assert b_fell["sleeve_d"] == pytest.approx(base["sleeve_d"] - 0.4 * 0.2)  # w = 0.2
    assert b_fell["unpriced_open_legs"] == 1 and b_fell["unpriced_open_stale_close"] == 1


def test_one_large_unpriced_position_withholds_the_verdict():
    """Amendment 7: one unpriced open leg is below SLEEVE_MIN_LOST_LEGS, but
    when it holds more than SLEEVE_MAX_LOST_EVIDENCE_SHARE of the divergent
    notional it still turns an agreeing read into None (never a veto), so one
    big unknown loss is never silently ignored. A contradiction stays True."""
    opens, ets, fees = _open_b_like("B", "BIG", DAYS[3], qty=200.0)
    legs = _sleeve_legs(_winning_b(), opens=opens, entry_ts=ets, fees=fees)
    pos = _sleeve_read(legs, _frozen_shadow({"B": 0.002}))["arms"]["B"]
    assert pos["unpriced_open_legs"] == 1 and pos["legs_lost_unaccounted"] == 1
    assert pos["unpriced_weight_share"] > rpt.SLEEVE_MAX_LOST_EVIDENCE_SHARE
    assert pos["sleeve_contradicts"] is None and "no usable close" in pos["contradicts_reason"]
    neg = _sleeve_read(legs, _frozen_shadow({"B": -0.002}))["arms"]["B"]
    assert neg["sleeve_contradicts"] is True


def test_an_unpriced_control_side_position_is_left_out():
    """Amendment 7 on arm A's side: A's open NBR with no close adds nothing
    (no +w worst case) and is one unaccounted lost leg of the pair."""
    opens, ets, fees = _open_b_like("A", "NBR", DAYS[3])
    shadow = _frozen_shadow({"B": 0.002})
    base = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["B"]
    b = _sleeve_read(_sleeve_legs(_winning_b(), opens=opens, entry_ts=ets, fees=fees), shadow)["arms"]["B"]
    assert b["unpriced_open_legs"] == 1 and b["legs_lost_unaccounted"] == 1
    assert b["sleeve_d"] == pytest.approx(base["sleeve_d"]) and b["dropped_raw_pnl"] is None
    assert b["sleeve_contradicts"] is base["sleeve_contradicts"] is False


def test_a_shared_key_with_an_unpriced_side_adds_nothing():
    """A key both sides hold, open with no close on both: the add-back cannot
    value it, so both legs are unaccounted shared-key legs (not unpriced
    divergent legs) and nothing is added."""
    oa, ea, fa = _open_b_like("A", "SHR", DAYS[3])
    ob, eb, fb = _open_b_like("B", "SHR", DAYS[3])
    legs = _sleeve_legs(_winning_b(), opens={**oa, **ob}, entry_ts={**ea, **eb}, fees={**fa, **fb})
    b = _sleeve_read(legs, _frozen_shadow({"B": 0.002}))["arms"]["B"]
    assert b["dropped_raw_pnl"] is None and b["unpriced_open_legs"] == 0


def test_two_unpriced_open_positions_over_the_limit_withhold_the_verdict():
    """Amendment 7: unpriced open legs are unaccounted lost evidence. Two of
    them (SLEEVE_MIN_LOST_LEGS) above SLEEVE_MAX_LOST_EVIDENCE_SHARE of the
    divergent legs turn an agreeing read into None ("re-read later"), never
    into a veto."""
    assert rpt.SLEEVE_MIN_LOST_LEGS == 2
    syms = [f"NB{i}" for i in range(12)]
    opens = {_sid("B"): [{"symbol": s_, "qty": 10.0, "avg_entry_price": 100.0} for s_ in syms]}
    ets = {(_sid("B"), s_): _utc(DAYS[3], "10:00") for s_ in syms}
    fees = {(_sid("B"), s_): 0.0 for s_ in syms}
    b = _sleeve_read(_sleeve_legs(_winning_b(), opens=opens, entry_ts=ets, fees=fees),
                     _frozen_shadow({"B": 0.002}))["arms"]["B"]
    assert b["unpriced_open_legs"] == 12 and b["legs_lost_unaccounted"] == 12
    assert b["unaccounted_share"] > rpt.SLEEVE_MAX_LOST_EVIDENCE_SHARE
    assert b["sleeve_contradicts"] is None and b["contradicts_reason"].startswith("lost evidence")


@pytest.mark.parametrize("shadow_mean, fired", [(0.002, "with_dropped"), (-0.002, "book")])
def test_dropped_legs_pnl_can_only_add_a_contradiction(shadow_mean, fired):
    """Hidden evidence leans toward the control: the sleeve contradicts when
    the book OR the book with the dropped legs' P&L added back does; the
    add-back never withholds the verdict (never None)."""
    shadow = _frozen_shadow({"B": shadow_mean})
    base = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["B"]
    bust = _short_row("B", "BUST", DAYS[4], exit_=55.0)  # a dropped short that lost 45%
    b = _sleeve_read(_sleeve_legs(_winning_b() + [bust]), shadow)["arms"]["B"]
    assert b["sleeve_d"] == base["sleeve_d"] > 0
    assert b["dropped_raw_pnl"] == pytest.approx(-0.45 * 0.2)
    assert b["sleeve_d_with_dropped"] == pytest.approx(base["sleeve_d"] - 0.09) and b["sleeve_d_with_dropped"] < 0
    assert b["sleeve_contradicts"] is True and b["contradicts_fired"] == fired and b["contradicts_reason"] is None
    # The base agrees with a positive shadow; a negative one is contradicted on the book.
    assert base["sleeve_contradicts"] is (shadow_mean < 0)


def test_a_delisted_loser_adds_back_its_lost_leg_days():
    """A divergent long whose bars stop mid-hold (a delisting) and that closed
    at -50%: the book keeps only its stored days; the add-back is its
    realized P&L, market-adjusted, minus what the book kept."""
    shadow = _frozen_shadow({"B": 0.002})
    base = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["B"]
    dls = _closed_row("B", "DLS", DAYS[2], 100.0, 50.0, qty=10.0, exit_day=DAYS[8])
    closes = {"DLS": pd.Series(100.0, index=pd.to_datetime(DAYS[:5]))}  # no bar after DAYS[4]
    b = _sleeve_read(_sleeve_legs(_winning_b() + [dls]), shadow, leg_closes=closes)["arms"]["B"]
    assert b["legs_lost"] == 1 and b["leg_days_dropped"] >= 4 and b["legs_unmeasured"] == 0
    assert b["sleeve_d"] == pytest.approx(base["sleeve_d"])  # its stored days were flat
    assert b["dropped_raw_pnl"] == pytest.approx(-0.5 * 0.2) and b["addback_unadjusted"] == 0
    assert b["sleeve_contradicts"] is True and b["contradicts_fired"] == "with_dropped"


def test_the_add_back_is_market_adjusted_with_the_book_beta():
    """A dropped long that only rode the market (+1% a day SPY, beta 1) adds
    back ~0, not its raw +5.1%."""
    spy_days = rpt.session_days(date(2026, 9, 1), date(2027, 6, 1))
    spy = pd.Series([100.0 * 1.01 ** k for k in range(len(spy_days))], index=pd.to_datetime(spy_days))
    px = 100.0 * 1.01 ** 5
    mkt = _closed_row("B", "MKT", DAYS[10], 100.0, px, qty=10.0, exit_day=DAYS[14])
    rows = _winning_b() + [mkt, _untimed_row("A", "MKT", DAYS[10])]  # A's untimed twin drops B's MKT
    b = _sleeve_read(_sleeve_legs(rows), _frozen_shadow({"B": 0.002}), benchmark=spy)["arms"]["B"]
    assert b["dropped_symbols"] == ["MKT"]
    raw_b = (px / 100.0 - 1.0) * 0.2
    assert b["dropped_raw_pnl"] == pytest.approx(raw_b - 0.2 * 1.0 * 0.05 - 0.01 * 0.2)  # minus A's raw +1%
    assert b["addback_legs"] == 2 and b["addback_unadjusted"] == 1  # A's untimed trade has no session


def test_no_dropped_pnl_is_none_never_zero_and_open_drops_are_counted():
    shadow = _frozen_shadow({"B": -0.002})
    b = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["B"]
    assert b["dropped_raw_pnl"] is None and b["sleeve_d_with_dropped"] is None and b["addback_legs"] == 0
    assert b["sleeve_contradicts"] is True and b["contradicts_fired"] == "book"
    opens = {_sid("B"): [{"symbol": "OSH", "qty": -5.0, "avg_entry_price": 100.0}]}  # a short position
    legs = _sleeve_legs(_winning_b(), opens=opens, entry_ts={(_sid("B"), "OSH"): _utc(DAYS[3], "10:00")})
    b = _sleeve_read(legs, shadow)["arms"]["B"]
    assert b["legs_unmeasured"] == 1 and b["dropped_open_legs"] == 1
    assert b["dropped_raw_pnl"] is None and b["sleeve_contradicts"] is True


def test_a_spy_gap_drops_leg_days_not_whole_sleeve_legs():
    """On the sleeve path a session without a SPY return drops those leg-days
    from every leg, never a whole leg as lost evidence."""
    spy = _flat_spy()
    spy = spy[spy.index.date != DAYS[10]]
    b = _sleeve_read(_sleeve_legs(_winning_b()), _frozen_shadow({"B": -0.002}), benchmark=spy)["arms"]["B"]
    assert b["leg_days_dropped"] > 0 and b["legs_lost"] == 0 and b["lost_evidence_share"] == 0.0
    assert b["sleeve_contradicts"] is True


def test_voided_sleeve_entries_are_not_sleeve_read_legs():
    shadow = _frozen_shadow({"B": -0.002})
    base = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["B"]
    opens = {_sid("B"): [{"symbol": "OPN", "qty": 10.0, "avg_entry_price": 100.0}]}
    ets = {(_sid("B"), "OPN"): _utc(DAYS[6], "10:00")}
    rows = _winning_b() + [_short_row("B", "SHV", DAYS[7])]
    legs = _sleeve_legs(rows, opens=opens, entry_ts=ets, fees={(_sid("B"), "OPN"): 0.0})
    void = [(ENT.study_id, "B", "opn", DAYS[6]), (ENT.study_id, "B", "SHV", DAYS[7].isoformat()),
            (ENT.study_id, "C", "SHV", DAYS[7].isoformat())]  # another arm's key voids nothing in B
    b = _sleeve_read(legs, shadow, voided_entries=void)["arms"]["B"]
    assert b["legs_voided"] == 2 and b["legs"] == base["legs"]  # the open position and the short
    assert b["legs_unmeasured"] == 0 and b["legs_without_entry_time"] == 0
    assert b["lost_evidence_share"] == 0.0 and b["dropped_raw_pnl"] is None
    assert b["sleeve_d"] == base["sleeve_d"] and b["sleeve_contradicts"] is True
    # Unvoided, the short is lost evidence and the open position is booked.
    b = _sleeve_read(legs, shadow, leg_closes={"OPN": _flat_spy(price=100.0)})["arms"]["B"]
    assert b["legs_voided"] == 0 and b["legs"] == base["legs"] + 2 and b["legs_unmeasured"] == 1


def test_the_registered_void_list_drives_the_sleeve_read_by_default():
    """By default the sleeve read uses execution.rule_arm_voids: a voided
    entry's open position and its sell (close_reason VOIDED_CLOSE_REASON,
    whatever its entry time) are not sleeve-read legs."""
    from execution.rule_arm_voids import VOIDED_CLOSE_REASON, is_voided_entry

    assert is_voided_entry("s3_entry_rules", "C", "cboe", "2026-11-24")
    assert not is_voided_entry("s3_entry_rules", "A", "CBOE", "2026-11-24")
    shadow = _frozen_shadow({"C": -0.002})
    base = _sleeve_read(_sleeve_legs(_winning_b()), shadow)["arms"]["C"]
    opens = {_sid("C"): [{"symbol": "CBOE", "qty": 2.0, "avg_entry_price": 365.62}]}
    ets = {(_sid("C"), "CBOE"): _utc(date(2026, 11, 24), "10:00")}
    sold = dict(_closed_row("C", "RNR", DAYS[3], 250.0, 251.0, qty=2.0), close_reason=VOIDED_CLOSE_REASON)
    sold_untimed = dict(sold, symbol="CVX", entry_ts=None)
    legs = _sleeve_legs(_winning_b() + [sold, sold_untimed], opens=opens, entry_ts=ets,
                        fees={(_sid("C"), "CBOE"): 0.0})
    c = _sleeve_read(legs, shadow)["arms"]["C"]
    assert c["legs_voided"] == 3 and c["legs"] == base["legs"]
    assert c["legs_without_entry_time"] == 0 and c["legs_unmeasured"] == 0
    assert c["divergent_legs"] == base["divergent_legs"] and c["sleeve_d"] == base["sleeve_d"]
    # The same sell without the void reason is an ordinary (divergent) C leg.
    plain = dict(sold, close_reason="signal_sell")
    c = _sleeve_read(_sleeve_legs(_winning_b() + [plain]), shadow)["arms"]["C"]
    assert c["legs_voided"] == 0 and c["legs"] == base["legs"] + 1


def test_a_same_session_rebuy_after_the_void_cutoff_is_a_normal_sleeve_leg():
    """C re-buys CBOE at 21:30 UTC on 2026-11-24 (16:30 ET, after the
    voided pre-fix entry's 21:00 UTC cutoff): an ordinary sleeve-read leg."""
    from execution.rule_arm_voids import is_voided_entry

    assert not is_voided_entry("s3_entry_rules", "C", "CBOE", "2026-11-24", entry_ts="2026-11-24T21:30:00")
    assert is_voided_entry("s3_entry_rules", "C", "CBOE", "2026-11-24", entry_ts="2026-11-24T15:00:00")
    # A study whose read starts on 2026-11-24, so that session is a read session.
    study = replace(ENT, start_date=date(2026, 11, 24))
    day = date(2026, 11, 24)
    pre = {_sid("C"): [{"symbol": "CBOE", "qty": 2.0, "avg_entry_price": 365.62}]}

    def read(ts):
        legs = rpt.sleeve_legs_from_rows(study, [], pre, {(_sid("C"), "CBOE"): ts}, {(_sid("C"), "CBOE"): 0.0})
        return rpt.build_sleeve_read(study, None, ENT_TODAY, sleeve_legs=legs, observed_sessions=[day],
                                     benchmark=_flat_spy(), leg_closes={"CBOE": _flat_spy(price=365.62)},
                                     capacity=[], sleeve_cash=CASH)["arms"]["C"]

    early = read("2026-11-24T15:00:00")  # 10:00 ET: the voided pre-fix entry
    assert early["legs_voided"] == 1 and early["legs"] == 0
    late = read("2026-11-24T21:30:00")  # the re-buy after the cutoff: booked
    assert late["legs_voided"] == 0 and late["legs"] == 1 and late["legs_measured"] == 1


def test_paired_book_counts_back_the_shadow_shares_and_the_shadow_read_is_unchanged():
    """The sleeve read reuses _paired_book; the shadow read's output keys and
    shares are unchanged, and shadow legs never carry sleeve entry fees."""
    legs = _entry_legs()
    assert rpt.SLEEVE_ENTRY_FEES_KEY not in legs.columns
    lost = (legs["arm"] == "B") & legs["symbol"].isin([f"X{i}" for i in range(0, len(DAYS), 3)])
    legs.loc[lost, ["status", "net_ret"]] = ["row_lost", None]
    rep = _e_report(legs)
    b = rep["results"]["B"]
    assert b["lost_evidence_share_arm"] == pytest.approx(15 / 43) and b["lost_evidence_share_control"] is None
    for k in ("lost_arm", "lost_control", "divergent_arm", "divergent_control"):
        assert k not in b  # the new counts stay internal to the pair
    pb = rpt._paired_book(
        [{"key": ("X", DAYS[0]), "sym": "X", "wkey": 0.1, "beta": 1.0, "beta_fallback": False,
          "book": {"values": {}, "span": [], "dropped": set(), "spy_dropped": set(), "unmeasured": "short",
                   "mtm": False, "pending": False}}], [], [DAYS[0]])
    assert (pb["lost_arm"], pb["divergent_arm"], pb["lost_share_arm"]) == (1, 1, 1.0)
    assert (pb["lost_control"], pb["divergent_control"], pb["lost_share_control"]) == (0, 0, None)


def test_capacity_bound_or_unknown_capacity_is_none():
    legs = _sleeve_legs(_winning_b())
    shadow = _frozen_shadow({"B": -0.002, "C": -0.002})
    n_att = len(DAYS) * 10  # _coverage(): 10 attempted entries on every read session

    def skip(n, arm="A", day=DAYS[3]):
        return {"session_date": day.isoformat(), "strategy_id": _sid(arm), "reason": "gross_cap",
                "count": n, "cycle_id": "c1"}

    # A few skips (well under 10% of what A attempted): not capacity-bound.
    blk = _sleeve_read(legs, shadow, extra_capacity=[skip(2), skip(1, day=DAYS[4])])
    a = blk["arms"]["A"]
    assert a["capacity_bound"] is False and a["capacity_skips"] == {"gross_cap": 3}
    assert a["capacity_skip_share"] == pytest.approx(3 / n_att) and a["entries_attempted"] == n_att
    assert blk["arms"]["B"]["sleeve_contradicts"] is True
    # Over 10% of A's attempted entries: A is bound, so no arm can contradict.
    blk = _sleeve_read(legs, shadow, extra_capacity=[skip(n_att // 10 + 1)])
    assert blk["arms"]["A"]["capacity_bound"] is True
    for arm in ("B", "C"):
        assert blk["arms"][arm]["sleeve_contradicts"] is None
        assert "capacity-bound" in blk["arms"][arm]["contradicts_reason"]
    assert blk["pending"] is None  # a capacity-bound arm is a final answer, not a gap
    # Exactly 10% is not over the limit.
    assert _sleeve_read(legs, shadow, extra_capacity=[skip(n_att // 10)])["arms"]["A"]["capacity_bound"] is False
    # The arm's own share binds it too.
    blk = _sleeve_read(legs, shadow, extra_capacity=[skip(n_att // 10 + 1, arm="B")])
    assert blk["arms"]["B"]["capacity_bound"] is True and blk["arms"]["B"]["sleeve_contradicts"] is None
    # Skips outside the read sessions never count.
    late = skip(10 ** 6, day=DAYS[-1] + timedelta(days=7))
    assert _sleeve_read(legs, shadow, extra_capacity=[late])["arms"]["B"]["sleeve_contradicts"] is True
    # Unknown capacity: None, and the read pends (retried next run).
    blk = _sleeve_read(legs, shadow, capacity=None, capacity_error="capacity skip log missing")
    assert blk["capacity_known"] is False and blk["arms"]["B"]["sleeve_contradicts"] is None
    assert "capacity unknown" in blk["arms"]["B"]["contradicts_reason"]
    assert blk["status"] == rpt.SLEEVE_STATUS_PENDING and "capacity unknown" in blk["pending"]


def _uncovered(arm, days):
    gone = {d.isoformat() for d in days}
    return [r for r in _coverage() if not (r["strategy_id"] == _sid(arm) and r["session_date"] in gone)]


def test_runner_coverage_gaps_over_ten_percent_are_none():
    legs = _sleeve_legs(_winning_b())
    shadow = _frozen_shadow({"B": -0.002})
    # 4 of 43 read sessions uncovered for A (9.3%): still measured.
    blk = _sleeve_read(legs, shadow, capacity=_uncovered("A", DAYS[:4]))
    assert blk["arms"]["A"]["coverage_gaps"] == 4 and blk["arms"]["A"]["sessions_covered"] == len(DAYS) - 4
    assert blk["arms"]["B"]["sleeve_contradicts"] is True
    # 5 of 43 (11.6%): no contradicts value for any arm compared with A.
    blk = _sleeve_read(legs, shadow, capacity=_uncovered("A", DAYS[:5]))
    for arm in ("B", "C"):
        assert blk["arms"][arm]["sleeve_contradicts"] is None
        assert blk["arms"][arm]["contradicts_reason"].startswith("sleeve runner coverage")
    assert blk["pending"] is None  # a final answer, not a gap
    # The arm's own gaps count too.
    b = _sleeve_read(legs, shadow, capacity=_uncovered("B", DAYS[-6:]))["arms"]["B"]
    assert b["sleeve_contradicts"] is None and b["contradicts_reason"].startswith("sleeve runner coverage")
    # Lines from before the runner logged coverage (no attempted) are unknown:
    # a log of only those covers nothing.
    old = [{"session_date": d.isoformat(), "strategy_id": _sid(a), "reason": "gross_cap", "count": 1}
           for d in DAYS for a in "AB"]
    b = _sleeve_read(legs, shadow, capacity=old)["arms"]["B"]
    assert b["sleeve_contradicts"] is None and b["contradicts_reason"].startswith("sleeve runner coverage")
    # A cycle that could not evaluate its candidates does not cover a session ...
    b = _sleeve_read(legs, shadow, capacity=_coverage(entry_reason="late_open"))["arms"]["B"]
    assert b["contradicts_reason"].startswith("sleeve runner coverage")
    # ... one that ran with nothing to evaluate does.
    b = _sleeve_read(legs, shadow, capacity=_coverage(entry_reason="no_candidates", attempted=0))["arms"]["B"]
    assert b["sleeve_contradicts"] is True


def test_sizing_only_arms_are_not_run():
    blk = _sleeve_read(_sleeve_legs(_winning_b()), _frozen_shadow({"D": 0.002, "E": -0.002}))
    for arm in ("D", "E"):
        x = blk["arms"][arm]
        assert x["run"] is False and x["not_run"] == rpt.SLEEVE_NOT_RUN_SIZING_ONLY
        assert x["sleeve_contradicts"] is None and x["contradicts_reason"] == rpt.SLEEVE_NOT_RUN_SIZING_ONLY


def test_before_the_shadow_freezes_the_block_is_progress_without_shadow_sign():
    legs = _sleeve_legs(_winning_b(DAYS[:8]))
    unfrozen = {"results": None, "read_window": None}
    blk = _sleeve_read(legs, unfrozen, observed=_obs(DAYS[:8]), today=DAYS[8])
    assert blk["status"] == rpt.SLEEVE_STATUS_PROGRESS and blk["shadow_frozen"] is False
    assert "shadow read not frozen" in blk["pending"]
    b = blk["arms"]["B"]
    assert b["book_total"] is not None and b["sleeve_d"] > 0  # book totals are shown
    assert b["shadow_sign"] is None and b["sleeve_contradicts"] is None
    # A computed-but-unfrozen shadow (results present, no frozen path) still hides the sign.
    computed = {"results": {"B": {"mean_d": -0.002}}, "read_window": WINDOW}
    b = _sleeve_read(_sleeve_legs(_winning_b()), computed)["arms"]["B"]
    assert b["shadow_sign"] is None and b["sleeve_contradicts"] is None


def test_the_sleeve_cohort_is_the_shadows_read_sessions():
    early = _winning_b(DAYS[:5])
    late = _winning_b(DAYS[5:])
    first5 = replace(ENT, planned_days=5)
    shadow = _frozen_shadow({"B": 0.002}, window=[DAYS[0].isoformat(), DAYS[4].isoformat()])
    blk = rpt.build_sleeve_read(first5, shadow, ENT_TODAY, sleeve_legs=_sleeve_legs(early + late),
                                observed_sessions=_obs(), benchmark=_flat_spy(), leg_closes={}, capacity=[],
                                sleeve_cash=CASH)
    assert blk["read_sessions"] == 5 and blk["arms"]["A"]["legs"] == 5 and blk["arms"]["B"]["legs"] == 10
    # A read window that differs from the frozen shadow's pends instead of guessing.
    blk = _sleeve_read(_sleeve_legs(early), shadow)
    assert blk["status"] == rpt.SLEEVE_STATUS_PENDING and "differs from the frozen shadow" in blk["pending"]


def test_sleeve_read_freezes_separately_and_pends_until_measured(tmp_path):
    path = tmp_path / "s3_sleeve_read.json"
    legs = _sleeve_legs(_winning_b())
    # Shadow not frozen: nothing written.
    blk = rpt.freeze_or_load_sleeve_read(ENT, _sleeve_read(legs, None), path)
    assert not path.exists() and blk["status"] == rpt.SLEEVE_STATUS_PROGRESS
    # Shadow frozen but capacity unknown: pending, not written, retried next run.
    pend = rpt.freeze_or_load_sleeve_read(ENT, _sleeve_read(legs, _frozen_shadow({"B": -0.002}), capacity=None,
                                                            capacity_error="missing"), path)
    assert not path.exists() and pend["status"] == rpt.SLEEVE_STATUS_PENDING
    # Measured: written once ...
    ready = _sleeve_read(legs, _frozen_shadow({"B": -0.002}))
    frozen = rpt.freeze_or_load_sleeve_read(ENT, ready, path)
    assert path.exists() and frozen["status"] == rpt.SLEEVE_STATUS_FROZEN
    assert frozen["arms"]["B"]["sleeve_contradicts"] is True
    on_disk = json.loads(path.read_text())
    assert on_disk["status"] == rpt.SLEEVE_STATUS_FROZEN and "results" not in on_disk  # no shadow copy
    # ... and later P&L never moves it.
    later = _sleeve_read(_sleeve_legs(_winning_b(b_extra=-0.05)), _frozen_shadow({"B": -0.002}))
    again = rpt.freeze_or_load_sleeve_read(ENT, later, path)
    assert again["arms"]["B"]["sleeve_contradicts"] is True and again["frozen_read_path"] == str(path)
    # An unreadable frozen file is reported, never replaced, and shows no contradicts value.
    path.write_text("{broken")
    bad = rpt.freeze_or_load_sleeve_read(ENT, ready, path)
    assert bad["frozen_read_error"] and bad["arms"]["B"]["sleeve_contradicts"] is None
    assert path.read_text() == "{broken"


def test_a_failed_sleeve_write_is_pending_not_frozen(tmp_path):
    blocker = tmp_path / "f"
    blocker.write_text("x")
    out = rpt.freeze_or_load_sleeve_read(ENT, _sleeve_read(_sleeve_legs(_winning_b()), _frozen_shadow({"B": -0.002})),
                                         blocker / "sleeve.json")
    assert out["status"] == rpt.SLEEVE_STATUS_PENDING and "could not write" in out["pending"]
    assert out["arms"]["B"]["sleeve_contradicts"] is None


def test_unavailable_inputs_pend_the_sleeve_read():
    shadow = _frozen_shadow({"B": -0.002})
    blk = rpt.build_sleeve_read(ENT, shadow, ENT_TODAY, sleeve_legs=None, sleeves_error="sleeve positions unreadable: x",
                                observed_sessions=_obs(), capacity=[], sleeve_cash=CASH)
    assert blk["arms"] is None and blk["status"] == rpt.SLEEVE_STATUS_PENDING and "unreadable: x" in blk["pending"]
    blk = rpt.build_sleeve_read(ENT, shadow, ENT_TODAY, sleeve_legs=_sleeve_legs(_winning_b()),
                                observed_sessions=None, observed_error="db locked", capacity=[], sleeve_cash=CASH)
    assert blk["arms"] is None and "db locked" in blk["pending"]
    # A close not stored yet (open leg past the last stored bar) pends the sleeve read.
    d = DAYS[-2]
    opens = {_sid("B"): [{"symbol": "NEW", "qty": 1.0, "avg_entry_price": 100.0}]}
    stale = {"NEW": pd.Series([100.0, 100.0], index=pd.to_datetime([DAYS[-5], DAYS[-4]]))}
    blk = _sleeve_read(_sleeve_legs(opens=opens, entry_ts={(_sid("B"), "NEW"): _utc(d, "10:00")},
                                    fees={(_sid("B"), "NEW"): 0.0}), shadow, leg_closes=stale)
    assert blk["status"] == rpt.SLEEVE_STATUS_PENDING and "not stored yet" in blk["pending"]
    assert blk["arms"]["B"]["sleeve_contradicts"] is None


def test_the_shadow_frozen_file_never_carries_sleeves(tmp_path):
    legs = _entry_legs()
    rep = _e_report(legs)
    path = tmp_path / "read.json"
    frozen = rpt.freeze_or_load_read(ENT, dict(rep, sleeves={"note": "x"}), path)
    assert "sleeves" not in json.loads(path.read_text())
    assert "sleeves" not in rpt.freeze_or_load_read(ENT, rep, path)
    assert frozen["results"]["B"]["verdict"] == rpt.VERDICT_ADOPT


def test_build_report_has_no_sleeve_inputs_and_s2_is_unchanged():
    import inspect as _inspect

    assert "sleeves" not in _inspect.signature(rpt.build_report).parameters
    assert "sleeves" not in _inspect.signature(rpt._read.build_report).parameters
    legs = _cohort(SMALL, 24)
    assert "sleeves" not in rpt.build_report(SMALL, legs, _real(legs), TODAY)
    assert "Paper sleeves" not in rpt.format_report(rpt.build_report(SMALL, legs, _real(legs), TODAY))


def test_capacity_log_loader_is_strict(tmp_path):
    p = tmp_path / "capacity_skips.jsonl"
    recs, why = rpt._load_capacity_skips(p)
    assert recs is None and "missing" in why  # never "no skips"
    p.write_text(json.dumps({"session_date": "2026-11-25", "strategy_id": _sid("B"), "reason": "gross_cap",
                             "count": 1, "cycle_id": "c"}) + "\n\n")
    recs, why = rpt._load_capacity_skips(p)
    assert why is None and len(recs) == 1
    p.write_text(p.read_text() + '{"session_date": "2026-11-26", "strategy_id": "x", "count": -1}\n')
    assert rpt._load_capacity_skips(p)[0] is None
    p.write_text('{"session_date": "2026-11-26", "strat')
    recs, why = rpt._load_capacity_skips(p)
    assert recs is None and "not JSON" in why


def test_loaders_read_the_paper_store_once_without_marking(monkeypatch):
    from datetime import datetime

    from data import paper_account_store as pas
    from db_config import session_scope

    store = pas.PaperAccountStore()  # conftest: a temp DB
    store.get_full_closed_trades(limit=1)  # creates the tables
    with session_scope(store.Session) as s:
        s.add(pas.PaperClosedTrade(strategy_id=_sid("A", S3), symbol="AAA", side="buy", qty=2.0,
                                   entry_ts=datetime(2026, 11, 25, 15), entry_price=100.0,
                                   exit_ts=datetime(2026, 11, 27, 18), exit_price=101.0, commission=0.0,
                                   realized_pnl=1.5, realized_pnl_pct=0.0075, close_reason="signal_sell"))
        s.add(pas.PaperClosedTrade(strategy_id="main_pipeline", symbol="MMM", side="buy", qty=1.0,
                                   entry_ts=datetime(2026, 11, 20, 15), entry_price=10.0,
                                   exit_ts=datetime(2026, 11, 21, 18), exit_price=11.0, commission=0.0,
                                   realized_pnl=1.0, close_reason="signal_sell"))
        s.add(pas.PaperClosedTrade(strategy_id="module/momentum", symbol="ZZZ", side="buy", qty=1.0,
                                   entry_price=10.0, exit_ts=datetime(2026, 11, 21, 18), exit_price=11.0,
                                   commission=0.0, realized_pnl=1.0, close_reason="signal_sell"))
        s.add(pas.PaperPosition(symbol="BBB", strategy_id=_sid("B", S3), qty=3.0, avg_entry_price=50.0,
                                entry_ts=datetime(2026, 11, 26, 15), entry_fees=0.25))
    monkeypatch.setattr(pas.PaperAccountStore, "get_open_positions",
                        lambda self: (_ for _ in ()).throw(AssertionError("no marking read")))
    monkeypatch.setattr(pas.PaperAccountStore, "get_full_closed_trades",
                        lambda self, *a, **k: (_ for _ in ()).throw(AssertionError("no capped full read")))
    rows = rpt._load_closed_trades(["main_pipeline"] + rpt.sleeve_strategy_ids(S3))
    assert sorted(r["strategy_id"] for r in rows) == ["main_pipeline", _sid("A", S3)]
    real = rpt._load_real_closes(rows)
    assert [r["symbol"] for r in real] == ["MMM"] and real[0]["entry_ts"].endswith("+00:00")
    legs, err = rpt._load_sleeve_legs(S3, rows)
    assert err is None
    (a,) = legs["A"]
    assert a["status"] == "closed" and a["net_ret"] == pytest.approx(1.5 / 200.0)
    (b,) = legs["B"]
    assert b["status"] == "open" and b[rpt.SLEEVE_ENTRY_FEES_KEY] == 0.25 and b["notional"] == 150.0
    assert rpt._et_date(b["source_entry_ts"]) == date(2026, 11, 26)
    assert rpt._load_sleeve_legs(S3, None, "closed trades unreadable: boom") == (None, "closed trades unreadable: boom")


def test_main_builds_the_sleeve_read_after_the_shadow_read(monkeypatch, tmp_path):
    from data import rule_shadow_store as rss

    rss.RuleShadowStore()._ensure_table()
    seen = {}
    monkeypatch.setattr(rpt, "_load_capacity_skips", lambda path=None: ([], None))
    real_sleeve = rpt.build_sleeve_read

    def spy(study, shadow, today, **k):
        seen.setdefault("studies", []).append(study.study_id)
        seen["shadow_keys"] = set(shadow)
        return real_sleeve(study, shadow, today, **k)

    monkeypatch.setattr(rpt, "build_sleeve_read", spy)
    assert rpt.main(["--json"]) in (0, 2)
    assert seen["studies"] == ["s3_entry_rules"]  # the exit study never builds a sleeve read
    assert "sleeves" not in seen["shadow_keys"]


def test_main_sleeve_failure_never_touches_the_shadow_report(monkeypatch, capsys):
    from data import rule_shadow_store as rss

    rss.RuleShadowStore()._ensure_table()
    monkeypatch.setattr(rpt, "build_sleeve_read", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    code = rpt.main(["--study", "s3_entry_rules", "--json"])
    out = json.loads(capsys.readouterr().out)[0]
    assert out["kind"] == "entry" and out["sleeves"]["status"] == rpt.SLEEVE_STATUS_PENDING
    assert "boom" in out["sleeves"]["pending"] and out["sleeves"]["arms"] is None
    assert code == (2 if out.get("data_unavailable") else 0)


def test_cli_prints_the_sleeve_section():
    rep = dict(_e_report(_entry_legs()))
    rep["sleeves"] = _sleeve_read(_sleeve_legs(_winning_b()), _frozen_shadow({"B": -0.002}))
    text = rpt.format_report(rep)
    assert "Paper sleeves [progress]" in text and "43 read sessions" in text
    assert "arm B:" in text and "contradicts: YES" in text and "arm D: not run (not_run_sizing_only)" in text
    assert "contradicts: no" not in text.split("arm B:")[1].split("\n")[0]
    early = dict(rep, sleeves=_sleeve_read(_sleeve_legs(_winning_b()), None))
    text = rpt.format_report(early)
    assert "progress only (the shadow read is not frozen)" in text and "contradicts" not in text
    assert "market-adjusted book" in text
    gone = dict(rep, sleeves=rpt.build_sleeve_read(ENT, None, ENT_TODAY, sleeve_legs=None, sleeves_error="locked",
                                                   capacity=[], sleeve_cash=CASH))
    assert "sleeves unavailable" in rpt.format_report(gone) and "locked" in rpt.format_report(gone)


# -- the market-move simulation -----------------------------------------------------

def _sleeve_sim(n_trials, seed, *, edge, market=0.05, fill_sd=0.001, miss=0.0, raw_too=False,
                shadow_bias=0.0, path_miss=False, positive_shadow_only=None, bad_share=0.0,
                delist=False, with_none=False):
    """Seeded sleeve-vs-shadow simulation through the real books. Each trial:
    SPY moves +-``market`` over the read (sign random), names with beta ~
    N(1.2, 0.3) and 2%/day idio (zero expected simple excess return, plus
    ``edge`` a day on B's extra legs); A enters 1-3 names on half the sessions,
    B the same plus 1-2 more; 5-10 session holds. The shadow legs use the
    decision price and the cost model; the sleeves fill at that price x
    exp(N(0, fill_sd)) and pay 5 bp entry fees; each sleeve misses each of its
    trades with probability ``miss`` on its own (a non-capacity skip: a stale
    quote, a qty that rounds to 0), so the sleeves really diverge from the
    shadow.

    ``shadow_bias``: the shadow books B's extra legs at an entry price that
    much better than the real fill (a mis-modelled fill): the shadow then
    shows a positive D the sleeves do not have (true sleeve D at zero with
    ``edge=0``), the case the veto exists for. ``path_miss``: B's sleeve skips
    a new extra leg whenever its extra legs closed so far lost money (a
    path-dependent miss, like a sleeve that runs out of cash after losses).

    The shadow's mean D comes from the same paired book (its sign is what
    sleeve_contradicts compares). Trials whose shadow mean D <= 0 are left out
    when ``positive_shadow_only`` (default: whenever there is an edge or a
    bias, i.e. only ADOPT-like shadows). Returns (share of trials with
    sleeve_contradicts True, share where the old raw-P&L sign disagreed with
    the shadow, trials counted).

    ``bad_share``: each sleeve trade is, with that probability, made
    never-measurable (booked as a short) or untimed (no entry time), half and
    half. ``delist``: B's first extra leg is a delisting-style loser: its bars
    stop two sessions after entry and it closes at half its entry price (in
    the shadow and the sleeve). ``delist="open"``: the same loser is never
    sold (a halted name: the broker rejects its stale quotes), so the sleeve
    holds it as an open position past the pin; ``"open_crash"``: also its last
    stored bar is already at half its entry price. ``with_none``: also return the share of
    counted trials whose sleeve_contradicts is None."""
    import numpy as np

    if positive_shadow_only is None:
        positive_shadow_only = bool(edge or shadow_bias)
    study = replace(S3, planned_days=20)
    cal = rpt.session_days(date(2026, 4, 1), date(2027, 6, 1))
    i0 = cal.index(S3.start_date)
    read = cal[i0:i0 + 20]
    today = cal[i0 + 35]
    T = len(cal)
    window = [read[0].isoformat(), read[-1].isoformat()]
    coverage = _coverage(read, study=study)

    def stored(c):
        return _stored_closes(cal, today, c)

    rng = np.random.default_rng(seed)
    contra = raw_dis = counted = n_none = 0
    for _ in range(n_trials):
        sgn = 1.0 if rng.random() < 0.5 else -1.0
        mkt = rng.normal(0.0, 0.01, T)
        mkt[i0:i0 + 30] += sgn * market / 30.0
        spy = stored(100.0 * np.exp(np.cumsum(mkt - 0.5 * 0.01 ** 2)))
        closes, shadow_rows, sleeve_rows = {}, [], []
        opens, open_ets, open_fees = {}, {}, {}
        delist_sym = [None]
        b_extra_closed = []  # (exit index, realized pnl) of B's extra sleeve legs
        delisted = [not delist]  # True once the trial's delisted loser exists

        def name(extra):
            sym = f"S{len(closes)}"
            b = rng.normal(1.2, 0.3)
            comp = 0.5 * 0.02 ** 2 + 0.5 * (b * b - b) * 0.01 ** 2
            lr = b * (mkt - 0.5 * 0.01 ** 2) + rng.normal(0.0, 0.02, T) - comp + (edge if extra else 0.0)
            c = 100.0 * np.exp(np.cumsum(lr))
            closes[sym] = stored(c)
            return sym, c, lr

        for i, d in enumerate(read):
            if rng.random() >= 0.5:
                continue
            e = i0 + i
            a_names = [name(False) for _ in range(int(rng.integers(1, 4)))]
            b_names = [name(True) for _ in range(int(rng.integers(1, 3)))]
            for arms, group, extra in (("AB", a_names, False), ("B", b_names, True)):
                for sym, c, lr in group:
                    j = min(e + int(rng.integers(5, 11)), T - 1)
                    p0 = c[e - 1] * np.exp(rng.random() * lr[e])
                    px = c[j - 1] * np.exp(rng.random() * lr[j])
                    s0 = p0 * (1.0 - shadow_bias) if extra else p0
                    if extra and not delisted[0]:
                        delisted[0] = True
                        delist_sym[0] = sym
                        px = 0.5 * p0
                        s0 = p0 * (1.0 - shadow_bias)
                        sc = closes[sym]
                        sc.closes = {t: v for t, v in sc.closes.items() if t <= cal[e + 2]}
                        if delist == "open_crash":
                            sc.closes[cal[e + 2]] = 0.5 * p0
                        sc.dates = sorted(sc.closes)
                        sc.last = sc.dates[-1]
                    _g, net = leg_returns(s0, px, qty=1.0)
                    for arm in arms:
                        shadow_rows.append({"study_id": study.study_id, "arm": arm, "symbol": sym,
                                            "source_entry_ts": _utc(cal[e], "10:00") + "+00:00",
                                            "source_entry_price": s0, "qty": 1.0, "market_cap": None,
                                            "weight": 0.02, "status": "closed", "net_ret": net,
                                            "exit_price": px, "exit_ts": _utc(cal[j], "14:00") + "+00:00"})
                        if miss and rng.random() < miss:
                            continue
                        if path_miss and extra and sum(pnl for k, pnl in b_extra_closed if k < e) < 0:
                            continue
                        f0, fx = p0 * np.exp(rng.normal(0, fill_sd)), px * np.exp(rng.normal(0, fill_sd))
                        qty = 0.02 * CASH / f0
                        if delist in ("open", "open_crash") and sym == delist_sym[0]:
                            sid = _sid(arm, study)  # never sold: an open position past the pin
                            opens.setdefault(sid, []).append({"symbol": sym, "qty": qty, "avg_entry_price": f0})
                            open_ets[(sid, sym)] = _utc(cal[e], "10:00")
                            open_fees[(sid, sym)] = 0.0005 * f0 * qty
                            continue
                        r = _closed_row(arm, sym, cal[e], f0, fx, qty=qty, fees=0.0005 * f0 * qty,
                                        exit_day=cal[j])
                        if bad_share and rng.random() < bad_share:
                            r = dict(r, entry_ts=None) if rng.random() < 0.5 else dict(r, side="SELL")
                        sleeve_rows.append(r)
                        if extra:
                            b_extra_closed.append((j, r["realized_pnl"]))
        if not any(r["arm"] == "B" for r in shadow_rows):
            continue
        shadow_legs = pd.DataFrame(shadow_rows)
        by_arm_day = rpt.entry_day_legs(shadow_legs, study)
        books = rpt._book_records(by_arm_day, study, read, closes, spy, today)
        d_shadow = rpt._paired_book(books["recs"]["B"], books["recs"]["A"], books["cal_days"])["d"]
        mean_d = float(np.mean(d_shadow))
        cal_days = books["cal_days"]
        shadow = {"frozen_read_path": "sim", "read_window": window, "today_et": today.isoformat(),
                  "book": {"calendar_window": [cal_days[0].isoformat(), cal_days[-1].isoformat()]},
                  "results": {"B": {"mean_d": mean_d}}}
        blk = rpt.build_sleeve_read(study, shadow, today,
                                    sleeve_legs=rpt.sleeve_legs_from_rows(study, sleeve_rows, opens, open_ets,
                                                                          open_fees),
                                    observed_sessions={d.isoformat() for d in read}, benchmark=spy,
                                    leg_closes=closes, capacity=coverage, sleeve_cash=CASH,
                                    shadow_legs=shadow_legs)
        assert blk["pending"] is None, blk["pending"]
        b = blk["arms"]["B"]
        if positive_shadow_only and mean_d <= 0:
            continue  # only ADOPT-like shadows (mean D > 0)
        counted += 1
        contra += b["sleeve_contradicts"] is True
        n_none += b["sleeve_contradicts"] is None
        if raw_too:
            raw = {a: sum(r["realized_pnl"] for r in sleeve_rows if r["strategy_id"] == _sid(a, study)) / CASH
                   for a in "AB"}
            raw_dis += (raw["B"] - raw["A"]) * mean_d < 0
    out = (contra / max(1, counted), raw_dis / max(1, counted), counted)
    return out + (n_none / max(1, counted),) if with_none else out


@pytest.mark.parametrize("kw, limit", [(dict(), 0.05), (dict(miss=0.2, fill_sd=0.005), 0.15)])
def test_market_move_simulation_zero_edge_rarely_contradicts(kw, limit):
    """Zero edge in a +-5% market: the old raw-P&L sign disagreed with the
    shadow ~40% of the time. Perfect sleeves never contradict (0%). Sleeves
    that miss a fifth of their trades and fill 0.5% off contradict a
    zero-edge shadow more often at SLEEVE_CONTRADICT_SE = 0.5 (the approved
    amendment) than at the old 1.0. Measured over 400 trials (seed 11):
    4.8% at 1.0, 11.5% at 0.5; 12.0% at 0.5 over 400 trials of this test's
    seed 5 (12.5% on its 120), so that case's bound moved from 5% to 15%. This is a false CONTRADICTION at
    zero edge, not a veto of a true edge (those bounds are unchanged, below)."""
    rate, raw, n = _sleeve_sim(120, 5, edge=0.0, raw_too=True, **kw)
    assert n >= 100
    assert rate <= limit, rate
    assert raw >= 0.25, raw  # the simulation really moves the market


@pytest.mark.parametrize("kw", [dict(), dict(miss=0.2, fill_sd=0.005)])
def test_market_move_simulation_true_edge_is_rarely_vetoed(kw):
    """A true edge with an ADOPT-like shadow (mean D > 0): vetoed at most ~10%.
    Measured at SLEEVE_CONTRADICT_SE 0.5 over 400 trials: 0.0% (perfect
    sleeves), 3.6% (misses + fill noise, seed 11) / 5.0% (seed 6, the
    add-back OR rule included); 0.0% / 1.1% at the old 1.0 (seed 11)."""
    rate, raw, n = _sleeve_sim(150, 6, edge=0.003, raw_too=True, **kw)
    assert n >= 80
    assert rate <= 0.10, rate


def test_power_simulation_a_shadow_edge_the_sleeves_do_not_have_is_sometimes_vetoed():
    """Power, measured (not a target): the shadow books B's extra legs 4%
    better than the real fills, so the shadow's D is positive while the
    sleeves' true D is 0. The veto needs the sleeve beyond SLEEVE_CONTRADICT_SE
    (0.5) SE on the other side, so it fires only some of the time: ~35-38%
    (400 trials, seeds 7 and 11; ~24% at the old 1.0 SE, ~13% there with a
    2% bias). A sleeve at true zero cannot reliably refute a
    shadow; the veto is a backstop against a clearly opposite sleeve, not a
    test of the shadow."""
    rate, _raw, n = _sleeve_sim(150, 7, edge=0.0, shadow_bias=0.04)
    assert n >= 100
    assert 0.08 <= rate <= 0.45, rate  # well above the ~0-5% false-contradiction rate


@pytest.mark.parametrize("edge, limit", [(0.003, 0.10), (0.0, 0.10)])
def test_path_dependent_misses_rarely_veto(edge, limit):
    """B's sleeve skips new extra legs while its closed extra legs are down
    (a path-dependent miss). Measured over 400 trials at
    SLEEVE_CONTRADICT_SE 0.5: false veto 4.3% (seed 11) / 3.7% (seed 8) with
    a true edge, contradiction 6.0% (seed 11) / 4.5% (seed 8) at zero edge
    (2.4% / 2.0% at the old 1.0 SE, seed 11). At zero edge the shadow's ADOPT
    would itself be false, so a veto there costs nothing (it keeps the
    control; amendment 6); the zero-edge bound is 10%, above every measured
    rate, not tuned to this seed."""
    rate, _raw, n = _sleeve_sim(150, 8, edge=edge, path_miss=True)
    assert n >= 80
    assert rate <= limit, rate


def _divergent_world(days, extra):
    """A flat world: A one flat leg a day; B also one extra leg on each day of
    ``extra`` (a dict day -> its return)."""
    rows = []
    for i, d in enumerate(days):
        rows.append(_closed_row("A", f"S{i}", d, 100.0, 100.0, qty=10.0))
        rows.append(_closed_row("B", f"S{i}", d, 100.0, 100.0, qty=10.0))
        if d in extra:
            rows.append(_closed_row("B", f"X{i}", d, 100.0, 100.0 * (1 + extra[d]), qty=10.0))
    return rows


def test_fewer_than_four_divergent_weeks_is_none():
    """One divergent week: SE == |sum| and the veto would be decided by float
    rounding. Under 4 non-zero weeks of D there is no contradicts value."""
    weeks = sorted({rpt._week_key(d) for d in DAYS})
    first_of = {w: next(d for d in DAYS if rpt._week_key(d) == w) for w in weeks}
    shadow = _frozen_shadow({"B": -0.002})
    for k in (1, 3):
        extra = {first_of[w]: 0.01 + 0.002 * i for i, w in enumerate(weeks[:k])}
        b = _sleeve_read(_sleeve_legs(_divergent_world(DAYS, extra)), shadow)["arms"]["B"]
        assert b["nonzero_weeks"] == k and b["sleeve_d"] > 0
        assert b["sleeve_contradicts"] is None and "too few divergent sleeve weeks" in b["contradicts_reason"]
    extra = {first_of[w]: 0.01 + 0.002 * i for i, w in enumerate(weeks[:4])}
    b = _sleeve_read(_sleeve_legs(_divergent_world(DAYS, extra)), shadow)["arms"]["B"]
    assert b["nonzero_weeks"] == 4 and b["sleeve_contradicts"] is True


def test_degenerate_se_is_none_never_false():
    """Every divergent week sums to the same D: the SE is 0, so there is no
    measured spread to compare against (None, never False)."""
    weeks = sorted({rpt._week_key(d) for d in DAYS})
    first_of = {w: next(d for d in DAYS if rpt._week_key(d) == w) for w in weeks}
    extra = {first_of[w]: 0.01 for w in weeks}
    for mean in (0.002, -0.002):
        b = _sleeve_read(_sleeve_legs(_divergent_world(DAYS, extra)), _frozen_shadow({"B": mean}))["arms"]["B"]
        assert b["nonzero_weeks"] == len(weeks) and b["sleeve_d_se"] < 1e-12
        assert b["sleeve_contradicts"] is None and "did not diverge" in b["contradicts_reason"]


def test_the_sleeve_book_is_pinned_to_the_frozen_shadow_read():
    """Once the shadow is frozen, data after its today_et never moves
    sleeve_d: an open leg is marked at the frozen read's last session, not at
    a later close; and the read cannot pend forever on a close that never
    arrives."""
    # The shadow froze on the second session after the last read session.
    freeze_day = rpt.session_days(DAYS[-1] + timedelta(days=1), DAYS[-1] + timedelta(days=10))[1]
    later = freeze_day + timedelta(days=30)
    d = DAYS[-3]
    opens = {_sid("B"): [{"symbol": "OOO", "qty": 10.0, "avg_entry_price": 100.0}]}
    legs = _sleeve_legs(_winning_b(), opens=opens, entry_ts={(_sid("B"), "OOO"): _utc(d, "10:00")},
                        fees={(_sid("B"), "OOO"): 0.0})
    cal = rpt.session_days(date(2026, 9, 1), later)
    flat = pd.Series(100.0, index=pd.to_datetime(cal))
    jump = flat.copy()
    jump[jump.index.date >= freeze_day] = 150.0  # OOO jumps 50% after the shadow froze
    shadow = _frozen_shadow({"B": -0.002}, today=freeze_day)
    at_freeze = _sleeve_read(legs, shadow, today=freeze_day, benchmark=flat, leg_closes={"OOO": flat})
    after = _sleeve_read(legs, shadow, today=later, benchmark=flat, leg_closes={"OOO": jump})
    assert at_freeze["pending"] is None and after["pending"] is None
    assert after["book_today_et"] == freeze_day.isoformat() and after["today_et"] == later.isoformat()
    assert after["calendar_window"] == at_freeze["calendar_window"] == shadow["book"]["calendar_window"]
    assert after["arms"]["B"]["sleeve_d"] == pytest.approx(at_freeze["arms"]["B"]["sleeve_d"], abs=1e-15)
    # Unpinned (the old behaviour) the jump would have entered the book.
    unpinned = _sleeve_read(legs, {**shadow, "frozen_read_path": None}, today=later, benchmark=flat,
                            leg_closes={"OOO": jump})
    assert unpinned["arms"]["B"]["sleeve_d"] > at_freeze["arms"]["B"]["sleeve_d"] + 0.05
    # A hard-stop freeze (fewer observed sessions than planned): sessions
    # observed after the freeze would widen an unpinned read window forever;
    # pinned, the read keeps the frozen read's sessions and can freeze.
    hard = replace(ENT, planned_days=len(DAYS) + 50)
    more = rpt.session_days(freeze_day, later)
    blk = rpt.build_sleeve_read(hard, shadow, later, sleeve_legs=legs, observed_sessions=_obs(DAYS + more),
                                benchmark=flat, leg_closes={"OOO": jump}, capacity=_coverage(DAYS + more),
                                sleeve_cash=CASH)
    assert blk["pending"] is None and blk["read_window"] == WINDOW
    unpinned = rpt.build_sleeve_read(hard, {**shadow, "frozen_read_path": None}, later, sleeve_legs=legs,
                                     observed_sessions=_obs(DAYS + more), benchmark=flat,
                                     leg_closes={"OOO": jump}, capacity=[], sleeve_cash=CASH)
    assert unpinned["read_window"] != WINDOW
    # A calendar that differs from the frozen read's pends instead of guessing.
    odd = dict(shadow, book={"calendar_window": [WINDOW[0], DAYS[-2].isoformat()]})
    blk = _sleeve_read(legs, odd, today=later, benchmark=flat, leg_closes={"OOO": jump})
    assert blk["status"] == rpt.SLEEVE_STATUS_PENDING and "book calendar" in blk["pending"]
    # A close that never arrives (OOO's bars stop before the freeze) is a gap
    # once the real date is past the grace, never pending forever.
    stopped = flat[flat.index.date < DAYS[-2]]
    blk = _sleeve_read(legs, shadow, today=later, benchmark=flat, leg_closes={"OOO": stopped})
    assert "not stored yet" not in (blk["pending"] or "")
    blk = _sleeve_read(legs, shadow, today=freeze_day, benchmark=flat, leg_closes={"OOO": stopped})
    assert "not stored yet" in (blk["pending"] or "")  # still within the grace at the freeze


def test_the_sleeve_betas_reuse_the_shadow_legs_prior():
    """A (symbol, entry session) both books hold gets the shadow's beta."""
    days = DAYS[:12]
    names = [f"N{i}" for i in range(2 * len(days))]
    cal, spy, closes = _beta_world(beta=1.5, mu=0.001, names=names)
    import numpy as np

    rng = np.random.default_rng(1)
    for n in names:  # distinct betas, so the cross-section matters
        closes[n] = closes[n] * pd.Series(np.cumprod(1 + rng.normal(0, 0.004, len(cal))), index=closes[n].index)
    pos = {d: i for i, d in enumerate(cal)}
    shadow_rows, sleeve_rows = [], []
    for i, d in enumerate(days):
        j = pos[d]
        for arm, syms in (("A", [names[2 * i]]), ("B", [names[2 * i], names[2 * i + 1]])):
            for s_ in syms:
                p0, px = float(closes[s_].iloc[j - 1]), float(closes[s_].iloc[j + 3])
                sleeve_rows.append(_closed_row(arm, s_, d, p0, px, qty=1.0, exit_day=cal[j + 3]))
                shadow_rows.append({"study_id": ENT.study_id, "arm": arm, "symbol": s_,
                                    "source_entry_ts": _utc(d, "10:00") + "+00:00", "status": "closed"})
    # Extra shadow-only legs change the shadow's cross-section (its prior).
    for i, d in enumerate(days):
        shadow_rows.append({"study_id": ENT.study_id, "arm": "C", "symbol": names[(2 * i + 5) % len(names)],
                            "source_entry_ts": _utc(d, "11:00") + "+00:00", "status": "closed"})
    window = [days[0].isoformat(), days[-1].isoformat()]
    shadow = _frozen_shadow({"B": 0.001}, window=window)
    sl = _sleeve_legs(sleeve_rows)
    own = _sleeve_read(sl, shadow, observed=_obs(days), benchmark=spy, leg_closes=closes)
    reuse = _sleeve_read(sl, shadow, observed=_obs(days), benchmark=spy, leg_closes=closes,
                         shadow_legs=pd.DataFrame(shadow_rows))
    assert own["beta_prior"] == "sleeve_legs" and reuse["beta_prior"] == "shadow_legs"
    # The shadow's betas, from its own book on the same closes:
    by_arm_day = rpt.entry_day_legs(pd.DataFrame(shadow_rows), ENT)
    stored = {k: rpt.StoredCloses(v, ENT_TODAY) for k, v in closes.items()}
    spy_s = rpt.StoredCloses(spy, ENT_TODAY)
    raw = {}
    for arm_days in by_arm_day.values():
        for d, legs_on_day in arm_days.items():
            for leg in legs_on_day:
                raw[(leg["symbol"], d)] = rpt.estimate_beta(stored[leg["symbol"]], spy_s, d)
    want = rpt.vasicek_betas(raw)
    prior = rpt._shadow_beta_prior(pd.DataFrame(shadow_rows), ENT, days, stored, spy_s, ENT_TODAY, ENT_TODAY)
    got = rpt.vasicek_betas({k: raw[k] for k in raw if k[0] in {r["symbol"] for r in sleeve_rows}}, prior=prior)
    for k, v in got.items():
        assert v == pytest.approx(want[k], abs=1e-12)
    assert own["arms"]["B"]["sleeve_d"] != pytest.approx(reuse["arms"]["B"]["sleeve_d"], abs=1e-12)
    # Unreadable shadow legs pend a frozen read rather than freeze on another prior.
    blk = _sleeve_read(sl, shadow, observed=_obs(days), benchmark=spy, leg_closes=closes,
                       shadow_legs_error="shadow legs unreadable: locked")
    assert blk["status"] == rpt.SLEEVE_STATUS_PENDING and "beta prior" in blk["pending"]


def test_sleeve_legs_carry_the_recorded_market_cap():
    d = DAYS[0]
    closed = [dict(_closed_row("A", "AAA", d, 100.0, 103.0), market_cap=2e9)]
    opens = {_sid("B"): [{"symbol": "BBB", "qty": 4.0, "avg_entry_price": 50.0}]}
    legs = _sleeve_legs(closed, opens, {(_sid("B"), "BBB"): _utc(d, "10:30")}, {(_sid("B"), "BBB"): 0.0})
    assert legs["A"][0]["market_cap"] == 2e9 and legs["B"][0]["market_cap"] is None
    legs = rpt.sleeve_legs_from_rows(ENT, closed, opens, {(_sid("B"), "BBB"): _utc(d, "10:30")},
                                     {(_sid("B"), "BBB"): 0.0}, {(_sid("B"), "BBB"): 5e8})
    assert legs["B"][0]["market_cap"] == 5e8
    # A small cap costs more than the unknown-cap tier: the cap really reaches the cost model.
    small = rpt._sleeve_open_cost(100.0, 100.0, 10.0, 5e8, 0.0)
    unknown = rpt._sleeve_open_cost(100.0, 100.0, 10.0, None, 0.0)
    assert small is not None and unknown is not None and small != unknown
    assert rpt._snapshot_market_cap(json.dumps({"rule_arm": {"market_cap": 3e9}})) == 3e9
    assert rpt._snapshot_market_cap(json.dumps({"rule_arm": {}})) is None
    assert rpt._snapshot_market_cap("{broken") is None


@pytest.mark.parametrize("which", ["shadow", "sleeve"])
def test_freezes_are_write_once_under_a_race(tmp_path, monkeypatch, which):
    """Two runs both see no frozen file; the second to publish must load the
    first's read, never overwrite it."""
    import os as _os

    path = tmp_path / f"{which}.json"
    if which == "shadow":
        rep = _e_report(_entry_legs())
        winner = dict(rep, today_et="WINNER")

        def freeze(r):
            return rpt.freeze_or_load_read(ENT, r, path)
    else:
        rep = _sleeve_read(_sleeve_legs(_winning_b()), _frozen_shadow({"B": -0.002}))
        winner = dict(rep, today_et="WINNER")

        def freeze(r):
            return rpt.freeze_or_load_sleeve_read(ENT, r, path)

    real_link = _os.link

    def racing_link(src, dst, *a, **k):
        # The other run publishes between our exists() check and our link.
        if not path.exists():
            path.write_text(json.dumps(winner, default=str))
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(rpt._read.os, "link", racing_link)
    out = freeze(rep)
    assert json.loads(path.read_text())["today_et"] == "WINNER"  # never overwritten
    assert out["today_et"] == "WINNER" and out["frozen_read_path"] == str(path)
    assert sorted(p.name for p in tmp_path.iterdir()) == [path.name]  # the temp file is gone


def test_shadow_freeze_text_is_unchanged_by_the_write_once_publish(tmp_path):
    rep = _e_report(_entry_legs())
    path = tmp_path / "read.json"
    rpt.freeze_or_load_read(ENT, rep, path)
    want = json.dumps({k: v for k, v in rep.items() if k != "sleeves"}, default=str, indent=2)
    assert path.read_text() == want


@pytest.mark.parametrize("kw, lo, hi", [
    (dict(edge=0.0), 0.0, 0.10),
    (dict(edge=0.003), 0.0, 0.10),  # a true edge: the same <= 10% false-veto bound as the plain simulations
    (dict(edge=0.0, shadow_bias=0.04), 0.20, 0.55),
])
def test_simulation_with_unmeasurable_and_untimed_legs(kw, lo, hi):
    """About 4% of sleeve trades are never-measurable (shorts) or untimed.
    The add-back books each one's realized P&L, so none is unaccounted lost
    evidence and the check is never withheld. Measured at
    SLEEVE_CONTRADICT_SE 0.5 (seed 9): contradicts 1.3% / 0.0% / 37.6% on
    these 150 trials (2.0% / 0.0% / 38.9% over 400; shadow z >= 2: 0.0% of
    17, 0.0% of 110, 13.0% of 177), None 0%."""
    rate, _raw, n, none = _sleeve_sim(150, 9, bad_share=0.04, with_none=True, **kw)
    assert n >= 80
    assert lo <= rate <= hi, rate
    assert none <= 0.05, none


@pytest.mark.parametrize("kw, lo, hi", [
    (dict(edge=0.0), 0.30, 0.65),
    (dict(edge=0.003), 0.40, 0.75),
    (dict(edge=0.0, shadow_bias=0.04), 0.85, 1.0),
])
def test_simulation_with_a_delisted_loser_the_shadow_cannot_see(kw, lo, hi):
    """The same 4% bad legs, plus one delisting-style loser in B (bars stop
    two sessions after entry, closes at -50%: about -1% of sleeve cash on D,
    more than the true edge's median sleeve D of ~0.6% in a 20-session book).
    The shadow book drops those leg-days too, so the shadow cannot see the
    loss; the add-back can, and the OR rule vetoes on it (contradicts_fired
    "with_dropped"). These vetoes keep the control because the arm really
    lost more than its edge gained, so they are not false vetoes of a true
    edge (that bound is the test above). Measured at SLEEVE_CONTRADICT_SE 0.5
    (seed 9): contradicts 49.3% / 56.4% / 96.6% on these 150 trials (45.3% /
    61.2% / 96.2% over 400; shadow z >= 2: 66.7% of 15, 28.8% of 104, 92.7%
    of 178), None 0%. The delisting alone (no bad legs, 200 trials): 40.5% /
    63.3%."""
    rate, _raw, n, none = _sleeve_sim(150, 9, bad_share=0.04, delist=True, with_none=True, **kw)
    assert n >= 80
    assert lo <= rate <= hi, rate
    assert none <= 0.05, none


@pytest.mark.parametrize("kw, lo, hi", [
    (dict(edge=0.0), 0.0, 0.06),
    (dict(edge=0.003), 0.0, 0.03),
    (dict(edge=0.0, shadow_bias=0.04), 0.25, 0.60),
])
def test_simulation_with_an_open_halted_loser(kw, lo, hi):
    """The delisted loser of the test above, never sold (a halted name: the
    broker rejects its stale quotes), so the sleeve still holds it at the pin.
    Its bars stop two sessions after entry, at least 13 sessions before the
    pin: more than CLOSE_PENDING_GRACE_SESSIONS, so its value is unknown.
    Amendment 7: it is left out of both sides (one unaccounted lost leg, below
    SLEEVE_MIN_LOST_LEGS), so one stuck name no longer decides the read.
    Measured at SLEEVE_CONTRADICT_SE 0.5 (seed 9): contradicts 2.0% / 0.0% /
    42.3% on these 150 trials (2.0% / 0.0% / 40.1% over 400), None 0%; the
    same simulation with no delisting gives 1.3% / 0.0% / 37.6%. Before
    amendment 7 the worst-case total loss gave 46.0% / 99.2% / 100%."""
    rate, _raw, n, none = _sleeve_sim(150, 9, bad_share=0.04, delist="open", with_none=True, **kw)
    assert n >= 80
    assert lo <= rate <= hi, rate
    assert none <= 0.05, none


# -- F3 (execution sweep P7): guard-blocked stops are counted, not dropped -----------

def _with_guard_blocks(legs, blocked):
    """Mark the (arm, entry index) legs in ``blocked`` as guard-blocked once."""
    legs = legs.copy()
    legs["guard_blocked_cycles"] = None
    legs["guard_min_price_ratio"] = None
    for arm, i in blocked:
        m = (legs["arm"] == arm) & (legs["symbol"] == f"S{i}")
        legs.loc[m, "guard_blocked_cycles"] = 2
        legs.loc[m, "guard_min_price_ratio"] = 0.42
    return legs


def test_guard_blocked_legs_are_disclosed_in_progress():
    legs = _with_guard_blocks(_cohort(SMALL, 10), [("A", 1), ("C", 1), ("C", 4)])
    rep = rpt.build_report(SMALL, legs, _real(legs), TODAY)
    gb = rep["guard_blocked_per_arm"]
    assert gb == {"A": {"legs": 1, "cohort": 1},
                  "B": {"legs": 0, "cohort": 0, "cohort_pairs": 1},
                  "C": {"legs": 2, "cohort": 2, "cohort_pairs": 2}}
    text = rpt.format_report(rep)
    assert "bad-price guard" in text and "C 2 legs (2 in cohort, 2 pairs vs A)" in text


def test_no_guard_block_prints_nothing_and_old_legs_count_zero():
    legs = _cohort(SMALL, 10)  # legs from before the columns existed: no key at all
    rep = rpt.build_report(SMALL, legs, _real(legs), TODAY)
    assert all(c["legs"] == 0 for c in rep["guard_blocked_per_arm"].values())
    assert "bad-price guard" not in rpt.format_report(rep)


def test_guard_blocked_legs_do_not_change_d_or_the_verdict():
    plain = _cohort(SMALL, 24)
    blocked = _with_guard_blocks(plain, [("B", i) for i in range(0, 24, 3)] + [("A", 5)])
    r0 = rpt.build_report(SMALL, plain, _real(plain), TODAY)
    r1 = rpt.build_report(SMALL, blocked, _real(blocked), TODAY)
    assert r1["read_point"] and r1["guard_blocked_per_arm"]["B"]["cohort_pairs"] == 9
    for arm in ("B", "C"):
        for k in ("mean_d", "lower_bound", "verdict", "n_pairs"):
            if k in r0["results"][arm]:
                assert r1["results"][arm][k] == r0["results"][arm][k], (arm, k)
    assert r1["recommended_arm"] == r0["recommended_arm"]


def test_a_frozen_read_without_the_key_still_formats():
    legs = _cohort(SMALL, 10)
    rep = rpt.build_report(SMALL, legs, _real(legs), TODAY)
    rep.pop("guard_blocked_per_arm")
    assert "bad-price guard" not in rpt.format_report(rep)


# -- the queue (D1 PR 2) ------------------------------------------------------

def test_main_on_a_queued_study_that_is_not_active_prints_its_state(capsys):
    assert rpt.main(["--study", "s4_extended_hours_entries"]) == 0
    out = capsys.readouterr().out
    # S4 is built (D2 PR 2) but not active: queued, nothing to report.
    assert "queued (position 1): queued" in out and "collection_not_built" not in out
    # S6 is built too (D2 S6 PR 2), and S5 (D2 S5 PR 2).
    assert rpt.main(["--study", "s6_sizing"]) == 0
    assert "queued (position 2): queued" in capsys.readouterr().out
    assert rpt.main(["--study", "s5_exit_rules"]) == 0
    out = capsys.readouterr().out
    assert "queued (position 3): queued" in out and "collection_not_built" not in out
    assert rpt.main(["--study", "s6_sizing", "--json"]) == 0
    [msg] = json.loads(capsys.readouterr().out)
    assert msg["queued"] is True and msg["state"] == "queued" and msg["position"] == 2


def test_main_skips_a_study_of_an_unsupported_kind(monkeypatch, capsys):
    odd = replace(get_study("s2_atr_stop"), study_id="s9_odd", kind="deferred_entry")
    monkeypatch.setattr(rpt, "active_studies", lambda: (odd,))
    assert rpt.main([]) == 0
    captured = capsys.readouterr()
    assert "s9_odd: skipped" in captured.err
    assert "No rule studies registered." in captured.out


# =============================================================================
# Deferral studies (kind="deferral", S4; study automation D2 PR 2)
# =============================================================================

def _s4_cli(monkeypatch, tmp_path, n=80, *, deferrals_boom=False):
    """S4 activated (a record in a temp OUTPUT_DIR), the synthetic legs and
    deferral rows of ``tests/test_rule_study_read_s4.py`` behind the store,
    mirrored real closes, an empty decision log and no stored closes."""
    from data import rule_shadow_store as rss
    from execution import rule_studies as rs
    from settings import settings
    from tests import test_rule_study_read_s4 as s4t

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    q = rs.get_queued("s4_extended_hours_entries")
    path = rs.activation_path(q.study_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"study_id": q.study_id, "start_date": s4t.START.isoformat(),
                                "definition_identity": rs.definition_identity(q.definition)}))
    defs, legs = s4t._study(n)

    def read_frame(self, *a, **k):
        ids = k.get("study_ids")
        return legs if ids is None or q.study_id in ids else legs.iloc[0:0]

    def read_deferrals(self, study_id=None, status=None, *, strict=False):
        if deferrals_boom:
            raise RuntimeError("deferrals table locked")
        return defs

    monkeypatch.setattr(rss.RuleShadowStore, "read_frame", read_frame)
    monkeypatch.setattr(rss.RuleShadowStore, "read_deferrals", read_deferrals)
    monkeypatch.setattr(rpt, "_load_closed_trades", lambda ids: s4t._real(legs))
    monkeypatch.setattr(rpt, "_load_entry_decisions", lambda since: (pd.DataFrame(
        columns=["strategy_id", "outcome", "session", "trading_date"]), None))
    seen = {}
    monkeypatch.setattr(rpt, "_load_leg_closes", lambda syms, since, today: seen.setdefault("closes", {}))
    monkeypatch.setattr(rpt, "_today_et", lambda: s4t.TODAY)
    return q.study_id, seen


def test_main_s4_progress_prints_only_the_registered_fields(monkeypatch, tmp_path, capsys):
    sid, seen = _s4_cli(monkeypatch, tmp_path, n=30)
    assert rpt.main(["--study", sid]) == 0
    out = capsys.readouterr().out
    assert "Extended entries counted: 30 / 80 planned; pending B deferrals: 0." in out
    assert "progress only" in out and "mean d" not in out and "agreement" not in out.lower()
    assert "closes" not in seen  # stored closes are read only at the read point
    assert not (tmp_path / "rule_studies" / f"{sid}_read.json").exists()


def test_main_s4_freezes_the_read_once_and_reports_adopt(monkeypatch, tmp_path, capsys):
    sid, seen = _s4_cli(monkeypatch, tmp_path)
    assert rpt.main(["--study", sid, "--json"]) == 0
    [rep] = json.loads(capsys.readouterr().out)
    assert "closes" in seen
    assert rep["kind"] == "deferral" and rep["results"]["B"]["verdict"] == "ADOPT"
    assert rep["recommended_arm"] == "B" and rep["frozen_read_path"].endswith(f"{sid}_read.json")
    frozen = (tmp_path / "rule_studies" / f"{sid}_read.json").read_text()
    assert rpt.main(["--study", sid]) == 0
    text = capsys.readouterr().out
    assert "Frozen read of" in text and "verdict: ADOPT" in text and "report-only" in text
    assert (tmp_path / "rule_studies" / f"{sid}_read.json").read_text() == frozen


def test_main_s4_unreadable_deferrals_are_data_unavailable(monkeypatch, tmp_path, capsys):
    sid, _seen = _s4_cli(monkeypatch, tmp_path, deferrals_boom=True)
    assert rpt.main(["--study", sid]) == 2
    out = capsys.readouterr().out
    assert "DATA UNAVAILABLE" in out and "deferrals table locked" in out
    assert not (tmp_path / "rule_studies" / f"{sid}_read.json").exists()


# =============================================================================
# Sizing studies (kind="sizing", S6; study automation D2 S6 PR 2)
# =============================================================================

def _s6_cli(monkeypatch, tmp_path, n=100, *, sizing_boom=False, decisions_boom=False, **study_kw):
    """S6 activated (a record in a temp OUTPUT_DIR), the synthetic legs and
    sizing rows of ``tests/test_rule_study_read_s6.py`` behind the store,
    mirrored real closes, an empty decision log and no stored closes."""
    from data import rule_shadow_store as rss
    from execution import rule_studies as rs
    from settings import settings
    from tests import test_rule_study_read_s6 as s6t

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    q = rs.get_queued("s6_sizing")
    path = rs.activation_path(q.study_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"study_id": q.study_id, "start_date": s6t.START.isoformat(),
                                "definition_identity": rs.definition_identity(q.definition),
                                "controls_in_force": {"PAPER_PIPELINE_PROBE_WEIGHT": 0.01,
                                                      "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY": True}}))
    sizing, legs = s6t._study(n, **study_kw)

    def read_frame(self, *a, **k):
        ids = k.get("study_ids")
        return legs if ids is None or q.study_id in ids else legs.iloc[0:0]

    def read_sizing(self, study_id=None, *, strict=False):
        assert strict is True
        if sizing_boom:
            raise RuntimeError("sizing table locked")
        return sizing

    monkeypatch.setattr(rss.RuleShadowStore, "read_frame", read_frame)
    monkeypatch.setattr(rss.RuleShadowStore, "read_sizing", read_sizing)
    monkeypatch.setattr(rpt, "_load_closed_trades", lambda ids: s6t._real(legs))
    monkeypatch.setattr(rpt, "_load_entry_decisions", lambda since: (None, "decisions locked") if decisions_boom
                        else (pd.DataFrame(columns=["strategy_id", "outcome", "session", "trading_date"]), None))
    seen = {}
    monkeypatch.setattr(rpt, "_load_leg_closes", lambda syms, since, today: seen.setdefault("closes", {}))
    monkeypatch.setattr(rpt, "_today_et", lambda: s6t.TODAY)
    return q.study_id, seen


def test_main_s6_progress_prints_only_the_registered_fields(monkeypatch, tmp_path, capsys):
    sid, seen = _s6_cli(monkeypatch, tmp_path, n=40)
    assert rpt.main(["--study", sid]) == 0
    out = capsys.readouterr().out
    assert "Entries counted: 40 / 100 planned; divergent (weights differ) in the cohort: B 20 (need 25)." in out
    assert "progress only" in out and "mean d" not in out and "agreement" not in out.lower()
    assert "sum w" not in out
    assert "closes" not in seen  # stored closes are read only at the read point
    assert not (tmp_path / "rule_studies" / f"{sid}_read.json").exists()


def test_main_s6_freezes_the_read_once_and_reports_adopt(monkeypatch, tmp_path, capsys):
    sid, seen = _s6_cli(monkeypatch, tmp_path)
    assert rpt.main(["--study", sid, "--json"]) == 0
    [rep] = json.loads(capsys.readouterr().out)
    assert "closes" in seen
    assert rep["kind"] == "sizing" and rep["results"]["B"]["verdict"] == "ADOPT"
    assert rep["recommended_arm"] == "B" and rep["frozen_read_path"].endswith(f"{sid}_read.json")
    frozen = (tmp_path / "rule_studies" / f"{sid}_read.json").read_text()
    assert rpt.main(["--study", sid]) == 0
    text = capsys.readouterr().out
    assert "Frozen read of" in text and "verdict: ADOPT" in text and "PAPER_PIPELINE_FLAT_PROBE_SIZING" in text
    assert (tmp_path / "rule_studies" / f"{sid}_read.json").read_text() == frozen


def test_main_s6_underpowered_freezes_from_the_weights(monkeypatch, tmp_path, capsys):
    sid, _seen = _s6_cli(monkeypatch, tmp_path, divergent=lambda i: i % 5 == 0)
    assert rpt.main(["--study", sid]) == 0
    out = capsys.readouterr().out
    assert "verdict: UNDERPOWERED" in out and "usable pairs" not in out
    assert (tmp_path / "rule_studies" / f"{sid}_read.json").exists()


@pytest.mark.parametrize("kw,needle", [({"sizing_boom": True}, "sizing table locked"),
                                       ({"decisions_boom": True}, "decisions locked")])
def test_main_s6_unreadable_inputs_are_data_unavailable(monkeypatch, tmp_path, capsys, kw, needle):
    sid, _seen = _s6_cli(monkeypatch, tmp_path, **kw)
    assert rpt.main(["--study", sid]) == 2
    out = capsys.readouterr().out
    assert "DATA UNAVAILABLE" in out and needle in out
    assert not (tmp_path / "rule_studies" / f"{sid}_read.json").exists()


# =============================================================================
# Exit-rules studies (kind="exit_rules", S5; study automation D2 S5 PR 2)
# =============================================================================

def _s5_cli(monkeypatch, tmp_path, n=120, *, k_act=2.0, today=None, closes_boom=False, **legs_kw):
    """S5 activated (a record with k_act in a temp OUTPUT_DIR), the synthetic
    legs of ``tests/test_rule_study_read_s5.py`` behind the store and mirrored
    real closes. Stored bars and the decision log are never read for this kind."""
    from data import rule_shadow_store as rss
    from execution import rule_studies as rs
    from settings import settings
    from tests import test_rule_study_read_s5 as s5t

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    q = rs.get_queued("s5_exit_rules")
    path = rs.activation_path(q.study_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"study_id": q.study_id, "start_date": s5t.START.isoformat(),
                                "definition_identity": rs.definition_identity(q.definition),
                                "controls_in_force": {"PAPER_PIPELINE_ATR_STOP_MULTIPLE": k_act}}))
    legs = s5t._legs(range(n), study=s5t.resolved(k_act), **legs_kw)

    def read_frame(self, *a, **k):
        ids = k.get("study_ids")
        return legs if ids is None or q.study_id in ids else legs.iloc[0:0]

    def boom(*a, **k):
        raise AssertionError("an exit-rules read never loads stored bars or the decision log")

    def closed(ids):
        if closes_boom:
            raise RuntimeError("closed trades locked")
        return s5t._real(legs)

    monkeypatch.setattr(rss.RuleShadowStore, "read_frame", read_frame)
    monkeypatch.setattr(rpt, "_load_closed_trades", closed)
    monkeypatch.setattr(rpt, "_load_leg_closes", boom)
    monkeypatch.setattr(rpt, "_load_entry_decisions", boom)
    monkeypatch.setattr(rpt, "_today_et", lambda: today or s5t.TODAY)
    return q.study_id


def test_main_s5_progress_prints_only_the_registered_fields(monkeypatch, tmp_path, capsys):
    sid = _s5_cli(monkeypatch, tmp_path, n=40)
    assert rpt.main(["--study", sid]) == 0
    out = capsys.readouterr().out
    assert "Every arm stops at k_act 2 x ATR" in out and "Entries with legs: 40 / 120 planned." in out
    assert "divergent pairs B vs A: 40 / 25 needed" in out and "Shadow agreement: 100.0%" in out
    assert "arm C (treatment): signal exit, fixed ATR stop + 20-session time stop" in out
    assert "progress only" in out and "mean d" not in out and "verdict:" not in out
    assert "time stops" not in out and "close reasons" not in out
    assert not (tmp_path / "rule_studies" / f"{sid}_read.json").exists()


def test_main_s5_freezes_the_read_once_and_names_the_adoption_key(monkeypatch, tmp_path, capsys):
    sid = _s5_cli(monkeypatch, tmp_path)
    assert rpt.main(["--study", sid, "--json"]) == 0
    [rep] = json.loads(capsys.readouterr().out)
    assert rep["kind"] == "exit_rules" and rep["results"]["B"]["verdict"] == "ADOPT"
    assert rep["results"]["C"]["verdict"] == "KEEP" and rep["recommended_arm"] == "B"
    assert rep["activation_multiple"] == 2.0 and rep["frozen_read_path"].endswith(f"{sid}_read.json")
    frozen = (tmp_path / "rule_studies" / f"{sid}_read.json").read_text()
    assert rpt.main(["--study", sid]) == 0
    text = capsys.readouterr().out
    # S5's ADOPT writes a paper-only key since D2 S5 PR 3 (batch review #12, F5).
    assert "Frozen read of" in text and "verdict: ADOPT" in text and "report-only" not in text
    assert "arm B writes PAPER_PIPELINE_TRAILING_STOP_ENABLED=True" in text
    assert "time stops 120" in text and "marks check B vs A" in text
    assert (tmp_path / "rule_studies" / f"{sid}_read.json").read_text() == frozen


def test_main_s5_pending_prints_no_result(monkeypatch, tmp_path, capsys):
    from tests import test_rule_study_read_s5 as s5t

    sid = _s5_cli(monkeypatch, tmp_path, today=s5t.LATE, closes_boom=True)
    assert rpt.main(["--study", sid]) == 2
    out = capsys.readouterr().out
    assert "DATA UNAVAILABLE: real main_pipeline closes unreadable" in out and "READ PENDING" in out
    assert "verdict:" not in out and "mean d" not in out and "exploratory" not in out
    assert not (tmp_path / "rule_studies" / f"{sid}_read.json").exists()
