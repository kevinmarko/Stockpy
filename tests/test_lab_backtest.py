"""Tests for scripts/lab_backtest.py (paper lab phase 1 runner).

No network: bars come from a fake fetcher, the harness is a fake class, and
the database is a temporary SQLite file the runner opens read-only.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date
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
    # main() hands SPY's returns to the gate, so the relative drawdown leg is measured.
    assert "vs SPY" in out and "relative leg not measured" not in out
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


def test_freeze_never_overwrites_a_read_frozen_while_it_was_writing(tmp_path, monkeypatch):
    """lr033: another run freezes the read between this run's check and its
    write. The old exists-check then ``os.replace`` over a fixed temp name wrote
    over it; ``lab_files.write_once`` (link, which fails if the file exists)
    keeps the first and reports "already frozen"."""
    path = tmp_path / "lab_studies" / "l1_momentum_backtest.json"
    real = bt._jsonable

    def racing(obj):
        # The competitor finishes while this run serializes its report.
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{"study": "l1_momentum", "winner": "the other run"}')
        return real(obj)

    monkeypatch.setattr(bt, "_jsonable", racing)
    with pytest.raises(FileExistsError):
        bt.freeze({"study": "l1_momentum", "winner": "this run"}, path)
    assert json.loads(path.read_text())["winner"] == "the other run"
    assert [p.name for p in path.parent.iterdir()] == [path.name]  # no temp file left behind


def test_main_discards_its_result_when_another_run_froze_first(env, capsys, monkeypatch):
    argv = [a for a in _argv(env, "--no-gate", "--freeze") if a not in ("--n-draws", "300")]
    path = env["out"] / "lab_studies" / "l1_momentum_backtest.json"

    def other_run_wins(report, p):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"study": "l1_momentum", "winner": "the other run"}')
        raise FileExistsError(str(p))

    monkeypatch.setattr(bt, "freeze", other_run_wins)
    assert bt.main(argv, fetch=env["fetch"]) == 0
    assert json.loads(path.read_text())["winner"] == "the other run"
    assert "frozen by another run" in capsys.readouterr().err


def test_freeze_refuses_a_non_registered_draw_count(env, capsys):
    assert bt.main(_argv(env, "--freeze"), fetch=env["fetch"]) == 1
    assert "10,000 draws" in capsys.readouterr().err


def test_bars_cache_is_reused(env):
    cache = env["tmp"] / "bars.pkl"
    # Bars through 2018-06-29, the last session on or before --end 2018-06-30.
    reaching = FakeFetch(periods=911)
    bt.main(_argv(env, "--no-gate", "--bars-cache", str(cache)), fetch=reaching)
    assert cache.exists()

    def refuse(*a, **k):
        raise AssertionError("should have used the cache")

    assert bt.main(_argv(env, "--no-gate", "--bars-cache", str(cache)), fetch=refuse) == 2


def test_bars_that_stop_short_of_the_end_are_never_cached_under_it(env, tmp_path):
    """lr030: a cache is named for its end date, so bars that stop before that
    end's last session (a vendor lag, a forming bar) are never written there,
    and an old cache that does not reach its end is not served."""
    cache = tmp_path / "short.pkl"
    short = FakeFetch()  # ends 2018-06-14, two weeks short of --end 2018-06-30
    data = bt.load_bars(["AAA", "SPY"], "2015-01-01", "2018-06-30", short, cache, match_end=True)
    assert pd.Timestamp(data["adj_close"].index.max()).date() == date(2018, 6, 14)
    assert not cache.exists()
    # A cache written before the fix, under the same key, is refetched, not served.
    key = {"symbols": ["AAA", "SPY"], "start": "2015-01-01", "end": "2018-06-30",
           "variants": [bt.RETURNS_VARIANT, bt.UNIVERSE_VARIANT]}
    pd.to_pickle({"key": key, "data": data, "end_defaulted": False}, cache)
    calls_before = len(short.calls)
    bt.load_bars(["AAA", "SPY"], "2015-01-01", "2018-06-30", short, cache, match_end=True)
    assert len(short.calls) == calls_before + 2  # both variants fetched again
    # Bars that reach the end's last session are cached as before.
    full = tmp_path / "full.pkl"
    bt.load_bars(["AAA", "SPY"], "2015-01-01", "2018-06-30", FakeFetch(periods=911), full, match_end=True)
    assert full.exists()


def test_missing_db_and_bad_dates(env, capsys):
    assert bt.main(["--study", "l1", "--db", str(env["tmp"] / "nope.db"), "--no-gate"], fetch=env["fetch"]) == 1
    assert not (env["tmp"] / "nope.db").exists()
    assert bt.main(["--study", "l1", "--start", "2020-01-01", "--end", "2019-01-01"]) == 1
    with pytest.raises(SystemExit):
        bt.main(["--study", "l99"])  # not a study (l9 is the lottery)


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


# ---------------------------------------------------------------------------
# Study L3
# ---------------------------------------------------------------------------

def _groups(sector_of):
    by = {}
    for t, s in sector_of.items():
        if s:
            by.setdefault(s, []).append(t)
    return {s: m for s, m in by.items() if len(m) >= 5}


class FakeFacts:
    """Quarterly EDGAR ratio rows for any symbol; records the calls."""

    def __init__(self, cal):
        self.calls = []
        self.cal = cal

    def __call__(self, sym):
        self.calls.append(sym)
        filed = pd.date_range(self.cal[0], self.cal[-1], freq="QE") + pd.Timedelta(days=40)
        rng = np.random.default_rng(sum(map(ord, sym)))
        return pd.DataFrame({"accrual_ratio": rng.normal(0, 0.05, len(filed)),
                             "gross_profitability": rng.normal(0.3, 0.1, len(filed))}, index=filed)


def _add_fundamentals(db: Path, symbols, cal):
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE fundamentals_history (symbol TEXT, as_of TEXT, pe_ratio REAL, pb_ratio REAL, "
                 "roe REAL, dividend_yield REAL, market_cap REAL, eps REAL, operating_margin REAL, "
                 "debt_to_equity REAL, raw_json TEXT, report_date TEXT, source TEXT, fetched_at TEXT, "
                 "PRIMARY KEY (symbol, as_of))")
    rows = []
    for i, s in enumerate(symbols):
        for j, q in enumerate(pd.date_range(cal[0], cal[-1], freq="QE")):
            rep = (q + pd.Timedelta(days=35)).strftime("%Y-%m-%d")
            rows.append((s, rep + "T12:00:00", 1.0 + 0.1 * ((i + j) % 4), 0.5 + 0.05 * i, 1e9 * (i + 1), rep))
        rows.append((s, "2016-01-05T00:00:00", 9.9, 9.9, 9.9, None))  # no report date: never used
    conn.executemany("INSERT INTO fundamentals_history (symbol, as_of, eps, debt_to_equity, market_cap, "
                     "report_date, source, fetched_at) VALUES (?, ?, ?, ?, ?, ?, 'edgar', 't')", rows)
    conn.commit()
    conn.close()


@pytest.fixture()
def env3(env):
    names = [f"S{i:02d}" for i in range(N_NAMES)]
    _add_fundamentals(env["db"], names, env["fetch"].cal)
    env["facts"] = FakeFacts(env["fetch"].cal)
    env["sectors"] = {n: f"sec{i % 3}" for i, n in enumerate(names)}
    return env


def _argv3(env, *extra):
    return ["--study", "l3", "--end", "2018-06-30", "--db", str(env["db"]),
            "--exclude-file", str(env["exclude"]), "--output-dir", str(env["out"]), "--n-draws", "300", *extra]


def _main3(env, argv, **kw):
    kw.setdefault("fetch", env["fetch"])
    kw.setdefault("facts_fetch", env["facts"])
    return bt.main(argv, sector_of=env["sectors"], peer_groups_fn=_groups, **kw)


def test_l3_coverage_only_prints_coverage_and_no_returns(env3, capsys):
    before = _sha(env3["db"])
    code = _main3(env3, _argv3(env3, "--coverage-only"), harness_cls=FakeHarness)
    out = capsys.readouterr().out
    assert "input coverage by year (no returns computed)" in out
    assert "Primary" not in out and "Gate" not in out
    assert not FakeHarness.instances
    assert code == 2  # 30 names is short of 500
    assert _sha(env3["db"]) == before
    assert set(env3["facts"].calls) <= {f"S{i:02d}" for i in range(N_NAMES)}  # members only, never SPY
    assert env3["fetch"].calls[0][0] and all(c[0] for c in env3["fetch"].calls)


def test_l3_read_and_gate(env3, capsys):
    code = _main3(env3, _argv3(env3, "--json"), harness_cls=FakeHarness)
    rep = json.loads(capsys.readouterr().out)
    assert code == 2
    assert rep["study"] == "l3_quality" and rep["labels"] == {"treatment": "quality", "control": "multifactor"}
    assert rep["data"]["start"] == "2009-01-01"
    assert rep["primary_read"]["d_t"]["n"] > 0
    assert set(rep["gate"]) == {"quality", "multifactor", "control"}
    assert rep["l3_inputs"]["fundamentals_symbols"] == N_NAMES
    cov = rep["coverage_by_year"]
    assert cov and all(0.0 <= r["leverage"] <= 1.0 for r in cov)
    assert cov[-1]["earnings_vol"] > 0
    assert rep["primary_read"]["d_t"]["start"] >= "2010-01-01"


def test_l3_text_read_names_its_arms(env3, capsys):
    _main3(env3, _argv3(env3, "--no-gate"))
    out = capsys.readouterr().out
    assert "Primary d_t (quality - multifactor)" in out
    assert "Sharpe multifactor" in out


def test_l3_facts_cache_is_reused(env3):
    cache = env3["tmp"] / "facts.pkl"
    _main3(env3, _argv3(env3, "--no-gate", "--coverage-only", "--facts-cache", str(cache)))
    assert cache.exists() and env3["facts"].calls

    def refuse(sym):
        raise AssertionError("should have used the facts cache")

    assert _main3(env3, _argv3(env3, "--no-gate", "--coverage-only", "--facts-cache", str(cache)),
                  facts_fetch=refuse) == 2


def test_coverage_only_rules(env3, capsys):
    assert _main3(env3, _argv(env3, "--coverage-only")) == 1
    assert _main3(env3, _argv3(env3, "--coverage-only", "--freeze")) == 1


def test_read_fundamentals_is_point_in_time_ready(env3):
    conn = sqlite3.connect(f"file:{env3['db']}?mode=ro", uri=True)
    got = bt.read_fundamentals(conn, ["S00", "S01", "NOPE"])
    assert set(got) == {"S00", "S01"}
    f = got["S00"]
    assert list(f.columns) == ["report_date", "as_of_day", "eps", "debt_to_equity", "market_cap"]
    assert f["report_date"].notna().all() and 9.9 not in set(f["eps"])
    conn.close()
    assert bt.read_fundamentals(sqlite3.connect(":memory:"), ["S00"]) == {}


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
    assert report["gate_basis"] == bt.LAB_GATE_BASIS
    assert "within 15 points of SPY's" in bt.LAB_GATE_BASIS


# --- relative drawdown leg (lab_README.md dated note, 2026-11-27) ----------------

def _crash_path(depth: float, n: int = 400) -> pd.Series:
    """Daily returns: flat, a straight fall of ``depth`` over 60 days, then a slow recovery."""
    idx = pd.bdate_range("2007-01-01", periods=n)
    r = np.full(n, 0.0004)
    r[100:160] = (1.0 - depth) ** (1 / 60) - 1.0
    return pd.Series(r, index=idx)


def _summary(**kw):
    base = {"deployable": False, "dsr": 0.97, "sharpe": 0.8, "max_drawdown": 0.45,
            "stress_gate_passed": True, "universe_coverage_ok": True}
    base.update(kw)
    return base


def test_arm_deeper_than_30pct_passes_within_15_points_of_spy():
    spy = _crash_path(0.55)
    arm = _crash_path(0.60)  # 5 points deeper than SPY
    v = bt.lab_gate_verdict(_summary(max_drawdown=0.60), arm, spy)
    assert v["drawdown_absolute_pass"] is False and v["drawdown_relative_pass"] is True
    assert v["deployable"] is True
    assert v["benchmark_drawdown"] == pytest.approx(-0.55, abs=1e-6)
    assert v["drawdown_window"] == pytest.approx(-0.60, abs=1e-6)


def test_arm_more_than_15_points_deeper_than_spy_fails():
    v = bt.lab_gate_verdict(_summary(max_drawdown=0.75), _crash_path(0.75), _crash_path(0.55))
    assert v["drawdown_relative_pass"] is False and v["deployable"] is False


def test_absolute_leg_still_passes_without_a_benchmark():
    v = bt.lab_gate_verdict(_summary(max_drawdown=0.18), _crash_path(0.18), None)
    assert v["drawdown_relative_pass"] is None and "only the absolute leg" in v["drawdown_relative_reason"]
    assert v["deployable"] is True


@pytest.mark.parametrize("bench", [None, "short"])
def test_missing_or_short_benchmark_fails_closed(bench):
    arm = _crash_path(0.45)
    b = None if bench is None else _crash_path(0.55).iloc[:10]
    v = bt.lab_gate_verdict(_summary(), arm, b)
    assert v["drawdown_relative_pass"] is None and v["deployable"] is False


@pytest.mark.parametrize("kw", [{"dsr": 0.90}, {"sharpe": 0.4}, {"sharpe": None},
                                {"stress_gate_passed": False}, {"universe_coverage_ok": False}])
def test_other_legs_still_fail_the_arm(kw):
    v = bt.lab_gate_verdict(_summary(**kw), _crash_path(0.50), _crash_path(0.55))
    assert v["drawdown_relative_pass"] is True and v["deployable"] is False


def test_relative_leg_never_fails_an_arm_the_absolute_leg_passes():
    # Shallow absolute drawdown, but deeper than a calm SPY by more than 15 points.
    v = bt.lab_gate_verdict(_summary(max_drawdown=0.25), _crash_path(0.25), _crash_path(0.05))
    assert v["drawdown_relative_pass"] is False and v["deployable"] is True


# --- boundary of every gate leg (lr038, review 2026-11-30) ---------------------
# Rule 4: DSR > 0.95, net Sharpe > 0.5 and max drawdown < 30% are strict; the
# relative leg passes at "no more than 15 points deeper" than SPY.

def _fixed_drawdowns(monkeypatch, arm_dd, bench_dd):
    """lab_stats.max_drawdown answers ``arm_dd`` for the arm and ``bench_dd``
    for SPY, so the relative leg is tested at its exact boundary."""
    arm, spy = _crash_path(0.40), _crash_path(0.20)  # told apart by their day-110 return

    def fake(series):
        return bench_dd if float(series.iloc[110]) == float(spy.iloc[110]) else arm_dd

    monkeypatch.setattr(bt.lab_stats, "max_drawdown", fake)
    return arm, spy


@pytest.mark.parametrize("dsr, ok", [(0.95, False), (0.9500001, True)])
def test_dsr_boundary_is_strict(dsr, ok):
    v = bt.lab_gate_verdict(_summary(dsr=dsr, max_drawdown=0.20), _crash_path(0.20), None)
    assert v["dsr_pass"] is ok and v["deployable"] is ok


@pytest.mark.parametrize("sharpe, ok", [(0.5, False), (0.5000001, True)])
def test_net_sharpe_boundary_is_strict(sharpe, ok):
    v = bt.lab_gate_verdict(_summary(sharpe=sharpe, max_drawdown=0.20), _crash_path(0.20), None)
    assert v["sharpe_pass"] is ok and v["deployable"] is ok


@pytest.mark.parametrize("dd, ok", [(0.30, False), (0.2999999, True)])
def test_absolute_drawdown_boundary_is_strict(dd, ok):
    v = bt.lab_gate_verdict(_summary(max_drawdown=dd), _crash_path(dd), None)
    assert v["drawdown_absolute_pass"] is ok and v["deployable"] is ok


@pytest.mark.parametrize("bench_dd", [-0.18, -0.20, -0.07, -0.33])
def test_exactly_15_points_deeper_than_spy_passes(monkeypatch, bench_dd):
    # -0.18 - 0.15 is -0.32999999999999996 in floats: without the rounding guard
    # an arm exactly 15 points deeper failed (lr038).
    arm, spy = _fixed_drawdowns(monkeypatch, round(bench_dd - 0.15, 10), bench_dd)
    v = bt.lab_gate_verdict(_summary(max_drawdown=0.45), arm, spy)
    assert v["drawdown_relative_pass"] is True and v["deployable"] is True


@pytest.mark.parametrize("bench_dd", [-0.18, -0.20, -0.07, -0.33])
def test_15_01_points_deeper_than_spy_fails(monkeypatch, bench_dd):
    arm, spy = _fixed_drawdowns(monkeypatch, round(bench_dd - 0.1501, 10), bench_dd)
    v = bt.lab_gate_verdict(_summary(max_drawdown=0.45), arm, spy)
    assert v["drawdown_relative_pass"] is False and v["deployable"] is False


def test_gate_book_records_harness_verdict_and_relative_leg(env):
    from validation import lab_books

    class NoCost:
        def calculate_cost(self, *a, **k):
            return {"total_bps": 0.0}

    cal = pd.bdate_range("2020-01-01", periods=300)
    close = pd.DataFrame({"A": 100 * np.exp(np.linspace(0, 0.3, 300))}, index=cal)
    book = lab_books.simulate_book("x", close, {cal[1]: {"A": 1.0}}, NoCost())
    spy = pd.Series(0.0005, index=cal)
    report = bt.gate_book(book, None, "l1", env["tmp"] / "rep", harness_cls=FakeHarness,
                          cost_model=NoCost(), benchmark=spy)
    assert report["harness_deployable"] is True and report["deployable"] is True
    assert report["drawdown_relative_pass"] is True and report["benchmark"] == "SPY"
    json.dumps(report, allow_nan=False)


def test_lottery_gate_basis_matches_the_runner():
    from validation import lab_lottery, lab_stats

    assert bt.LAB_GATE_BASIS is lab_stats.LAB_GATE_BASIS
    assert "lab_stats.LAB_GATE_BASIS" in __import__("inspect").getsource(lab_lottery.lottery_distribution)


# ---------------------------------------------------------------------------
# FMP bulk admission (data/fmp_usage.py, FMP plan PR 2a)
# ---------------------------------------------------------------------------
@pytest.fixture()
def metered(monkeypatch):
    """Meter on against the per-test ledger root, a Saturday-evening clock."""
    from datetime import datetime

    from data import fmp_usage
    from settings import settings

    now = datetime.fromisoformat("2026-12-05T21:00:00-05:00").timestamp()
    monkeypatch.setattr(settings, "FMP_USAGE_METER_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_PLAN_BOOST_MB", 0)
    monkeypatch.setattr(settings, "FMP_PLAN_BOOST_UNTIL", None)
    monkeypatch.setattr(fmp_usage, "_clock", lambda: now)
    monkeypatch.setattr(fmp_usage, "_maybe_housekeep", lambda: None)
    return now


def _anchor_now(now):
    import contextlib
    from datetime import datetime, timezone

    from data import fmp_usage

    with contextlib.closing(fmp_usage._connect()) as c:
        c.execute("UPDATE meta SET value = ? WHERE key = 'ledger_started'", (repr(now - 10 * 86400),))
    fmp_usage.record_anchor(0, datetime.fromtimestamp(now, timezone.utc).isoformat())


def test_refused_bar_job_exits_75_before_any_fetch_and_writes_no_pickle(env, metered, capsys):
    # No anchor and a fresh ledger: 30-day usage is unknown, so the job is refused.
    cache = env["tmp"] / "bars.pkl"

    def refuse(*a, **k):
        raise AssertionError("nothing may be fetched for a refused job")

    assert bt.main(_argv(env, "--no-gate", "--bars-cache", str(cache)), fetch=refuse) == 75
    assert not cache.exists()
    assert "FMP job 'lab_backtest.load_bars'" in capsys.readouterr().err


def test_a_partly_admitted_bar_job_fetches_nothing(env, metered, monkeypatch):
    from settings import settings

    _anchor_now(metered)
    monkeypatch.setattr(settings, "FMP_BULK_DAILY_BUDGET_MB", 3)  # ~1.5 MB each + 1 MB allowance: one fits

    def refuse(*a, **k):
        raise AssertionError("a prefix is never fetched before the bar store (PR 2b)")

    with pytest.raises(Exception) as exc:
        bt.load_bars(["SPY", "AAA", "BBB", "CCC"], "2005-01-01", "2026-12-04", refuse, None)
    assert type(exc.value).__name__ == "NotAdmitted"
    assert exc.value.job.admitted == ["SPY"] and exc.value.job.closed


def test_admitted_bar_job_prints_its_reservation_and_passes_the_job(env, metered, capsys):
    _anchor_now(metered)
    seen = []

    def fetch(tickers, start, end, variant, job=None):
        seen.append(job)
        return env["fetch"](tickers, start, end, variant)

    data = bt.load_bars(["SPY", "S00"], "2015-01-01", "2018-06-30", fetch, None)
    assert data["fetched_returns"] == 2
    assert len(seen) == 2 and seen[0] is not None and seen[0] is seen[1] and seen[0].closed
    err = capsys.readouterr().err
    assert "reserved" in err and "bulk today" in err


def test_daytime_needs_force(env, metered, monkeypatch):
    from datetime import datetime

    from data import fmp_usage

    _anchor_now(metered)
    day = datetime.fromisoformat("2026-12-07T11:00:00-05:00").timestamp()  # Monday 11:00 ET
    monkeypatch.setattr(fmp_usage, "_clock", lambda: day)
    with pytest.raises(Exception) as exc:
        bt.load_bars(["SPY"], "2015-01-01", "2018-06-30", env["fetch"], None)
    assert "20:00-04:00 ET" in str(exc.value)
    data = bt.load_bars(["SPY"], "2015-01-01", "2018-06-30", env["fetch"], None, force=True)
    assert data["fetched_returns"] == 1
