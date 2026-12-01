"""data/eod_bar_store.py ``import-pickle``: seeding from the lab's bars pickles
with no network (plan ``.claude/fmp_bar_store_implementation_plan.md`` section 3.5).

The pickles are synthetic, written by ``scripts/lab_backtest.py::load_bars``
itself (with an injected fetcher), so their shape is exactly the real one; the
operator's real pickles are never read.
"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from data import eod_bar_store as ebs
from scripts import lab_backtest as bt
from tests._eod_bar_store_fakes import (
    ET,
    et,
    install_fake_usage,
    install_fake_vendor,
    make_bars,
    pin_clock,
)

DIV, RAW = ebs.RETURNS_VARIANT, ebs.UNIVERSE_VARIANT


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    pin_clock(monkeypatch, et(2026, 11, 30, 20))


@pytest.fixture
def store(tmp_path) -> ebs.EodBarStore:
    return ebs.EodBarStore(db_path=tmp_path / "bars.db")


def _universe() -> dict:
    """(variant -> symbol -> frame): as-traded bars are the adjusted ones x 1.02."""
    out = {DIV: {}, RAW: {}}
    for i, s in enumerate(["SPY", "AAA", "BBB"]):
        b = make_bars("2026-06-01", "2026-11-27", seed=40 + i)
        out[DIV][s] = b
        raw = b.copy()
        raw[["Open", "High", "Low", "Close"]] = (raw[["Open", "High", "Low", "Close"]] * 1.02).round(4)
        out[RAW][s] = raw
    out[RAW]["AAA"].loc["2026-07-01":"2026-07-10", "Volume"] = 0.0  # legacy zero volumes
    return out


def _write_pickle(path: Path, symbols, start: str, end: str, bars: dict, *, written_et: datetime) -> Path:
    def fetch(tickers, s, e, variant):
        return {t: f.loc[s:e] for t, f in bars[variant].items() if t in tickers}

    bt.load_bars(list(symbols), start, end, fetch, path, match_end=True)
    ts = written_et.timestamp()
    os.utime(path, (ts, ts))
    return path


def _final_et() -> datetime:
    return datetime(2026, 11, 27, 18, 0, tzinfo=ET)


def test_import_maps_rows_and_coverage(store, tmp_path):
    bars = _universe()
    p = _write_pickle(tmp_path / "from2005_bars_2026-11-27.pkl", ["SPY", "AAA", "BBB", "GONE"], "2026-06-01",
                      "2026-11-27", bars, written_et=_final_et())
    report = store.import_pickles([p])
    assert report["imported_counts"] == {DIV: 3, RAW: 3}
    assert report["missing"] == {DIV: ["GONE"], RAW: ["GONE"]}  # a symbol missing from the pickle stays uncovered
    assert store.coverage(DIV, "GONE") is None
    f = report["files"][0]
    assert (f["with_returns_bars"], f["with_universe_bars"], f["end_row_dropped"]) == (3, 3, False)
    cov = store.coverage(DIV, "AAA")
    assert (cov.covered_from, cov.last_bar, cov.checked_through) == ("2026-06-01", "2026-11-27", "2026-11-27")
    assert cov.earliest_returned is None and cov.history_exhausted is None and cov.ohlc_from is None
    assert cov.source == f"pickle:{p.name}" and cov.last_audit_utc is None
    got = store.read("AAA", DIV, "2026-06-01", "2026-11-27")
    pd.testing.assert_series_equal(got["Close"], bars[DIV]["AAA"]["Close"], check_freq=False, check_names=False)
    assert got[["Open", "High", "Low", "Volume"]].isna().all().all()  # OHLC never filled from Close
    raw = store.read("AAA", RAW, "2026-06-01", "2026-11-27")
    pd.testing.assert_series_equal(raw["Close"], bars[RAW]["AAA"]["Close"], check_freq=False, check_names=False)
    zero_days = raw.loc["2026-07-01":"2026-07-10", "Volume"]
    assert zero_days.isna().all() and report["volume_zero_as_null"] == len(zero_days)
    rest = raw["Volume"].drop(zero_days.index)
    pd.testing.assert_series_equal(rest, bars[RAW]["AAA"]["Volume"].drop(zero_days.index), check_freq=False,
                                   check_names=False)


def test_end_row_is_dropped_when_the_file_predates_the_final_cutoff(store, tmp_path):
    p = _write_pickle(tmp_path / "from2005_bars_2026-11-27.pkl", ["SPY", "AAA"], "2026-06-01", "2026-11-27",
                      _universe(), written_et=datetime(2026, 11, 27, 12, 30, tzinfo=ET))
    report = store.import_pickles([p])
    assert report["files"][0]["end_row_dropped"] is True
    assert store.coverage(DIV, "SPY").last_bar == "2026-11-25"
    assert store.coverage(DIV, "SPY").checked_through == "2026-11-25"


def test_overlapping_pickles_newer_file_wins_on_a_mismatch(store, tmp_path):
    bars = _universe()
    older = _write_pickle(tmp_path / "from2005_bars_2026-11-20.pkl", ["SPY", "AAA", "BBB"], "2026-06-01",
                          "2026-11-20", bars, written_et=datetime(2026, 11, 20, 18, 0, tzinfo=ET))
    changed = {v: {s: f.copy() for s, f in d.items()} for v, d in bars.items()}
    changed[DIV]["AAA"]["Close"] *= 0.999  # an ex-dividend between the two pickles
    newer = _write_pickle(tmp_path / "from2009_bars_2026-11-27.pkl", ["SPY", "AAA", "BBB"], "2026-09-01",
                          "2026-11-27", changed, written_et=_final_et())
    report = store.import_pickles([newer, older])
    assert report["overlap_mismatch"] == [f"{DIV}:AAA"]
    aaa = store.coverage(DIV, "AAA")
    assert aaa.covered_from == "2026-09-01" and aaa.source == f"pickle:{newer.name}"
    bbb = store.coverage(DIV, "BBB")  # matched exactly on the overlap: the union is imported
    assert bbb.covered_from == "2026-06-01" and bbb.last_bar == "2026-11-27"
    pd.testing.assert_series_equal(store.read("BBB", DIV, "2026-06-01", "2026-11-27")["Close"],
                                   bars[DIV]["BBB"]["Close"], check_freq=False, check_names=False)


def test_missing_spy_aborts_and_writes_nothing(store, tmp_path):
    bars = _universe()
    p = _write_pickle(tmp_path / "x_bars.pkl", ["AAA", "BBB"], "2026-06-01", "2026-11-27", bars,
                      written_et=_final_et())
    with pytest.raises(ValueError, match="SPY is missing"):
        store.import_pickles([p])
    assert store.coverage_many(DIV) == {}


@pytest.mark.parametrize("name", ["lab_2005_bars.pkl", "rehearsal/from2005_bars_2026-11-27.pkl",
                                  "quarantine/x.pkl"])
def test_refused_files_are_never_imported(store, tmp_path, name):
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    _write_pickle(p, ["SPY"], "2026-06-01", "2026-11-27", _universe(), written_et=_final_et())
    with pytest.raises(ValueError, match="never imported"):
        store.import_pickles([p])


def test_variants_must_match(store, tmp_path):
    p = tmp_path / "odd.pkl"
    pd.to_pickle({"key": {"symbols": ["SPY"], "start": "2026-06-01", "end": "2026-11-27",
                          "variants": ["full", RAW]},
                  "data": {"adj_close": pd.DataFrame(), "raw_close": pd.DataFrame(), "raw_volume": pd.DataFrame()}},
                 p)
    with pytest.raises(ValueError, match="variants"):
        store.import_pickles([p])


def test_import_is_idempotent_and_never_overwrites_fmp_rows(store, tmp_path, monkeypatch):
    bars = _universe()
    vendor = install_fake_vendor(monkeypatch)
    vendor.set(DIV, "SPY", bars[DIV]["SPY"] * 1.5)  # FMP rows that differ from the pickle
    store.ensure(object(), ["SPY"], [DIV], "2026-06-01", "2026-11-27")
    p = _write_pickle(tmp_path / "from2005_bars_2026-11-27.pkl", ["SPY", "AAA", "BBB"], "2026-06-01",
                      "2026-11-27", bars, written_et=_final_et())
    first = store.import_pickles([p])
    assert first["skipped_counts"] == {DIV: 1} and store.coverage(DIV, "SPY").source == "fmp"
    with store._conn() as conn:
        n1 = conn.execute("SELECT COUNT(*) FROM eod_bars").fetchone()[0]
    second = store.import_pickles([p])
    assert second["imported_counts"] == {} and second["skipped_counts"] == {DIV: 3, RAW: 3}
    with store._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM eod_bars").fetchone()[0] == n1
    assert store.read("SPY", DIV, "2026-06-01", "2026-11-27")["Close"].iloc[0] == pytest.approx(
        bars[DIV]["SPY"]["Close"].iloc[0] * 1.5)


def test_dry_run_writes_nothing_and_cli_reports(store, tmp_path, monkeypatch, capsys):
    p = _write_pickle(tmp_path / "from2005_bars_2026-11-27.pkl", ["SPY", "AAA"], "2026-06-01", "2026-11-27",
                      _universe(), written_et=_final_et())
    monkeypatch.setattr(ebs, "get_store", lambda: store)
    assert ebs.main(["import-pickle", str(p), "--dry-run"]) == 0
    assert '"dry_run": true' in capsys.readouterr().out
    assert store.coverage_many(DIV) == {}
    assert ebs.main(["import-pickle", str(p)]) == 0
    assert set(store.coverage_many(DIV)) == {"SPY", "AAA"}
    assert ebs.main(["status"]) == 0
    assert "rows:" in capsys.readouterr().out


def test_seeded_rows_top_up_without_a_refetch(store, tmp_path, monkeypatch):
    """After seeding, the first job probes the floor, audits once and tops up;
    an unchanged FMP answer compares equal to the seeded Close bit for bit."""
    bars = _universe()
    p = _write_pickle(tmp_path / "from2005_bars_2026-11-27.pkl", ["SPY", "AAA", "BBB"], "2026-06-01",
                      "2026-11-27", bars, written_et=_final_et())
    store.import_pickles([p])
    vendor = install_fake_vendor(monkeypatch)
    install_fake_usage(monkeypatch)
    for v in (DIV, RAW):
        for s, f in bars[v].items():
            nxt = make_bars("2026-11-30", "2026-11-30", seed=99)
            nxt[["Open", "High", "Low", "Close"]] = f["Close"].iloc[-1]
            vendor.set(v, s, pd.concat([f, nxt]))
    m = store.run_job("lab", ["SPY", "AAA", "BBB"], [DIV, RAW], "2026-05-29", "2026-11-30")
    assert m.complete, m.incomplete
    assert not any(c.from_date == "2026-05-29" and c.to_date == "2026-11-30" for c in vendor.calls)  # no refetch
    assert store.coverage(DIV, "AAA").history_exhausted == "2026-05-29"
    assert store.coverage(RAW, "AAA").last_bar == "2026-11-30"
    assert np.isfinite(store.read("AAA", RAW, "2026-11-30", "2026-11-30")["Volume"]).all()
