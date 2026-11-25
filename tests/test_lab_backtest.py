"""Tests for scripts/lab_backtest.py (paper lab phase 1 runner).

No network: bars come from a fake fetcher, the harness is a fake class, and
the database is a temporary SQLite file the runner opens read-only.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts import lab_backtest as bt


N_NAMES = 30


def _make_db(path: Path, symbols, vix_days) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE price_bars (symbol TEXT, date TEXT, close REAL, volume INTEGER, "
                 "source TEXT, fetched_at TEXT, PRIMARY KEY (symbol, date))")
    conn.execute("CREATE TABLE macro_history (series_id TEXT, date TEXT, value REAL, source TEXT, "
                 "fetched_at TEXT, PRIMARY KEY (series_id, date))")
    conn.executemany("INSERT INTO price_bars VALUES (?, '2026-11-20', 10, 1000, 't', 't')",
                     [(s,) for s in symbols])
    conn.executemany("INSERT INTO macro_history VALUES ('VIXCLS', ?, ?, 'fred', 't')",
                     [(d.strftime("%Y-%m-%d"), 20.0 + 15.0 * (i % 50 == 0)) for i, d in enumerate(vix_days)])
    conn.commit()
    conn.close()
    return path


class FakeFetch:
    """Synthetic bars for whatever is asked; records the calls."""

    def __init__(self, start="2015-01-02", periods=900, seed=0):
        self.calls = []
        self.cal = pd.bdate_range(start, periods=periods)
        self.seed = seed

    def __call__(self, tickers, start, end, variant):
        self.calls.append((tuple(tickers), variant))
        out = {}
        for i, t in enumerate(sorted(tickers)):
            rng = np.random.default_rng(self.seed + i)
            close = 20 * np.exp(np.cumsum(rng.normal(0.0004 * (i % 5), 0.015, len(self.cal))))
            vol = rng.integers(100_000, 5_000_000, len(self.cal)).astype(float)
            out[t] = pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close, "Volume": vol},
                                  index=self.cal)
        return out


class FakeReport:
    def __init__(self, name):
        self.name = name

    def to_summary_dict(self):
        return {"strategy_id": self.name, "deployable": True, "sharpe": 0.9, "pbo": 0.2,
                "dsr": 0.97, "max_drawdown": 0.18, "report_date": "2026-11-25"}


class FakeHarness:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        FakeHarness.instances.append(self)

    def run(self, start_date, end_date, X, y, strategy_name, **_):
        self.run_args = dict(start_date=start_date, end_date=end_date, X=X, y=y, name=strategy_name)
        trials = self.kwargs["strategy_fn"](X.iloc[:10], y.iloc[:10], X.iloc[10:], y.iloc[10:])
        self.trials = trials
        return FakeReport(strategy_name)


@pytest.fixture()
def env(tmp_path):
    symbols = [f"S{i:02d}" for i in range(N_NAMES)] + ["SPY", "QQQ"]
    fetch = FakeFetch()
    db = _make_db(tmp_path / "quant_platform.db", symbols, fetch.cal)
    exclude = tmp_path / "exclude.txt"
    exclude.write_text("SPY\nQQQ  # an ETF\n", encoding="utf-8")
    FakeHarness.instances = []
    return {"tmp": tmp_path, "db": db, "fetch": fetch, "exclude": exclude, "out": tmp_path / "out"}


def _argv(env, *extra):
    return ["--study", "l1", "--start", "2015-01-01", "--end", "2018-06-30", "--db", str(env["db"]),
            "--exclude-file", str(env["exclude"]), "--output-dir", str(env["out"]), "--n-draws", "300", *extra]


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_dry_run_prints_the_read_writes_nothing_and_leaves_the_db_alone(env, capsys):
    before = _sha(env["db"])
    code = bt.main(_argv(env), fetch=env["fetch"], harness_cls=FakeHarness)
    out = capsys.readouterr().out
    assert "Primary d_t (managed - raw)" in out
    assert "Gate managed: PASS on DSR, Sharpe and max drawdown" in out
    assert "PBO not measurable with one configuration" in out
    assert "Bars: " in out  # the read says which days its bars cover
    assert code == 2  # 30 names is short of the 500-name universe
    assert _sha(env["db"]) == before
    assert not (env["out"] / "lab_studies" / "l1_momentum_backtest.json").exists()


def test_candidates_drop_excluded_etfs_but_keep_spy_as_calendar(env):
    bt.main(_argv(env, "--no-gate"), fetch=env["fetch"])
    tickers, variant = env["fetch"].calls[0]
    assert "QQQ" not in tickers and "SPY" in tickers and len(tickers) == N_NAMES + 1
    assert {c[1] for c in env["fetch"].calls} == {bt.RETURNS_VARIANT, bt.UNIVERSE_VARIANT}


def test_gate_runs_each_arm_net_of_costs_without_touching_history(env):
    bt.main(_argv(env), fetch=env["fetch"], harness_cls=FakeHarness)
    names = sorted(h.run_args["name"] for h in FakeHarness.instances)
    assert names == ["lab_l1_control", "lab_l1_managed", "lab_l1_raw"]
    for h in FakeHarness.instances:
        assert h.kwargs["record_to_history_db"] is False
        assert Path(h.kwargs["reports_dir"]) == env["out"] / "lab_studies" / "harness"
        assert all(t["turnover"] == 0.0 for t in h.trials)  # already net of per-trade costs
        assert h.kwargs["universe_fn"](None)  # the names the arm held


def test_gate_failure_is_a_result_not_a_crash(env, capsys):
    class Broken(FakeHarness):
        def run(self, **_):
            raise RuntimeError("boom")

    code = bt.main(_argv(env), fetch=env["fetch"], harness_cls=Broken)
    out = capsys.readouterr().out
    assert "Gate raw: did not run (boom)" in out
    assert code == 2


def test_freeze_writes_once_then_prints_the_frozen_read(env, capsys):
    argv = [a for a in _argv(env, "--no-gate", "--freeze") if a not in ("--n-draws", "300")]
    assert bt.main(argv, fetch=env["fetch"]) == 2
    path = env["out"] / "lab_studies" / "l1_momentum_backtest.json"
    frozen = json.loads(path.read_text())
    assert frozen["study"] == "l1_momentum"
    assert frozen["primary_read"]["d_t"]["n_draws"] == 10_000
    assert frozen["data"]["candidates_source"] == "price_bars"
    first = path.read_text()
    capsys.readouterr()

    class Exploding:
        def __call__(self, *a, **k):
            raise AssertionError("a frozen read must not refetch or recompute")

    assert bt.main(argv, fetch=Exploding()) == 0
    assert path.read_text() == first
    assert "already frozen" in capsys.readouterr().err


def test_freeze_refuses_a_non_registered_draw_count(env, capsys):
    assert bt.main(_argv(env, "--freeze"), fetch=env["fetch"]) == 1
    assert "10,000 draws" in capsys.readouterr().err


def test_bars_cache_is_reused(env):
    cache = env["tmp"] / "bars.pkl"
    bt.main(_argv(env, "--no-gate", "--bars-cache", str(cache)), fetch=env["fetch"])
    assert cache.exists()

    def refuse(*a, **k):
        raise AssertionError("should have used the cache")

    assert bt.main(_argv(env, "--no-gate", "--bars-cache", str(cache)), fetch=refuse) == 2


def test_missing_db_and_bad_dates(env, capsys):
    assert bt.main(["--study", "l1", "--db", str(env["tmp"] / "nope.db"), "--no-gate"], fetch=env["fetch"]) == 1
    assert not (env["tmp"] / "nope.db").exists()
    assert bt.main(["--study", "l1", "--start", "2020-01-01", "--end", "2019-01-01"]) == 1
    with pytest.raises(SystemExit):
        bt.main(["--study", "l9"])


def test_read_vix_and_candidates_file(env):
    conn = sqlite3.connect(f"file:{env['db']}?mode=ro", uri=True)
    vix = bt.read_vix(conn)
    assert len(vix) == len(env["fetch"].cal) and vix.max() == 35.0
    conn.close()
    empty = sqlite3.connect(":memory:")
    assert bt.read_vix(empty).empty  # no table: empty, never invented
    f = env["tmp"] / "c.txt"
    f.write_text("aapl\n# comment\nmsft # note\n\n", encoding="utf-8")
    assert bt.read_candidates_file(f) == ["AAPL", "MSFT"]


def test_run_l1_report_shape_and_json(env):
    from execution.cost_model import TieredCostModel
    from scripts.build_lab_universe import UniverseRule

    syms = [f"S{i:02d}" for i in range(N_NAMES)] + ["SPY"]
    bars = env["fetch"](syms, "", "", "x")
    data = {"adj_close": bt.wide(bars, "Close"), "raw_close": bt.wide(bars, "Close"),
            "raw_volume": bt.wide(bars, "Volume"), "requested": len(syms),
            "fetched_returns": len(syms), "fetched_universe": len(syms)}
    rep = bt.run_l1(data, pd.Series(dtype=float), {"SPY"}, None, TieredCostModel(),
                    n_draws=300, rule=UniverseRule(size=20))
    assert rep["universe"]["short_rebalances"] == 0 and rep["universe"]["min_size"] == 20
    assert rep["primary_read"]["d_t"]["n"] > 0
    assert rep["subperiod_2015"]["d_t"]["start"] == rep["primary_read"]["d_t"]["start"]  # data starts 2015
    assert set(rep["arms"]) == {"raw", "managed", "control", "band_only"}
    assert rep["exploratory"]["vix_unknown_months"] > 0  # no VIX given: counted, never guessed
    json.dumps(bt._jsonable(rep))  # serializable


def test_run_l1_needs_spy():
    data = {"adj_close": pd.DataFrame({"A": [1.0]}), "raw_close": pd.DataFrame(), "raw_volume": pd.DataFrame()}
    with pytest.raises(RuntimeError, match="SPY"):
        bt.run_l1(data, pd.Series(dtype=float), set(), None, object())


# --- code review fixes ------------------------------------------------------

def _l1_data_with_spy(env, raw_spy, adj_spy):
    syms = [f"S{i:02d}" for i in range(N_NAMES)]
    bars = env["fetch"](syms, "", "", "x")
    adj = bt.wide(bars, "Close")
    raw = adj.copy()
    adj["SPY"] = adj_spy
    raw["SPY"] = raw_spy
    vol = bt.wide(bars, "Volume")
    vol["SPY"] = 1e6
    return {"adj_close": adj, "raw_close": raw, "raw_volume": vol, "requested": len(syms) + 1,
            "fetched_returns": len(syms) + 1, "fetched_universe": len(syms) + 1}


def test_crash_filter_reads_spys_price_level_not_its_total_return(env):
    from execution.cost_model import TieredCostModel
    from scripts.build_lab_universe import UniverseRule

    cal = env["fetch"].cal
    t = np.arange(len(cal)) / 252.0
    price = pd.Series(100.0 * np.exp(-0.01 * t), index=cal)  # price drifts down 1% a year
    total = price * np.exp(0.02 * t)  # but with 2% dividends the total return is up
    vix = pd.Series(30.0, index=cal)
    data = _l1_data_with_spy(env, price, total)
    rep = bt.run_l1(data, vix, {"SPY"}, None, TieredCostModel(), n_draws=100, rule=UniverseRule(size=20))
    known = [e for e in rep["exposure_log"] if e["exposure"] is not None]
    assert known and rep["exploratory"]["crash_filter_months"] == len(known)


def test_arm_summaries_cover_the_comparison_window(env):
    from execution.cost_model import TieredCostModel
    from scripts.build_lab_universe import UniverseRule

    syms = [f"S{i:02d}" for i in range(N_NAMES)] + ["SPY"]
    bars = env["fetch"](syms, "", "", "x")
    data = {"adj_close": bt.wide(bars, "Close"), "raw_close": bt.wide(bars, "Close"),
            "raw_volume": bt.wide(bars, "Volume"), "requested": len(syms),
            "fetched_returns": len(syms), "fetched_universe": len(syms)}
    rep = bt.run_l1(data, pd.Series(dtype=float), {"SPY"}, None, TieredCostModel(),
                    n_draws=100, rule=UniverseRule(size=20))
    t0 = rep["comparison_start"]
    assert {a["start"] for a in rep["arms"].values()} == {t0}


def test_gate_reports_pbo_as_not_measurable(env):
    from validation import lab_books

    class NoCost:
        def calculate_cost(self, *a, **k):
            return {"total_bps": 0.0}

    cal = pd.bdate_range("2020-01-01", periods=300)
    close = pd.DataFrame({"A": 100 * np.exp(np.linspace(0, 0.3, 300))}, index=cal)
    book = lab_books.simulate_book("x", close, {cal[1]: {"A": 1.0}}, NoCost())
    report = bt.gate_book(book, None, "l1", env["tmp"] / "rep", harness_cls=FakeHarness, cost_model=NoCost())
    # One configuration per arm: the harness's PBO (0.2 from the fake) is kept
    # for the record but never reported as a pass.
    assert report["pbo"] is None and report["harness_pbo"] == 0.2 and report["n_trials"] == 1
    assert "not measurable" in report["pbo_note"]
    assert report["gate_basis"] == "DSR, Sharpe and max drawdown; PBO not measurable"


def test_bars_cache_without_end_is_reused_on_a_later_day(env):
    cache = env["tmp"] / "bars.pkl"
    syms = ["S00", "S01", "SPY"]
    first = bt.load_bars(syms, "2015-01-01", "2026-11-25", env["fetch"], cache, match_end=False)
    assert first["end"] == "2026-11-25"

    def refuse(*a, **k):
        raise AssertionError("should have used the cache")

    again = bt.load_bars(syms, "2015-01-01", "2026-11-26", refuse, cache, match_end=False)
    assert again["end"] == "2026-11-25"
    pd.testing.assert_frame_equal(again["adj_close"], first["adj_close"])
    with pytest.raises(AssertionError, match="cache"):
        bt.load_bars(syms, "2015-01-01", "2026-11-26", refuse, cache)  # an explicit --end must match


def test_bars_cache_for_an_explicit_end_is_not_reused_without_end(env):
    cache = env["tmp"] / "bars.pkl"
    syms = ["S00", "S01", "SPY"]
    bt.load_bars(syms, "2015-01-01", "2020-06-30", env["fetch"], cache)  # an old window, asked for on purpose
    calls = []

    def fetch(*a, **k):
        calls.append(a)
        return env["fetch"](*a, **k)

    later = bt.load_bars(syms, "2015-01-01", "2026-11-26", fetch, cache, match_end=False)
    assert calls and later["end"] == "2026-11-26"
