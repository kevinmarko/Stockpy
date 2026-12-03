"""Runner tests for the paper lab's L7 and L8 coverage passes
(scripts/lab_backtest.py --study l7|l8 --coverage-only). No network: the
fake bars fetcher, fake harness and read-only temp database from
tests/test_lab_backtest.py, plus injected events and facts fetchers."""
from __future__ import annotations

import json
import sqlite3

import pandas as pd
import pytest

from scripts import lab_backtest as bt
from tests.test_lab_backtest import N_NAMES, FakeHarness, _sha, env  # noqa: F401  (env is a fixture)

NAMES = {f"S{i:02d}" for i in range(N_NAMES)}


class FakeEvents:
    """Four FMP-style /earnings rows a year for any symbol; records the calls.
    ``fail`` symbols return None (a failed fetch)."""

    def __init__(self, fail=()):
        self.calls = []
        self.fail = set(fail)

    def __call__(self, sym):
        self.calls.append(sym)
        if sym in self.fail:
            return None
        rows = []
        for y in range(2013, 2019):
            for m, d in ((2, 10), (5, 5), (8, 4), (11, 3)):
                rows.append({"symbol": sym, "event_date": f"{y}-{m:02d}-{d:02d}", "eps_actual": 1.1,
                             "eps_estimated": 1.0, "revenue_actual": 10.0, "revenue_estimated": 9.5,
                             "last_updated": "2025-04-25", "source": "fmp"})
        rows.append({"symbol": sym, "event_date": "2016-03-31", "eps_actual": 1.0, "eps_estimated": 1.0,
                     "revenue_actual": None, "revenue_estimated": None})  # a quarter-end date
        rows.append({"symbol": sym, "event_date": "2027-02-10", "eps_actual": None, "eps_estimated": 1.2})
        return rows


class FakeValueFacts:
    """Trimmed EDGAR company facts: an annual net income and a dei share
    count each year. ``multi`` symbols report two share classes."""

    def __init__(self, multi=()):
        self.calls = []
        self.multi = set(multi)

    def __call__(self, sym):
        self.calls.append(sym)
        ni, sh = [], []
        for y in range(2013, 2019):
            filed = f"{y + 1}-02-14"
            ni.append({"start": f"{y}-01-01", "end": f"{y}-12-31", "val": 1e6 * (1 + int(sym[1:]) % 3) - 1.5e6,
                       "filed": filed, "form": "10-K", "accn": f"a{y}"})
            sh.append({"end": f"{y + 1}-02-01", "val": 1e6, "filed": filed, "form": "10-K", "accn": f"a{y}"})
            if sym in self.multi:
                sh.append({"end": f"{y + 1}-02-01", "val": 3e5, "filed": filed, "form": "10-K", "accn": f"a{y}"})
        return {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": ni}}},
                          "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": sh}}}}}


class FakeMcaps:
    """FMP-style daily market values: 1e6 shares (FakeValueFacts' dei count)
    times the fake as-traded close, so the share-class screen passes; a
    ``factor`` per symbol scales FMP's value (a share-count mismatch)."""

    def __init__(self, fetch, names, factor=None, missing=()):
        self.calls = []
        self.bars = fetch.__class__()(sorted(set(names) | {"SPY"}), None, None, "x")
        self.factor = dict(factor or {})
        self.missing = set(missing)

    def __call__(self, sym, start, end):
        self.calls.append(sym)
        if sym in self.missing:
            return []
        c = self.bars[sym]["Close"]
        k = self.factor.get(sym, 1.0)
        return [{"symbol": sym, "date": d.strftime("%Y-%m-%d"), "marketCap": float(v) * 1e6 * k}
                for d, v in c.items()]


def _groups(sector_of):
    by = {}
    for t, s in sector_of.items():
        if s:
            by.setdefault(s, []).append(t)
    return {s: m for s, m in by.items() if len(m) >= 5}


def _sectors():
    return {f"S{i:02d}": (f"sec{i % 3}" if i < N_NAMES - 2 else None) for i in range(N_NAMES)}


def _argv(env, study, *extra):  # noqa: F811
    return ["--study", study, "--end", "2018-06-30", "--db", str(env["db"]),
            "--exclude-file", str(env["exclude"]), "--output-dir", str(env["out"]), "--n-draws", "300", *extra]


def _main(env, study, *extra, **kw):  # noqa: F811
    kw.setdefault("fetch", env["fetch"])
    kw.setdefault("events_fetch", FakeEvents())
    kw.setdefault("value_facts_fetch", FakeValueFacts())
    kw.setdefault("mcap_fetch", FakeMcaps(env["fetch"], NAMES))
    return bt.main(_argv(env, study, *extra), sector_of=_sectors(), peer_groups_fn=_groups, **kw)


def _tables(db):
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


@pytest.fixture()
def no_books(monkeypatch):
    def no_returns(*a, **k):
        raise AssertionError("a coverage-only pass must not simulate a book")

    from validation import lab_books

    monkeypatch.setattr(lab_books, "simulate_book", no_returns)
    for mod in ("validation.lab_price_books", "validation.lab_quality"):
        monkeypatch.setattr(f"{mod}.simulate_book", no_returns)
    monkeypatch.setattr(bt, "compare", no_returns)
    monkeypatch.setattr(bt, "gate_book", no_returns)


@pytest.mark.parametrize("study,header", [
    ("l7", "usable-event coverage by year (no returns computed)"),
    ("l8", "E/P coverage by year (no returns computed"),
])
def test_coverage_only_computes_no_return_and_writes_nothing(env, capsys, no_books, study, header):  # noqa: F811
    before = _sha(env["db"])
    tables = _tables(env["db"])
    events, facts = FakeEvents(), FakeValueFacts()
    code = _main(env, study, "--coverage-only", harness_cls=FakeHarness, events_fetch=events,
                 value_facts_fetch=facts)
    out = capsys.readouterr().out
    assert header in out
    assert "Primary" not in out and "Gate" not in out and not FakeHarness.instances
    assert code == 2  # 30 names is short of the 500-name universe
    assert _sha(env["db"]) == before and _tables(env["db"]) == tables  # no earnings_events table, no writes
    assert "earnings_events" not in _tables(env["db"])
    assert not (env["out"] / "lab_studies").exists()
    fetched = events.calls if study == "l7" else facts.calls
    other = facts.calls if study == "l7" else events.calls
    assert fetched and set(fetched) <= NAMES and not other  # members only, never SPY; one source per study


def test_l7_report_shape(env, capsys):  # noqa: F811
    code = _main(env, "l7", "--coverage-only", "--json")
    rep = json.loads(capsys.readouterr().out)
    assert code == 2 and rep["coverage_only"] is True
    assert rep["study"] == "l7_earnings_drift" and rep["data"]["start"] == "2004-01-01"
    cov = {r["year"]: r for r in rep["events_coverage"]}
    assert set(cov) >= {2016, 2017} and cov[2016]["coverage"] == pytest.approx(1.0)
    # The synthetic bars cover 2015 to mid-2018: under 8 years, so no paper.
    assert rep["window"]["start_date"] == "2015-01-01" and rep["window"]["paper"] is False
    drops = {r["year"]: r for r in rep["drops_by_year"]}
    assert drops[2016]["quarter_end_date"] == 1 * rep["events"]["symbols_fetched"]
    assert drops[2027]["after_as_of"] == rep["events"]["symbols_fetched"]
    assert drops[2018]["after_as_of"] > 0  # events after the bars' last day are not read
    assert rep["split_check"] == [] and rep["split_flagged"] == []
    assert rep["events"]["fetch_failed"] == 0 and rep["events"]["first_usable_event_min"] == "2013-02-10"
    assert "primary_read" not in rep and "arms" not in rep and "gate" not in rep


def test_l8_report_shape(env, capsys):  # noqa: F811
    code = _main(env, "l8", "--coverage-only", "--json", value_facts_fetch=FakeValueFacts(multi={"S03"}))
    rep = json.loads(capsys.readouterr().out)
    assert code == 2 and rep["study"] == "l8_value" and rep["data"]["start"] == "2009-01-01"
    years = {r["year"]: r for r in rep["value_coverage"]}
    assert years[2016]["ranked"] > 0.5 and years[2016]["negative_ep"] > 0
    assert rep["multi_class_names"] == ["S03"] and years[2016]["multi_class"] > 0
    sectors = {r["sector"] for r in rep["value_by_sector"]}
    assert {"sec0", "sec1", "sec2", "(no label)"} <= sectors
    assert "primary_read" not in rep and "gate" not in rep


@pytest.mark.parametrize("study", ["l7", "l8"])
def test_the_return_path_is_built(env, capsys, study):  # noqa: F811
    # Lab plan PR 4: without --coverage-only the read runs (it was exit 1,
    # "not built yet", until then). The read's own tests are in
    # tests/test_lab_backtest_l7_l8_books.py.
    assert _main(env, study, "--json", harness_cls=FakeHarness) == 2  # a 30-name universe is short
    rep = json.loads(capsys.readouterr().out)
    assert "primary_read" in rep and "gate" in rep and not rep.get("coverage_only")


def test_l8_coverage_applies_the_share_class_screen(env, capsys):  # noqa: F811
    mc = FakeMcaps(env["fetch"], NAMES, factor={"S04": 1000.0}, missing={"S05"})
    _main(env, "l8", "--coverage-only", "--json", mcap_fetch=mc)
    rep = json.loads(capsys.readouterr().out)
    assert rep["mv_mismatch_names"] == ["S04"] and rep["share_class_screen"].startswith("FMP market-value")
    years = {r["year"]: r for r in rep["value_coverage"]}
    assert years[2016]["mv_mismatch"] > 0 and years[2016]["no_mv_check"] > 0
    assert set(mc.calls) <= NAMES


def test_events_cache_is_reused_and_a_failed_fetch_is_retried(env, capsys):  # noqa: F811
    cache = env["tmp"] / "events.pkl"
    first = FakeEvents(fail={"S01"})
    _main(env, "l7", "--coverage-only", "--json", "--events-cache", str(cache), events_fetch=first)
    rep = json.loads(capsys.readouterr().out)
    assert rep["events"]["fetch_failed"] == 1
    assert "S01" not in pd.read_pickle(cache)["items"]
    second = FakeEvents()
    _main(env, "l7", "--coverage-only", "--json", "--events-cache", str(cache), events_fetch=second)
    assert second.calls == ["S01"]  # only the failed one is fetched again
    assert json.loads(capsys.readouterr().out)["events"]["fetch_failed"] == 0

    def refuse(sym):
        raise AssertionError("should have used the events cache")

    assert _main(env, "l7", "--coverage-only", "--events-cache", str(cache), events_fetch=refuse) == 2


def test_an_empty_event_list_is_a_real_answer_and_is_cached(env, tmp_path):  # noqa: F811
    cache = tmp_path / "events.pkl"
    out = bt.load_symbol_cache(["A", "B"], lambda s: [] if s == "A" else None, cache,
                               kind="fmp_earnings_rows", as_of="2018-06-30", keep=lambda r: r is not None)
    assert out == {"A": [], "B": None}
    assert pd.read_pickle(cache)["items"] == {"A": []}


def test_l8_facts_cache_is_reused_and_never_overwrites_l3s(env, capsys, tmp_path):  # noqa: F811
    cache = tmp_path / "l8_facts.pkl"
    _main(env, "l8", "--coverage-only", "--facts-cache", str(cache))
    assert pd.read_pickle(cache)["kind"] == "edgar_l8_value_facts"

    def refuse(sym):
        raise AssertionError("should have used the facts cache")

    assert _main(env, "l8", "--coverage-only", "--facts-cache", str(cache), value_facts_fetch=refuse) == 2
    l3_cache = tmp_path / "l3_facts.pkl"
    pd.to_pickle({"kind": "edgar_sneqr_facts", "facts": {}, "as_of": "2026-11-27"}, l3_cache)
    before = _sha(l3_cache)
    capsys.readouterr()
    assert _main(env, "l8", "--coverage-only", "--facts-cache", str(l3_cache)) == 1
    assert "edgar_sneqr_facts" in capsys.readouterr().err
    assert _sha(l3_cache) == before


def test_a_cache_fetched_before_the_bars_end_is_refetched(tmp_path):
    cache = tmp_path / "events.pkl"
    pd.to_pickle({"kind": "fmp_earnings_rows", "items": {"A": [{"event_date": "2015-02-10"}]},
                  "as_of": "2017-01-01"}, cache)
    calls = []
    bt.load_symbol_cache(["A"], lambda s: calls.append(s) or [], cache, kind="fmp_earnings_rows",
                         as_of="2018-06-30", keep=lambda r: r is not None)
    assert calls == ["A"] and pd.read_pickle(cache)["as_of"] == "2018-06-30"


def test_text_lines_name_the_window_and_split_check(env, capsys):  # noqa: F811
    _main(env, "l7", "--coverage-only")
    out = capsys.readouterr().out
    assert "Backtest start (80% rule, not before 2005): 2015-01-01" in out and "paper trading: no" in out
    assert "Split check: 0 splits" in out and "Rows by event year" in out
    _main(env, "l8", "--coverage-only")
    out = capsys.readouterr().out
    assert "By sector (all rebalances pooled)" in out and "Not ranked in this PR" in out


def test_coverage_only_is_offered_for_l7_and_l8(env, capsys):  # noqa: F811
    assert bt.main(["--study", "l1", "--coverage-only", "--db", str(env["db"])], fetch=env["fetch"]) == 1
    assert "l7, l8" in capsys.readouterr().err
    assert {"l7", "l8"} <= set(bt.COVERAGE_STUDIES) and bt.COVERAGE_ONLY_STUDIES == ()
    assert bt.STUDY_FILES["l7"] == "l7_earnings_drift" and bt.STUDY_FILES["l8"] == "l8_value"
