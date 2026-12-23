"""
tests/test_lab_report.py
========================
``scripts/lab_report.py`` prints progress only: no loss, coverage, miss rate,
width, alpha or difference between models or bands, as a key or as a number.
Synthetic rows only.
"""
from __future__ import annotations

import re
import sqlite3

import pytest

from forecasting import forecast_band_shadow as shadow
from scripts import lab_report

BANNED = re.compile(r"loss|qlike|mse|coverage|miss|width|alpha|delta", re.IGNORECASE)
#: Values planted in the database that no report may echo.
SECRETS = ("0.1234", "0.0777", "87.65", "112.35", "101.01", "1.0321", "0.4321")


def _f2_db(path):
    conn = sqlite3.connect(path)
    for statement in shadow._SCHEMA:
        conn.execute(statement)
    conn.execute("INSERT INTO band_calibration VALUES ('AAA', 10, 0.1234, 7, '2027-01-04', 'x')")
    for day, status, miss in (("2027-01-04", "scored", 1), ("2027-01-05", "pending", None),
                              ("2027-01-06", "scale_break", None)):
        conn.execute("INSERT INTO band_shadow VALUES ('AAA', 10, ?, 1, 87.65, 112.35, 1.0321, 87.65, 112.35, "
                     "0.0777, 'x', 101.01, ?, 'x', ?, ?)", (day, status, miss, miss))
    conn.commit()
    conn.close()
    return path


def _f1_db(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE vol_forecasts (symbol, origin, horizon, model, forecast REAL, written_at, "
                 "bars_end, manifest_sha, code_rev, realized REAL, realized_at, forecast_recheck REAL, "
                 "PRIMARY KEY(symbol, origin, horizon, model))")
    for origin, realized, recheck in (("2027-01-07", 0.4321, 0.1234 * 1.5), ("2027-01-14", None, None)):
        for model, f in (("gjr", 0.1234), ("har", 0.0777)):
            conn.execute("INSERT INTO vol_forecasts VALUES ('AAA', ?, 5, ?, ?, 'x', 'x', 'x', 'x', ?, 'x', ?)",
                         (origin, model, f, realized, None if recheck is None else f * 1.5))
    conn.commit()
    conn.close()
    return path


def _keys(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _keys(v)


@pytest.mark.parametrize("study,build", [("f1", _f1_db), ("f2", _f2_db)])
@pytest.mark.parametrize("as_json", [True, False])
def test_nothing_but_counts_is_printed(tmp_path, capsys, study, build, as_json):
    db = build(tmp_path / "shadow.db")
    args = ["--study", study, "--db", str(db)] + (["--json"] if as_json else [])
    assert lab_report.main(args) == 0
    out = capsys.readouterr().out
    assert not BANNED.search(out), out
    for secret in SECRETS:
        assert secret not in out
    assert "recording" in out and lab_report.NOTHING not in out


def test_counts(tmp_path):
    two = lab_report.report("f2", _f2_db(tmp_path / "f2.db"))["progress"]["horizons"]["10"]
    assert (two["rows"], two["matured"], two["pending"], two["scale_breaks"]) == (3, 1, 1, 1)
    one = lab_report.report("f1", _f1_db(tmp_path / "f1.db"))
    assert one["progress"]["rows"] == 4 and one["progress"]["matured_rows"] == 2
    assert one["windows_to_target_for_the_furthest_name"] == 59
    assert one["max_recheck_relative_gap"] == pytest.approx(0.5)


def test_a_result_in_progress_output_is_dropped():
    got = lab_report.counts_only({"rows": 3, "aci_miss": 2, "mean_delta": 1, "coverage": 0.9, "ratio": 1.5,
                                  "first_day": "2027-01-04", "h": {"width": 4, "days": 2}})
    assert got == {"rows": 3, "first_day": "2027-01-04", "h": {"days": 2}}


@pytest.mark.parametrize("study", ["f1", "f2"])
def test_nothing_recorded_yet(tmp_path, capsys, study):
    for db in (tmp_path / "absent.db", tmp_path / "empty.db"):
        if db.name == "empty.db":
            sqlite3.connect(db).close()
        assert lab_report.main(["--study", study, "--db", str(db)]) == 0
        assert lab_report.NOTHING in capsys.readouterr().out
    assert not (tmp_path / "absent.db").exists()


def test_missing_module(monkeypatch, tmp_path, capsys):
    monkeypatch.setitem(lab_report.MODULES, "f1", "validation.no_such_module")
    assert lab_report.main(["--study", "f1", "--db", str(tmp_path / "x.db")]) == 0
    assert lab_report.NOTHING in capsys.readouterr().out


def test_default_database_and_a_damaged_one(capsys):
    from pathlib import Path

    from settings import settings

    path = Path(lab_report._db_path())
    assert path == Path(settings.LOCAL_DATA_ROOT) / "lab_forecast_shadow.db"
    damaged = path.parent / "damaged_shadow.db"
    damaged.parent.mkdir(parents=True, exist_ok=True)
    damaged.write_bytes(b"not a database" * 100)
    try:
        assert lab_report.main(["--study", "f2", "--db", str(damaged)]) == 1
        assert "cannot be read" in capsys.readouterr().err
    finally:
        damaged.unlink()
