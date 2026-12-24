"""
tests/test_forecast_band_shadow.py
==================================
F2's live shadow (``forecasting/forecast_band_shadow.py``): the ACI path equals
the replay's, no outcome due on or after the stamped day is used, rows are
write-once and ex ante, and the forecast ledger is never written. Synthetic
data only.
"""
from __future__ import annotations

import math
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from forecasting import forecast_band_shadow as shadow
from validation import lab_forecast as lf

ET = ZoneInfo("America/New_York")
#: A holiday-free stretch, so business days are sessions (as lf.aci_half_widths counts).
SESSIONS = pd.bdate_range("2027-02-16", "2027-03-25")
H = 10
MID, SD = math.log(100.0), 0.04


def _clock(day: pd.Timestamp, hour: int = 2, minute: int = 30):
    """02:30 ET on the business day after ``day`` (the lab pass)."""
    nxt = day + pd.offsets.BDay(1)
    now = datetime(nxt.year, nxt.month, nxt.day, hour, minute, tzinfo=ET).astimezone(timezone.utc)
    return lambda: now


def _ledger(path: Path) -> Path:
    from forecasting.forecast_tracker import ForecastTracker

    ForecastTracker(db_path=str(path))
    return path


def _add(path: Path, day, *, symbol="AAA", h=H, lower=None, upper=None, scale=None, model="monte_carlo",
         actual=None, raw=None, reason=None) -> int:
    k = scale or 1.0
    lower = math.exp(MID - lf.Z90 * k * SD) if lower is None else lower
    upper = math.exp(MID + lf.Z90 * k * SD) if upper is None else upper
    iso = pd.Timestamp(day).date().isoformat()
    conn = sqlite3.connect(path)
    cur = conn.execute(
        "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, forecast_price, "
        "forecast_lower, forecast_upper, band_scale, recorded_at, forecast_day, actual_price, "
        "actual_price_raw, unscorable_reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (symbol, model, h, f"{iso}T21:00:00+00:00", 100.0, lower, upper, scale, "x", iso, actual, raw, reason))
    conn.commit()
    conn.close()
    return cur.lastrowid


def _mature(path: Path, row_id: int, raw: float, total: float | None = None) -> None:
    conn = sqlite3.connect(path)
    conn.execute("UPDATE forecast_errors SET actual_price = ?, actual_price_raw = ? WHERE id = ?",
                 (raw if total is None else total, raw, row_id))
    conn.commit()
    conn.close()


def _rows(db: Path, sql: str):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql)]
    finally:
        conn.close()


@pytest.fixture
def dbs(tmp_path):
    return _ledger(tmp_path / "ledger.db"), tmp_path / "shadow.db"


def _run(dbs, day, **kw):
    return shadow.run_shadow(clock=kw.pop("clock", _clock(day)), ledger_path=dbs[0], shadow_path=dbs[1])


def test_alpha_path_equals_the_replay(dbs):
    ledger, db = dbs
    n = len(SESSIONS)
    rng = np.random.default_rng(7)
    err = np.abs(rng.standard_normal(n)) * np.where(np.arange(n) % 9 < 5, 2.5, 0.6)  # misses cluster
    sign = np.where(rng.random(n) < 0.5, -1.0, 1.0)
    ids = []
    for t, day in enumerate(SESSIONS):
        # The ledger fills an outcome on the first cycle after its due day.
        for i in range(t):
            if SESSIONS[i] + pd.offsets.BDay(H) < day:
                _mature(ledger, ids[i], math.exp(MID + sign[i] * err[i] * SD))
        ids.append(_add(ledger, day))
        _run(dbs, day)
    alphas, z = lf.aci_half_widths(err, H)
    got = _rows(db, "SELECT * FROM band_shadow ORDER BY forecast_day")
    assert len(got) == n
    assert np.allclose([r["aci_alpha"] for r in got], alphas, rtol=0, atol=1e-12)
    assert len({round(r["aci_alpha"], 4) for r in got}) > 3  # it moved
    for r, zt in zip(got, z):
        assert math.log(r["aci_upper"]) == pytest.approx(MID + zt * SD, abs=1e-12)
        assert math.log(r["aci_lower"]) == pytest.approx(MID - zt * SD, abs=1e-12)


def test_an_outcome_due_on_or_after_the_day_changes_nothing(tmp_path):
    day = pd.Timestamp("2027-03-16")
    due_today = day - pd.offsets.BDay(H)          # due == day
    due_before = due_today - pd.offsets.BDay(1)   # due == day - 1
    result = {}
    for label, price in (("inside", 100.0), ("far", 130.0)):
        dbs = _ledger(tmp_path / f"{label}.db"), tmp_path / f"{label}_shadow.db"
        first = _add(dbs[0], due_before)
        second = _add(dbs[0], due_today)
        _run(dbs, due_before)
        _run(dbs, due_today)
        _mature(dbs[0], first, 100.0)
        _mature(dbs[0], second, price)            # due on the stamped day
        _add(dbs[0], day)
        _run(dbs, day)
        result[label] = _rows(dbs[1], f"SELECT * FROM band_shadow WHERE forecast_day = '{day.date()}'")[0]
        assert _rows(dbs[1], "SELECT outcome_status FROM band_shadow ORDER BY forecast_day") == [
            {"outcome_status": "scored"}, {"outcome_status": "pending"}, {"outcome_status": "pending"}]
    assert result["inside"] == {**result["far"], "ledger_id": result["inside"]["ledger_id"]}
    assert result["inside"]["aci_alpha"] != 1.0 - lf.NOMINAL  # the earlier one was used


def test_rerun_is_idempotent(dbs):
    old, new = SESSIONS[0], SESSIONS[15]
    rid = _add(dbs[0], old)
    _run(dbs, old)
    _mature(dbs[0], rid, 200.0)
    _add(dbs[0], new)
    assert _run(dbs, new)["scored"] == 1
    before = _rows(dbs[1], "SELECT * FROM band_shadow ORDER BY forecast_day"), _rows(
        dbs[1], "SELECT * FROM band_calibration")
    again = _run(dbs, new, clock=_clock(new, 3, 0))
    assert (again["stamped"], again["scored"]) == (0, 0)
    assert before == (_rows(dbs[1], "SELECT * FROM band_shadow ORDER BY forecast_day"),
                      _rows(dbs[1], "SELECT * FROM band_calibration"))
    assert before[1][0]["n_updates"] == 1
    assert before[0][0]["aci_miss"] == 1 and before[0][0]["mc_miss"] == 1


def test_scale_break_and_missing_price_are_never_scored(dbs):
    day, later = SESSIONS[0], SESSIONS[15]
    ids = {s: _add(dbs[0], day, symbol=s) for s in ("SPLIT", "NORAW", "DIV", "MOVE", "BAD")}
    _run(dbs, day)
    _mature(dbs[0], ids["SPLIT"], 50.0, total=100.0)
    conn = sqlite3.connect(dbs[0])
    conn.execute("UPDATE forecast_errors SET actual_price = 100 WHERE id = ?", (ids["NORAW"],))
    conn.execute("UPDATE forecast_errors SET unscorable_reason = 'x' WHERE id = ?", (ids["BAD"],))
    conn.commit()
    conn.close()
    _mature(dbs[0], ids["DIV"], 94.0, total=100.0)    # a 6% dividend
    _mature(dbs[0], ids["MOVE"], 103.0, total=100.0)  # the live price moved after the close
    out = _run(dbs, later)
    assert (out["scored"], out["scale_break"], out["unscorable"]) == (2, 1, 1)
    got = {r["symbol"]: r for r in _rows(dbs[1], "SELECT * FROM band_shadow")}
    assert got["SPLIT"]["outcome_status"] == "scale_break"
    assert got["NORAW"]["outcome_status"] == "pending"
    assert got["DIV"]["outcome"] == 94.0 and got["MOVE"]["outcome"] == 103.0
    for s in ("SPLIT", "NORAW", "BAD"):
        assert got[s]["aci_miss"] is None and got[s]["outcome"] is None
    assert {r["symbol"] for r in _rows(dbs[1], "SELECT * FROM band_calibration WHERE n_updates > 0")} == {
        "DIV", "MOVE"}


def test_the_recorded_widening_and_shift_are_undone(dbs):
    day = SESSIONS[0]
    shift, scale = -0.01, 1.7
    _add(dbs[0], day, lower=math.exp(MID + shift - lf.Z90 * scale * SD),
         upper=math.exp(MID + shift + lf.Z90 * scale * SD), scale=scale)
    _run(dbs, day)
    (row,) = _rows(dbs[1], "SELECT * FROM band_shadow")
    z = lf._NORMAL.inv_cdf(0.95)
    assert math.log(row["aci_lower"]) == pytest.approx(MID + shift - z * SD, abs=1e-12)
    assert math.log(row["aci_upper"]) == pytest.approx(MID + shift + z * SD, abs=1e-12)
    assert row["band_scale"] == scale


def test_it_undoes_run_monte_carlo():
    from forecasting_engine import ForecastingEngine

    args = (100.0, 0.001, 0.02, 10)
    mc = ForecastingEngine.__new__(ForecastingEngine).run_monte_carlo
    _, lo, hi = mc(*args, band_scale=1.4, band_log_shift=-0.003)
    _, raw_lo, raw_hi = mc(*args, band_log_shift=-0.003)
    alpha = 1.0 - lf.NOMINAL
    band = shadow.aci_band(lo, hi, 1.4, alpha)
    assert band[0] == pytest.approx(raw_lo, rel=1e-12) and band[1] == pytest.approx(raw_hi, rel=1e-12)


def test_unusable_rows_are_skipped(dbs):
    day = SESSIONS[0]
    _add(dbs[0], day, symbol="NOBAND", lower=float("nan"), upper=110.0)
    _add(dbs[0], day, symbol="FLAT", lower=100.0, upper=100.0)
    _add(dbs[0], day, symbol="KNOWN", actual=101.0, raw=101.0)
    _add(dbs[0], day, symbol="UNSC", reason="x")
    _add(dbs[0], day, symbol="OTHER", model="monte_carlo_t")
    _add(dbs[0], day, symbol="H60", h=60)
    conn = sqlite3.connect(dbs[0])
    conn.execute("UPDATE forecast_errors SET forecast_upper = NULL WHERE symbol = 'NOBAND'")
    conn.commit()
    conn.close()
    _add(dbs[0], day, symbol="OK", h=30)
    out = _run(dbs, day)
    assert (out["stamped"], out["skipped"]) == (1, 4)
    assert [(r["symbol"], r["horizon"]) for r in _rows(dbs[1], "SELECT * FROM band_shadow")] == [("OK", 30)]


def test_the_ledger_is_not_touched(dbs):
    day, later = SESSIONS[0], SESSIONS[15]
    rid = _add(dbs[0], day)
    _run(dbs, day)
    _mature(dbs[0], rid, 100.0)
    _add(dbs[0], later)
    before = dbs[0].read_bytes(), _rows(dbs[0], "SELECT * FROM forecast_errors")
    assert _run(dbs, later)["scored"] == 1
    assert (dbs[0].read_bytes(), _rows(dbs[0], "SELECT * FROM forecast_errors")) == before


@pytest.mark.parametrize("now", [
    datetime(2027, 3, 2, 9, 30, tzinfo=ET),   # Monday's rows, at Tuesday's open
    datetime(2027, 3, 2, 17, 0, tzinfo=ET),
])
def test_a_late_run_writes_nothing(dbs, now):
    _add(dbs[0], "2027-03-01")
    out = shadow.run_shadow(clock=lambda: now.astimezone(timezone.utc), ledger_path=dbs[0], shadow_path=dbs[1])
    assert out["day"] is None and not dbs[1].exists()


def test_a_run_that_crosses_the_open_commits_nothing(dbs):
    _add(dbs[0], "2027-03-01")
    times = iter([datetime(2027, 3, 2, 9, 29, tzinfo=ET), datetime(2027, 3, 2, 9, 31, tzinfo=ET)])
    out = shadow.run_shadow(clock=lambda: next(times), ledger_path=dbs[0], shadow_path=dbs[1])
    assert out["day"] is None
    assert _rows(dbs[1], "SELECT name FROM sqlite_master WHERE type = 'table'") == []


def test_stamp_day():
    at = lambda *a: shadow.stamp_day(datetime(*a, tzinfo=ET))  # noqa: E731
    assert at(2027, 1, 1, 2, 30) is None                       # 2026-12-31
    assert at(2027, 1, 5, 2, 30) == date(2027, 1, 4)
    assert at(2027, 1, 9, 2, 30) == date(2027, 1, 8)           # Saturday's pass
    assert at(2027, 1, 19, 2, 30) == date(2027, 1, 15)         # after MLK day


def test_before_the_start_nothing_happens(dbs):
    _add(dbs[0], "2026-12-30")
    sched = SimpleNamespace(dry_run=False, now_utc=datetime(2026, 12, 31, 7, 30, tzinfo=timezone.utc))
    assert shadow.scheduler_stage(sched, clock=lambda: sched.now_utc, ledger_path=dbs[0], shadow_path=dbs[1]) == []
    assert not dbs[1].exists()


def test_scheduler_stage(dbs):
    day = SESSIONS[0]
    _add(dbs[0], day)
    clock = _clock(day)
    dry = SimpleNamespace(dry_run=True, now_utc=clock())
    kw = dict(clock=clock, ledger_path=dbs[0], shadow_path=dbs[1])
    assert shadow.scheduler_stage(dry, **kw) == [] and not dbs[1].exists()
    live = SimpleNamespace(dry_run=False, now_utc=clock())
    (event,) = shadow.scheduler_stage(live, **kw)
    assert (event.study, event.push) == ("f2_bands", False) and "1 bands stamped" in event.detail
    dbs[1].write_bytes(b"not a database" * 100)
    (error,) = shadow.scheduler_stage(live, **kw)
    assert error.kind == "error"


def test_default_paths_are_the_resolvers(tmp_path):
    from settings import settings

    path, reason = shadow.shadow_db_path()
    assert reason is None and Path(path) == Path(settings.LOCAL_DATA_ROOT) / "lab_forecast_shadow.db"
    assert shadow._ledger_path().endswith(".db")


def test_progress_is_counts_only(dbs):
    day, later = SESSIONS[0], SESSIONS[15]
    rid = _add(dbs[0], day)
    _run(dbs, day)
    _mature(dbs[0], rid, 100.0)
    _add(dbs[0], later)
    _run(dbs, later)
    conn = sqlite3.connect(dbs[1])
    got = shadow.progress(conn)
    conn.close()
    ten = got["horizons"]["10"]
    assert (ten["rows"], ten["days"], ten["matured"], ten["pending"], ten["non_overlapping_matured"],
            ten["bands_to_target_all_groups"]) == (2, 2, 1, 1, 1, 249)

    def leaves(v):
        return [x for i in v.values() for x in leaves(i)] if isinstance(v, dict) else [v]

    assert all(type(x) is int for x in leaves(got))
