"""Tests for ``scripts/lab_backtest.py --study l2`` (paper lab study L2, the ML
ranker) and its scheduler wiring.

No network: bars come from a fake fetcher, EDGAR ratio frames from a fake
fetcher, the harness is a fake class, and the database is a temporary SQLite
file the runner opens read-only. The registered constants are used unchanged
(walk-forward from 2017, 1,600-row and 24-month fit floors, 200 rows per leaf),
so the synthetic bars run from 2009 to mid-2018.
"""
from __future__ import annotations

import json
import sqlite3
import urllib.error
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts import lab_backtest as bt
from scripts import lab_scheduler as ls
from tests.test_lab_ml_ranker import make_companyfacts
from validation import lab_ml_ranker
from validation.lab_stats import LAB_GATE_BASIS

N_NAMES = 30
NAMES = [f"S{i:02d}" for i in range(N_NAMES)]
CAL = pd.bdate_range("2009-01-01", "2018-06-29")
SECTORS = {s: ["Tech", "Energy", "Health"][i % 3] for i, s in enumerate(NAMES)}


def groups(sector_by_ticker):
    out = {}
    for k, v in sector_by_ticker.items():
        if v:
            out.setdefault(v, []).append(k)
    return out


class FakeFetch:
    def __init__(self, drop_returns=()):
        self.drop_returns = set(drop_returns)

    def __call__(self, tickers, start, end, variant):
        out = {}
        for i, t in enumerate(sorted(tickers)):
            if variant == bt.RETURNS_VARIANT and t in self.drop_returns:
                continue
            rng = np.random.default_rng(100 + i)
            close = 30 * np.exp(np.cumsum(rng.normal(0.0003, 0.014 + 0.0004 * (i % 6), len(CAL))))
            vol = rng.integers(300_000, 4_000_000, len(CAL)).astype(float)
            out[t] = pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close, "Volume": vol},
                                  index=CAL).loc[start:end]
        return out


def facts_for(sym: str) -> dict:
    """Synthetic trimmed EDGAR companyfacts (book equity, shares, L3's concepts)."""
    return make_companyfacts(sum(map(ord, sym)), first_year=2006, last_year=2018,
                             shares=float(1e8 + 1e6 * sum(map(ord, sym))))


class FakeReport:
    def __init__(self, name):
        self.name = name

    def to_summary_dict(self):
        return {"deployable": True, "sharpe": 0.9, "pbo": 0.0, "dsr": 0.97, "max_drawdown": 0.18,
                "report_date": "2026-11-30"}


class FakeHarness:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def run(self, start_date, end_date, X, y, strategy_name, **_):
        return FakeReport(strategy_name)


def _db(path: Path, *, fundamentals: bool = True) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE price_bars (symbol TEXT, date TEXT, close REAL, volume INTEGER, "
                 "source TEXT, fetched_at TEXT, PRIMARY KEY (symbol, date))")
    conn.executemany("INSERT INTO price_bars VALUES (?, '2018-06-29', 10, 1000, 't', 't')",
                     [(s,) for s in NAMES + ["SPY"]])
    if fundamentals:
        conn.execute("CREATE TABLE fundamentals_history (symbol TEXT, as_of TEXT, pe_ratio REAL, pb_ratio REAL, "
                     "roe REAL, dividend_yield REAL, market_cap REAL, eps REAL, operating_margin REAL, "
                     "debt_to_equity REAL, raw_json TEXT, report_date TEXT, source TEXT, fetched_at TEXT)")
        rows = []
        for i, s in enumerate(NAMES):
            rng = np.random.default_rng(7 + i)
            for q in pd.date_range("2008-03-31", "2018-03-31", freq="QE"):
                wrote = (q + pd.Timedelta(days=35)).strftime("%Y-%m-%d")
                rows.append((s, wrote, float(rng.uniform(0.5, 6.0)), float(rng.uniform(1e9, 5e10)),
                             float(rng.normal(2, 0.3)), float(rng.uniform(0.1, 2.0)), q.strftime("%Y-%m-%d")))
        conn.executemany("INSERT INTO fundamentals_history (symbol, as_of, pb_ratio, market_cap, eps, "
                         "debt_to_equity, report_date, source, fetched_at) VALUES (?,?,?,?,?,?,?, 'edgar', 't')",
                         rows)
    conn.commit()
    conn.close()
    return path


@pytest.fixture(autouse=True)
def _registry_in_tmp(tmp_path, monkeypatch):
    """Every fit record and registry write of these runs lands under tmp_path."""
    from ml import lgbm_ranker_panel_registry as reg

    monkeypatch.setattr(reg, "default_paths", lambda: (tmp_path / "reg" / "records", tmp_path / "reg" / "registry.yaml"))


@pytest.fixture()
def env(tmp_path):
    exclude = tmp_path / "exclude.txt"
    exclude.write_text("SPY\n", encoding="utf-8")
    return {"tmp": tmp_path, "db": _db(tmp_path / "quant_platform.db"), "exclude": exclude,
            "out": tmp_path / "out"}


def argv(env, *extra, db=None):
    return ["--study", "l2", "--start", "2009-01-01", "--end", "2018-06-29", "--db", str(db or env["db"]),
            "--exclude-file", str(env["exclude"]), "--output-dir", str(env["out"]), *extra]


def run(env, *extra, fetch=None, facts=facts_for, db=None):
    return bt.main(argv(env, *extra, db=db), fetch=fetch or FakeFetch(), harness_cls=FakeHarness,
                   facts_fetch=facts, sector_of=SECTORS, peer_groups_fn=groups)


def frozen(env) -> Path:
    return env["out"] / "lab_studies" / "l2_ml_ranker_backtest.json"


# ---------------------------------------------------------------------------
# Registration in the runner
# ---------------------------------------------------------------------------

def test_l2_is_a_registered_study_with_its_own_data_start_and_coverage_pass():
    assert "l2" in bt.STUDIES and bt.STUDY_FILES["l2"] == "l2_ml_ranker"
    assert bt.DEFAULT_STARTS["l2"] == "2009-01-01" and "l2" in bt.COVERAGE_STUDIES
    assert "l2" not in bt.COVERAGE_ONLY_STUDIES  # its return books are built
    assert bt.L2_FACTS_KIND not in {"edgar_sneqr_facts", "edgar_l8_value_facts"}


# ---------------------------------------------------------------------------
# Coverage pass and the read
# ---------------------------------------------------------------------------

def test_coverage_only_prints_feature_coverage_and_computes_no_label_or_fit(env, capsys, monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("no label or fit in a coverage pass")

    monkeypatch.setattr(lab_ml_ranker, "label_returns", forbidden)
    monkeypatch.setattr(lab_ml_ranker, "fit_model", forbidden)
    code = run(env, "--coverage-only", "--json")
    rep = json.loads(capsys.readouterr().out)
    assert code == 2  # 30 names is short of the 500-name universe
    assert rep["coverage_only"] is True and rep["feature_coverage"] and "primary_read" not in rep
    assert rep["panel"]["rows"] > 0 and not frozen(env).exists()
    assert {r["year"] for r in rep["feature_coverage"]} >= {2010, 2017}


def test_the_frozen_read_carries_d_t_the_ic_gate_and_the_fit_diagnostics(env, capsys):
    code = run(env, "--freeze")
    text = capsys.readouterr().out
    assert code in (0, 2)
    assert "IC gate:" in text and "n_trials = 1" in text and "Primary d_t (gbm - blend)" in text
    rep = json.loads(frozen(env).read_text())
    assert rep["study"] == "l2_ml_ranker" and rep["labels"] == {"treatment": "gbm", "control": "blend"}
    assert rep["comparison_start"] >= "2017-01-01"
    assert set(rep["gate"]) == {"gbm", "blend", "control"}
    assert all(g["gate_basis"] == LAB_GATE_BASIS for g in rep["gate"].values())
    ic = rep["ic_gate"]
    assert isinstance(ic["passes"], bool) and ic["t_bar"] == 3.0 and ic["first_month"] >= "2017-01-01"
    cv = rep["model"]["cv"]
    assert cv["n_trials"] == 1 and cv["pbo"] is None and cv["train_rows_overlapping_test"] == 0
    assert cv["n_splits"] == 15
    fits = rep["model"]["fits"]
    assert fits[0]["retrain_day"] == "2016-12-30" and all(f["max_t1"] <= f["retrain_day"] for f in fits)
    assert rep["params"]["lgbm"]["max_depth"] == 3 and rep["params"]["lgbm"]["min_child_samples"] == 200
    assert "e_t_vs_equal_weight" in rep["guard_inputs"]
    # Amendment of 2026-11-30: the floor, the version, the diagnostics and the registry records.
    import lightgbm

    assert rep["coverage_floor"]["passes"] is True and "Coverage floor" in text
    assert rep["model"]["lightgbm_version"] == lightgbm.__version__ and rep["model"]["seed"] == 42
    assert set(rep["exploratory"]["missing_fundamentals"]) >= {"gbm_missing_bm_mean", "blend_missing_bm_mean"}
    assert all("gbm_missing_bm" in h for h in rep["held_log"])
    regd = rep["model"]["registry"]
    assert len(regd["written"]) == len(fits) and regd["entry_trained_date"] == fits[-1]["retrain_day"]
    records = sorted((env["tmp"] / "reg" / "records").glob("*_read_*.json"))
    assert len(records) == len(fits)
    first = json.loads(records[0].read_text())
    assert first["model_sha256"] == fits[0]["model_sha256"] and first["source"] == "read"
    # A frozen read is never re-run: a second --freeze prints the file.
    assert run(env, "--freeze") == 0
    assert json.loads(frozen(env).read_text()) == rep


# ---------------------------------------------------------------------------
# Fail closed: nothing freezes on a partial fetch or a failed fit
# ---------------------------------------------------------------------------

def test_a_failed_edgar_fetch_refuses_the_read_and_the_coverage_pass(env, capsys):
    def facts(sym):
        if sym == "S03":
            raise RuntimeError("SEC answered 503")
        return facts_for(sym)

    assert run(env, "--freeze", facts=facts) == 1
    assert not frozen(env).exists()
    assert "EDGAR fetch failed" in capsys.readouterr().err
    assert run(env, "--coverage-only", facts=facts) == 1


def test_a_universe_member_without_adjusted_bars_refuses_the_read(env, capsys):
    assert run(env, "--freeze", fetch=FakeFetch(drop_returns={"S04"})) == 1
    assert not frozen(env).exists()
    assert "no dividend-adjusted bars" in capsys.readouterr().err


def test_a_failed_model_fit_refuses_the_read(env, monkeypatch, capsys):
    def boom(*a, **k):
        raise lab_ml_ranker.L2FitError("the model fit raised")

    monkeypatch.setattr(lab_ml_ranker, "fit_model", boom)
    assert run(env, "--freeze") == 1
    assert not frozen(env).exists()
    assert "the model fit raised" in capsys.readouterr().err


def test_an_unreadable_fundamentals_table_refuses_the_read(env, capsys):
    db = _db(env["tmp"] / "nofund.db", fundamentals=False)
    assert run(env, "--freeze", db=db) == 1
    assert not frozen(env).exists()
    assert "no such table: fundamentals_history" in capsys.readouterr().err


def test_a_read_below_the_coverage_floor_refuses_to_freeze(env, capsys):
    gone = set(NAMES[:10])                                 # 20 of 30 names with facts: 67% B/M coverage

    def facts(sym):
        return {} if sym in gone else facts_for(sym)

    assert run(env, "--freeze", facts=facts) == 1
    assert not frozen(env).exists()
    assert "coverage floor not met" in capsys.readouterr().err
    assert not (env["tmp"] / "reg" / "records").exists()   # nothing recorded for a read that did not freeze
    code = run(env, "--coverage-only", "--json", facts=facts)   # the coverage pass still reports it
    rep = json.loads(capsys.readouterr().out)
    assert code == 2 and rep["coverage_floor"]["passes"] is False


def test_a_failed_registry_write_refuses_the_read(env, monkeypatch, capsys):
    from ml import lgbm_ranker_panel_registry as reg

    def boom(*a, **k):
        raise reg.RegistryWriteError("disk full")

    monkeypatch.setattr(reg, "record_fits", boom)
    assert run(env, "--freeze") == 1
    assert not frozen(env).exists()
    assert "disk full" in capsys.readouterr().err


def test_a_dry_run_and_a_coverage_pass_record_no_fit(env):
    assert run(env) in (0, 2)
    assert run(env, "--coverage-only") in (0, 2)
    assert not (env["tmp"] / "reg" / "records").exists() and not frozen(env).exists()


def test_the_strict_edgar_fetcher_tells_a_failure_from_a_definite_empty_answer(monkeypatch):
    from data import edgar_fundamentals as ef

    payload = make_companyfacts(1)
    payload["facts"]["us-gaap"]["Revenues"] = {"units": {"USD": []}}      # trimmed away: L2 never reads it
    monkeypatch.setattr(ef, "_cik_cache", {"AAA": "0000000001"})
    monkeypatch.setattr(ef, "get_cik", lambda s: ef._cik_cache.get(s))
    monkeypatch.setattr(ef, "_http_get", lambda url: json.dumps(payload).encode())
    got = bt.edgar_fetch_l2_facts("AAA")
    assert "StockholdersEquity" in got["facts"]["us-gaap"] and "EntityCommonStockSharesOutstanding" in got["facts"]["dei"]
    assert "Revenues" in got["facts"]["us-gaap"]          # an SNEQR concept is kept (L3's revenue fallback)
    monkeypatch.setattr(ef, "_http_get", lambda url: json.dumps({"facts": {}}).encode())
    assert bt.edgar_fetch_l2_facts("AAA") == {}            # filer with none of L2's concepts: a gap
    assert bt.edgar_fetch_l2_facts("ZZZ") == {}            # the ticker map lists no CIK: a gap

    def http(code):
        def get(url):
            raise urllib.error.HTTPError(url, code, "x", {}, None)
        return get

    monkeypatch.setattr(ef, "_http_get", http(404))
    assert bt.edgar_fetch_l2_facts("AAA") == {}            # SEC has no XBRL facts: a gap
    monkeypatch.setattr(ef, "_http_get", http(503))
    with pytest.raises(urllib.error.HTTPError):
        bt.edgar_fetch_l2_facts("AAA")                     # a failure, never an empty answer
    monkeypatch.setattr(ef, "_cik_cache", {})
    with pytest.raises(RuntimeError, match="ticker map"):
        bt.edgar_fetch_l2_facts("ZZZ")                     # the map itself failed to load


def test_the_ratio_frame_from_a_payload_is_the_fetchers_frame(monkeypatch):
    from data import edgar_fundamentals as ef
    from data import sneqr_quality_facts as sq

    pts = [{"end": "2019-12-31", "start": "2019-01-01", "val": 100.0, "filed": "2020-02-15", "form": "10-K",
            "fy": 2019, "fp": "FY"}]
    inst = [{"end": "2019-12-31", "val": 1000.0, "filed": "2020-02-15", "form": "10-K", "fy": 2019, "fp": "FY"}]
    facts = {"facts": {"us-gaap": {"Assets": {"units": {"USD": inst}},
                                   "GrossProfit": {"units": {"USD": pts}},
                                   "NetIncomeLoss": {"units": {"USD": pts}},
                                   "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": pts}}}}}
    monkeypatch.setattr(ef, "get_cik", lambda s: "0000000001")
    # On main the fetcher reads through the live SNEQR path's trimmed companyfacts
    # cache (data/sneqr_live_quality_facts.py::load_companyfacts), which asks EDGAR
    # through these two calls; the trimmed payload must give the same frame.
    monkeypatch.setattr(ef, "current_filing_marker", lambda cik, max_age, now=None: "m1")
    monkeypatch.setattr(ef, "fetch_companyfacts_status", lambda cik: (facts, False))
    a = sq.fetch_sneqr_quality_facts("AAA")
    b = sq.sneqr_quality_frame(facts)
    pd.testing.assert_frame_equal(a, b)
    assert b.loc[pd.Timestamp("2020-02-15"), "gross_profitability"] == pytest.approx(0.1)


# ---------------------------------------------------------------------------
# The scheduler
# ---------------------------------------------------------------------------

def test_the_scheduler_reads_l2_with_its_own_facts_cache_and_the_from2009_bars(tmp_path):
    assert "l2" in ls.GROUP_ORDER and ls.BARS_FAMILY["l2"] == "from2009"
    s = ls.Scheduler(output_dir=tmp_path / "out", cache_dir=tmp_path / "c", candidates_reader=lambda: ["AAA"],
                     exclude_file=None, dry_run=False)
    (tmp_path / "ex.txt").write_text("SPY\n")
    s.exclude_file = tmp_path / "ex.txt"
    a = s.argv("l2", date(2026, 12, 4), "--freeze")
    # The FMP bar store's one snapshot per family (PR 2b), the one L3 and L8 share.
    assert a[a.index("--bars-cache") + 1].endswith("from2009_bars_snapshot.pkl")
    assert a[a.index("--facts-cache") + 1].endswith("l2_facts_v2_2026-12-04.pkl")
    assert a[a.index("--study") + 1] == "l2"


def test_l2s_sector_map_adds_labels_only_for_names_the_shared_map_lacks(tmp_path, monkeypatch):
    supplement = tmp_path / "supplement.csv"
    supplement.write_text("symbol,sector\nAAA,Energy\nBBB,Utilities\nCCC, \n")
    monkeypatch.setattr(bt, "L2_SECTOR_SUPPLEMENT_CSV", supplement)
    monkeypatch.setattr(bt, "default_sector_map", lambda: {"AAA": "Tech"})
    assert bt.l2_sector_map() == {"AAA": "Tech", "BBB": "Utilities"}   # the shared label wins
    monkeypatch.setattr(bt, "L2_SECTOR_SUPPLEMENT_CSV", tmp_path / "missing.csv")
    assert bt.l2_sector_map() == {"AAA": "Tech"}                       # unreadable: adds nothing
    monkeypatch.setattr(bt, "L2_SECTOR_SUPPLEMENT_CSV", supplement)
    monkeypatch.setattr(bt, "default_sector_map", lambda: {})
    assert bt.l2_sector_map() == {}                                    # no shared map: still refuses


def test_the_committed_l2_supplement_ships_adds_only_missing_names_and_uses_known_sectors():
    """The real file, not a stand-in: ``*.csv`` is git-ignored, so a missing exception would
    leave L2 without it on every other machine."""
    import csv

    with open(bt.L2_SECTOR_SUPPLEMENT_CSV, newline="") as fh:
        rows = list(csv.DictReader(fh))
    shared = bt.default_sector_map()
    names = [r["symbol"] for r in rows]
    assert len(names) == len(set(names)) == 246
    assert {r["sector"] for r in rows} <= set(shared.values())
    assert bt.l2_sector_map() == {**{r["symbol"]: r["sector"] for r in rows}, **shared}
