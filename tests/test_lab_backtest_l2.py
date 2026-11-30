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


def facts_for(sym: str) -> pd.DataFrame:
    rng = np.random.default_rng(sum(map(ord, sym)))
    filed = pd.date_range("2008-03-31", "2018-06-29", freq="QE") + pd.Timedelta(days=40)
    return pd.DataFrame({"accrual_ratio": rng.normal(0, 0.05, len(filed)),
                         "gross_profitability": rng.normal(0.3, 0.1, len(filed))}, index=filed)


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


def test_the_strict_edgar_fetcher_tells_a_failure_from_a_definite_empty_answer(monkeypatch):
    from data import edgar_fundamentals as ef

    payload = {"facts": {}}
    monkeypatch.setattr(ef, "_cik_cache", {"AAA": "0000000001"})
    monkeypatch.setattr(ef, "get_cik", lambda s: ef._cik_cache.get(s))
    monkeypatch.setattr(ef, "_http_get", lambda url: json.dumps(payload).encode())
    assert bt.edgar_fetch_l2_facts("AAA").empty            # filer with no SNEQR concept: a gap
    assert bt.edgar_fetch_l2_facts("ZZZ").empty            # the ticker map lists no CIK: a gap

    def http(code):
        def get(url):
            raise urllib.error.HTTPError(url, code, "x", {}, None)
        return get

    monkeypatch.setattr(ef, "_http_get", http(404))
    assert bt.edgar_fetch_l2_facts("AAA").empty            # SEC has no XBRL facts: a gap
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
    monkeypatch.setattr(ef, "fetch_companyfacts", lambda cik: facts)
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
    assert a[a.index("--bars-cache") + 1].endswith("from2009_bars_2026-12-04.pkl")
    assert a[a.index("--facts-cache") + 1].endswith("l2_facts_2026-12-04.pkl")
    assert a[a.index("--study") + 1] == "l2"
