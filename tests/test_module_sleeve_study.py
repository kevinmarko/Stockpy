"""Tests for execution/module_sleeve_study.py (M1's read library).

Pre-registration: docs/experiments/m1_module_sleeves.md. Covers the registered
constants, which round trips count (registration boundary, partial closes,
open trips, unmeasured returns), the read point and hard stop (incl. a late
run), progress carrying no outcome, the week-clustered bootstrap (seeded,
power, undefined draws), the floors, Holm over a fixed m = 18 and the PASS rule.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from execution import module_sleeve_study as m1

ET = ZoneInfo("America/New_York")
REPO = Path(__file__).resolve().parents[1]
CTRL = m1.CONTROL_ID
MOD0 = "module/" + m1.M1_MODULES[0]


def _utc_naive(et_dt: datetime) -> datetime:
    return et_dt.replace(tzinfo=ET).astimezone(timezone.utc).replace(tzinfo=None)


_TID = [0]


def row(sid, entry_et, exit_et, ret=0.01, *, pnl=10.0, partial=None, side="buy", qty=10.0,
        entry_price=100.0, symbol=None):
    _TID[0] += 1
    return {
        "trade_id": _TID[0], "strategy_id": sid, "symbol": symbol or f"S{_TID[0]}", "side": side,
        "qty": qty, "entry_ts": _utc_naive(entry_et) if entry_et is not None else None,
        "entry_price": entry_price, "exit_ts": _utc_naive(exit_et), "exit_price": entry_price * (1 + ret),
        "commission": 0.0, "realized_pnl": pnl, "realized_pnl_pct": ret, "close_reason": "signal",
        "partial_close": partial,
    }


def _weekday(d: date, k: int) -> date:
    """The k-th weekday on or after d."""
    out = d
    n = 0
    while True:
        if out.weekday() < 5:
            if n == k:
                return out
            n += 1
        out += timedelta(days=1)


def trips_for(sid, n, *, start=date(2026, 11, 30), ret=lambda i: 0.01, per_day=1):
    """n round trips of sleeve ``sid``, entered at 10:00 ET and exited at 15:00
    ET the same weekday, ``per_day`` a day, starting on ``start``."""
    out = []
    for i in range(n):
        d = _weekday(start, i // per_day)
        out.append(row(sid, datetime(d.year, d.month, d.day, 10, 0), datetime(d.year, d.month, d.day, 15, 0),
                       ret(i)))
    return out


# ---------------------------------------------------------------------------
# Registered constants
# ---------------------------------------------------------------------------

def test_constants_match_the_registration():
    assert m1.M1_M == 18 == len(set(m1.M1_MODULES))
    assert (m1.PLANNED_N, m1.FLOOR_N) == (120, 60)
    assert m1.REGISTERED_ON == date(2026, 11, 27)
    assert m1.FIRST_ENTRY_DATE == date(2026, 11, 28)
    assert m1.HARD_STOP == date(2027, 11, 26)  # 52 weeks after sign-off
    assert (m1.DRAWS, m1.ALPHA, m1.MAX_UNDEFINED_SHARE) == (10_000, 0.05, 0.01)
    assert CTRL == "module/control_random"
    assert m1.sleeve_ids()[-1] == CTRL and len(m1.sleeve_ids()) == 19


def test_module_list_equals_the_study_file():
    text = (REPO / m1.DOC_PATH).read_text(encoding="utf-8")
    para = text.split("The registered module list is the 18 modules", 1)[1].split("**m = 18", 1)[0]
    names = re.findall(r"`([a-z0-9_]+)`", para)
    names = [n for n in names if n not in ("signals", "registry", "global_registry")]
    assert tuple(names) == m1.M1_MODULES


def test_every_module_is_registered():
    from signals.registry import global_registry

    assert set(m1.M1_MODULES) <= set(global_registry.get_all().keys())


def test_read_path_is_the_registered_one(tmp_path):
    assert m1.read_path(tmp_path) == tmp_path / "module_sleeves" / "m1_read.json"
    assert m1.note_path(tmp_path) == tmp_path / "module_sleeves" / "m1_note.md"


# ---------------------------------------------------------------------------
# Which trips count
# ---------------------------------------------------------------------------

def test_registration_boundary_is_the_et_entry_date():
    rows = [
        row(CTRL, datetime(2026, 11, 27, 23, 59), datetime(2026, 11, 30, 15, 0)),  # 11-27 ET: out
        row(CTRL, datetime(2026, 11, 28, 0, 0), datetime(2026, 11, 30, 15, 0)),    # 11-28 ET: in
        # 2026-11-28 03:00 UTC is 11-27 22:00 ET: out.
        {**row(CTRL, datetime(2026, 11, 30, 10, 0), datetime(2026, 11, 30, 15, 0)),
         "entry_ts": datetime(2026, 11, 28, 3, 0)},
    ]
    ts = m1.study_trips(rows)
    assert len(ts["trips"][CTRL]) == 1
    assert ts["trips"][CTRL][0]["entry_date"] == date(2026, 11, 28)
    assert ts["dropped"][CTRL]["before_registration"] == 2


def test_unknown_entry_time_is_counted_never_dated():
    ts = m1.study_trips([row(CTRL, None, datetime(2026, 12, 1, 15, 0))])
    assert ts["trips"][CTRL] == [] and ts["dropped"][CTRL]["entry_ts_unknown"] == 1


def test_partial_closes_merge_into_one_trip_on_total_notional():
    e, x1, x2 = datetime(2026, 12, 1, 10), datetime(2026, 12, 2, 11), datetime(2026, 12, 3, 11)
    a = row(MOD0, e, x1, 0.10, pnl=50.0, partial=True, qty=5.0, symbol="AAA")
    b = row(MOD0, e, x2, -0.02, pnl=-30.0, partial=False, qty=15.0, symbol="AAA")
    ts = m1.study_trips([a, b])
    [t] = ts["trips"][MOD0]
    assert t["rows"] == 2
    assert t["pnl"] == pytest.approx(20.0)
    assert t["ret_pct"] == pytest.approx(100.0 * 20.0 / (100.0 * 20.0))  # P&L / total entry notional
    assert t["exit_date"] == date(2026, 12, 3)


def test_a_trip_whose_last_close_is_partial_is_still_open():
    e = datetime(2026, 12, 1, 10)
    a = row(MOD0, e, datetime(2026, 12, 2, 11), 0.05, partial=True, symbol="AAA")
    ts = m1.study_trips([a])
    assert ts["trips"][MOD0] == [] and ts["dropped"][MOD0]["still_open"] == 1
    b = row(MOD0, e, datetime(2026, 12, 3, 11), 0.01, partial=True, symbol="AAA")
    ts = m1.study_trips([a, b])
    assert ts["trips"][MOD0] == [] and ts["dropped"][MOD0]["still_open"] == 1


def test_untagged_rows_of_one_position_are_never_merged():
    e = datetime(2026, 12, 1, 10)
    a = row(MOD0, e, datetime(2026, 12, 2, 11), 0.05, partial=None, symbol="AAA")
    b = row(MOD0, e, datetime(2026, 12, 3, 11), 0.01, partial=None, symbol="AAA")
    assert len(m1.study_trips([a, b])["trips"][MOD0]) == 2


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), "x"])
def test_an_unmeasured_return_is_counted_never_zero(bad):
    r = row(MOD0, datetime(2026, 12, 1, 10), datetime(2026, 12, 1, 15))
    r["realized_pnl_pct"] = bad
    ts = m1.study_trips([r])
    assert ts["trips"][MOD0] == [] and ts["dropped"][MOD0]["return_unmeasured"] == 1


def test_a_short_row_is_not_long():
    ts = m1.study_trips([row(MOD0, datetime(2026, 12, 1, 10), datetime(2026, 12, 1, 15), side="sell")])
    assert ts["dropped"][MOD0]["not_long"] == 1


def test_a_module_outside_the_eighteen_is_not_registered():
    ts = m1.study_trips([row("module/brand_new", datetime(2026, 12, 1, 10), datetime(2026, 12, 1, 15)),
                         row("main_pipeline", datetime(2026, 12, 1, 10), datetime(2026, 12, 1, 15))])
    assert ts["not_registered"] == {"module/brand_new": 1}
    assert all(v == [] for v in ts["trips"].values())


def test_entry_session_split_is_by_the_et_clock():
    rows = [row(MOD0, datetime(2026, 12, 1, 8, 0), datetime(2026, 12, 1, 15)),
            row(MOD0, datetime(2026, 12, 1, 9, 30), datetime(2026, 12, 1, 15)),
            row(MOD0, datetime(2026, 12, 1, 16, 0), datetime(2026, 12, 2, 15))]
    assert [t["session"] for t in sorted(m1.study_trips(rows)["trips"][MOD0], key=lambda t: t["entry_ts"])] \
        == ["pre", "regular", "post"]


# ---------------------------------------------------------------------------
# Read point
# ---------------------------------------------------------------------------

def _ctrl_trips(n, **kw):
    return m1.study_trips(trips_for(CTRL, n, **kw))["trips"][CTRL]


def test_read_point_not_before_the_120th_control_trip():
    rp = m1.read_point(_ctrl_trips(119), date(2027, 6, 1))
    assert rp == {"d_star": None, "read_day": None, "reason": None, "reached": False}


def test_read_day_is_the_120th_trip_and_freezes_the_day_after():
    trips = _ctrl_trips(120)
    d = trips[-1]["exit_date"]
    on_day = m1.read_point(trips, d)
    assert on_day["read_day"] == d.isoformat() and on_day["reason"] == m1.REASON_POINT
    assert on_day["reached"] is False  # the read day is not complete yet
    after = m1.read_point(trips, d + timedelta(days=1))
    assert after["reached"] is True and after["d_star"] == d.isoformat()


def test_a_late_run_reads_the_same_window():
    rows = trips_for(CTRL, 125) + trips_for(MOD0, 130, ret=lambda i: 0.02)
    ts = m1.study_trips(rows)
    d = date.fromisoformat(m1.read_point(ts["trips"][CTRL], date(2028, 1, 1))["d_star"])
    a = m1.build_read(ts, d + timedelta(days=1), draws=500)
    b = m1.build_read(ts, d + timedelta(days=9), draws=500)
    assert a["control"]["n"] == b["control"]["n"] == 120
    assert a["results"] == b["results"]
    assert a["trips_after_read_day"][CTRL] == 5


def test_ties_at_the_120th_trip_break_by_exit_then_trade_id():
    trips = _ctrl_trips(121, per_day=11)
    assert m1.read_point(trips, date(2028, 1, 1))["d_star"] == trips[119]["exit_date"].isoformat()


def test_hard_stop_without_a_read_point():
    trips = _ctrl_trips(30)
    assert m1.read_point(trips, m1.HARD_STOP)["reached"] is False
    rp = m1.read_point(trips, m1.HARD_STOP + timedelta(days=1))
    assert rp["read_day"] == m1.HARD_STOP.isoformat() and rp["reason"] == m1.REASON_HARD_STOP and rp["reached"]


def test_a_read_point_after_the_hard_stop_reads_at_the_hard_stop():
    trips = _ctrl_trips(120, start=date(2027, 11, 22), per_day=10)
    assert trips[-1]["exit_date"] > m1.HARD_STOP
    rp = m1.read_point(trips, date(2027, 12, 1))
    assert rp["read_day"] == m1.HARD_STOP.isoformat() and rp["reason"] == m1.REASON_HARD_STOP


def test_build_read_refuses_before_the_read_point():
    ts = m1.study_trips(trips_for(CTRL, 50))
    with pytest.raises(ValueError, match="not reached"):
        m1.build_read(ts, date(2027, 1, 4))


# ---------------------------------------------------------------------------
# Progress: no outcome
# ---------------------------------------------------------------------------

_OUTCOME_KEYS = {"mean", "mean_pct", "d", "d_pct", "p", "p_holm", "verdict", "passing", "results",
                 "welch_p", "mean_usd", "exploratory"}


def _keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _keys(v)


def test_progress_carries_counts_and_dates_only():
    rows = trips_for(CTRL, 40) + trips_for(MOD0, 30, ret=lambda i: 0.05)
    prog = m1.progress(m1.study_trips(rows), date(2027, 2, 1))
    assert prog["sleeves"][CTRL]["n"] == 40 and prog["sleeves"][MOD0]["n"] == 30
    assert prog["sleeves"]["module/" + m1.M1_MODULES[5]]["n"] == 0  # a real zero
    assert not (set(_keys(prog)) & _OUTCOME_KEYS)
    assert prog["read_point"]["reached"] is False
    assert prog["control_eta"]["planned_n"] == 120


def test_progress_text_has_no_outcome():
    import importlib

    script = importlib.import_module("scripts.module_sleeve_read")
    rows = trips_for(CTRL, 40) + trips_for(MOD0, 30, ret=lambda i: 0.05)
    text = script.format_progress(m1.progress(m1.study_trips(rows), date(2027, 2, 1)))
    assert "progress only" in text
    body = text.replace("no means, no differences, no verdict", "")
    for pattern in (r"\bmean\b", r" D ", r" p ", r"PASS", r"verdict:", r"pts", r"Holm"):
        assert not re.search(pattern, body), pattern


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

def _t(week, ret):
    return {"week": week, "ret_pct": ret}


def test_bootstrap_is_seeded_and_repeatable():
    rng = np.random.default_rng(1)
    mod = [_t(f"2027-W{w:02d}", float(rng.normal(1, 5))) for w in range(1, 21) for _ in range(4)]
    ctl = [_t(f"2027-W{w:02d}", float(rng.normal(0, 5))) for w in range(1, 21) for _ in range(4)]
    a = m1.cluster_bootstrap_p(mod, ctl, draws=2000, seed=[m1.SEED, 0])
    b = m1.cluster_bootstrap_p(mod, ctl, draws=2000, seed=[m1.SEED, 0])
    assert a == b and 0.0 <= a["p"] <= 1.0 and a["clusters"] == 20


def test_bootstrap_detects_a_large_shift_and_not_a_null():
    rng = np.random.default_rng(2)
    weeks = [f"2027-W{w:02d}" for w in range(1, 31)]
    ctl = [_t(w, float(rng.normal(0, 3))) for w in weeks for _ in range(4)]
    big = [_t(w, float(rng.normal(5, 3))) for w in weeks for _ in range(4)]
    same = [_t(w, float(rng.normal(0, 3))) for w in weeks for _ in range(4)]
    assert m1.cluster_bootstrap_p(big, ctl, draws=2000)["p"] < 0.01
    p_null = m1.cluster_bootstrap_p(same, ctl, draws=2000)["p"]
    assert 0.05 < p_null < 0.95


def test_bootstrap_keeps_a_week_together():
    """A shared weekly shock moves both groups: drawing weeks (not trips)
    keeps it out of the difference."""
    weeks = [f"2027-W{w:02d}" for w in range(1, 25)]
    shock = {w: (10.0 if i % 2 else -10.0) for i, w in enumerate(weeks)}
    mod = [_t(w, shock[w] + 0.1) for w in weeks for _ in range(3)]
    ctl = [_t(w, shock[w]) for w in weeks for _ in range(3)]
    res = m1.cluster_bootstrap_p(mod, ctl, draws=1000)
    assert res["d"] == pytest.approx(0.1)
    assert res["p"] < 0.01  # the shock cancels within each drawn week


def test_bootstrap_counts_undefined_draws():
    # The module trades in one week of 40; most draws miss it.
    weeks = [f"2027-W{w:02d}" for w in range(1, 41)]
    ctl = [_t(w, 0.0) for w in weeks]
    mod = [_t(weeks[0], 1.0) for _ in range(60)]
    res = m1.cluster_bootstrap_p(mod, ctl, draws=1000)
    assert res["undefined_draws"] > 0
    assert res["defined_draws"] + res["undefined_draws"] == 1000
    assert res["undefined_share"] == pytest.approx(res["undefined_draws"] / 1000)


# ---------------------------------------------------------------------------
# The read: floors, Holm, the decision rule
# ---------------------------------------------------------------------------

def _read(rows, draws=1000):
    ts = m1.study_trips(rows)
    rp = m1.read_point(ts["trips"][CTRL], date(2028, 1, 1))
    today = date.fromisoformat(rp["read_day"]) + timedelta(days=1)
    return m1.build_read(ts, today, draws=draws)


def _noisy(seed, mu, sd=3.0):
    rng = np.random.default_rng(seed)
    vals = rng.normal(mu, sd, 400) / 100.0
    return lambda i: float(vals[i])


def test_floor_59_is_underpowered_and_60_gets_a_verdict():
    rows = trips_for(CTRL, 120, ret=_noisy(1, 0.0))
    rows += trips_for("module/" + m1.M1_MODULES[0], 59, ret=_noisy(2, 0.0))
    rows += trips_for("module/" + m1.M1_MODULES[1], 60, ret=_noisy(3, 0.0))
    rep = _read(rows)
    r0, r1 = rep["results"][m1.M1_MODULES[0]], rep["results"][m1.M1_MODULES[1]]
    assert r0["verdict"] == m1.VERDICT_UNDERPOWERED and r0["p_used"] == 1.0 and r0["p"] is None
    assert r1["verdict"] in (m1.VERDICT_PASS, m1.VERDICT_NOT_DETECTED) and r1["p"] is not None


def test_a_module_with_no_trips_stays_in_m_with_p_one():
    rep = _read(trips_for(CTRL, 120, ret=_noisy(1, 0.0)))
    assert rep["m"] == 18 and len(rep["results"]) == 18
    assert all(r["verdict"] == m1.VERDICT_UNDERPOWERED and r["p_used"] == 1.0 and r["p_holm"] == 1.0
               for r in rep["results"].values())


def test_control_under_the_floor_at_the_hard_stop_makes_all_underpowered():
    rows = trips_for(CTRL, 50, ret=_noisy(1, 0.0))
    rows += trips_for("module/" + m1.M1_MODULES[0], 100, ret=_noisy(2, 5.0))
    ts = m1.study_trips(rows)
    rep = m1.build_read(ts, m1.HARD_STOP + timedelta(days=1), draws=500)
    assert rep["read_point_reason"] == m1.REASON_HARD_STOP
    assert all(r["verdict"] == m1.VERDICT_UNDERPOWERED for r in rep["results"].values())
    assert "control has 50 trips" in rep["results"][m1.M1_MODULES[0]]["verdict_reason"]


def test_a_strong_module_passes_after_holm_and_a_null_one_does_not():
    rows = trips_for(CTRL, 130, ret=_noisy(1, 0.0))
    rows += trips_for("module/" + m1.M1_MODULES[0], 130, ret=_noisy(2, 6.0))
    rows += trips_for("module/" + m1.M1_MODULES[1], 130, ret=_noisy(3, 0.0))
    rep = _read(rows, draws=2000)
    good, null = rep["results"][m1.M1_MODULES[0]], rep["results"][m1.M1_MODULES[1]]
    assert good["verdict"] == m1.VERDICT_PASS and good["p_holm"] < 0.05 and good["d_pct"] > 0
    assert null["verdict"] == m1.VERDICT_NOT_DETECTED
    assert rep["passing"] == [m1.M1_MODULES[0]]
    assert rep["report_only"] is True


def test_holm_uses_m_18_whatever_is_read():
    rows = trips_for(CTRL, 130, ret=_noisy(1, 0.0))
    rows += trips_for("module/" + m1.M1_MODULES[0], 130, ret=_noisy(2, 6.0))
    rep = _read(rows, draws=2000)
    r = rep["results"][m1.M1_MODULES[0]]
    # The smallest p is multiplied by m = 18 (17 modules sit at p = 1).
    assert r["p_holm"] == pytest.approx(min(1.0, 18 * r["p"]))


def test_pass_needs_a_positive_difference_and_holm_strictly_below_alpha(monkeypatch):
    rows = trips_for(CTRL, 130, ret=_noisy(1, 0.0))
    rows += trips_for("module/" + m1.M1_MODULES[0], 130, ret=_noisy(2, 0.0))
    ts = m1.study_trips(rows)
    today = date.fromisoformat(m1.read_point(ts["trips"][CTRL], date(2028, 1, 1))["read_day"]) + timedelta(days=1)

    def fake(p, d):
        return lambda *a, **k: {"d": d, "p": p, "clusters": 26, "draws": 10, "defined_draws": 10,
                                "undefined_draws": 0, "undefined_share": 0.0}

    monkeypatch.setattr(m1, "cluster_bootstrap_p", fake(0.05 / 18, 1.0))  # Holm p exactly 0.05
    assert m1.build_read(ts, today)["results"][m1.M1_MODULES[0]]["verdict"] == m1.VERDICT_NOT_DETECTED
    monkeypatch.setattr(m1, "cluster_bootstrap_p", fake(0.0001, -0.5))  # small p, D < 0
    assert m1.build_read(ts, today)["results"][m1.M1_MODULES[0]]["verdict"] == m1.VERDICT_NOT_DETECTED
    monkeypatch.setattr(m1, "cluster_bootstrap_p", fake(0.0001, 0.5))
    assert m1.build_read(ts, today)["results"][m1.M1_MODULES[0]]["verdict"] == m1.VERDICT_PASS


def test_more_than_one_percent_undefined_draws_is_underpowered(monkeypatch):
    rows = trips_for(CTRL, 130) + trips_for("module/" + m1.M1_MODULES[0], 130)
    ts = m1.study_trips(rows)
    today = date.fromisoformat(m1.read_point(ts["trips"][CTRL], date(2028, 1, 1))["read_day"]) + timedelta(days=1)

    def fake(share):
        return lambda *a, **k: {"d": 3.0, "p": 0.0001, "clusters": 26, "draws": 10_000,
                                "defined_draws": int(10_000 * (1 - share)),
                                "undefined_draws": int(10_000 * share), "undefined_share": share}

    monkeypatch.setattr(m1, "cluster_bootstrap_p", fake(0.0101))
    r = m1.build_read(ts, today)["results"][m1.M1_MODULES[0]]
    assert r["verdict"] == m1.VERDICT_UNDERPOWERED and r["p_used"] == 1.0
    monkeypatch.setattr(m1, "cluster_bootstrap_p", fake(0.01))  # exactly 1%: still measured
    assert m1.build_read(ts, today)["results"][m1.M1_MODULES[0]]["verdict"] == m1.VERDICT_PASS


def test_exploratory_numbers_never_change_a_verdict(monkeypatch):
    rows = trips_for(CTRL, 130, ret=_noisy(1, 0.0))
    rows += trips_for("module/" + m1.M1_MODULES[0], 130, ret=_noisy(2, 6.0))
    base = _read(rows, draws=1000)
    monkeypatch.setattr(m1, "_welch_p", lambda a, b: (0.999, None))
    monkeypatch.setattr(m1, "_dollars", lambda t: {"mean_usd": -1e9, "n": 0, "unmeasured": 0})
    other = _read(rows, draws=1000)
    assert {k: v["verdict"] for k, v in base["results"].items()} == \
        {k: v["verdict"] for k, v in other["results"].items()}
    assert base["exploratory"]["note"].startswith("exploratory")
    assert set(base["unavailable"]) == {"entries_against_plan", "regime_share"}


def test_frozen_identity_check():
    rep = _read(trips_for(CTRL, 120))
    assert m1.frozen_identity_problem(rep) is None
    assert m1.frozen_identity_problem([]) == "not a JSON object"
    assert m1.frozen_identity_problem({**rep, "modules": rep["modules"][:-1]}) == "registered module list differs"
    assert m1.frozen_identity_problem({**rep, "kind": "m1_progress"}) == "not an M1 read"
