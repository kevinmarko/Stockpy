"""data/eod_rescale_shadow.py and its hook in data/eod_bar_store.py (plan
``.claude/eod_bar_store_dividend_rescale_implementation_plan.md``, phase 1).

The shadow only measures: these tests pin that it never changes what the bar
store stores or fetches, that it fails soft, and that its numbers are honest.
Offline: FMP is ``tests._eod_bar_store_fakes.FakeVendor``.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing

import numpy as np
import pandas as pd
import pytest

from data import eod_bar_store as ebs
from data import eod_rescale_shadow as sh
from tests._eod_bar_store_fakes import et, install_fake_vendor, make_bars, pin_clock

DIV = ebs.RETURNS_VARIANT
RAW = ebs.UNIVERSE_VARIANT
START = "2026-06-01"


# ---------------------------------------------------------------------------
# Model data: adjusted = round_half_up(raw * F, 2), F constant between dividends
# ---------------------------------------------------------------------------

def _model(n=400, price=50.0, every=63, div=0.4, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2024-01-02", periods=n)
    close = np.round(price * np.exp(np.cumsum(rng.normal(0, 0.01, n))), 2)
    raw = pd.DataFrame({"Open": np.round(close * 1.001, 2), "High": np.round(close * 1.01, 2),
                        "Low": np.round(close * 0.99, 2), "Close": close, "Volume": 1e6}, index=idx)
    f = np.ones(n)
    for ex in range(every, n, every):
        f[:ex] *= 1 - div / close[ex - 1]
    old = raw.copy()
    for c in sh.PRICE_COLUMNS:
        old[c] = sh.round_cents(raw[c].to_numpy() * f)
    return raw, old, f


def _rescaled(raw, f, r):
    new = raw.copy()
    for c in sh.PRICE_COLUMNS:
        new[c] = sh.round_cents(raw[c].to_numpy() * f * r)
    return new


def test_round_cents_is_half_up():
    assert list(sh.round_cents([1.005, 2.015, 2.0049, 0.125])) == pytest.approx([1.01, 2.02, 2.00, 0.13])


def test_changed_dates_are_only_the_bars_that_moved_by_a_cent():
    _, old, _ = _model(n=20)
    fetched = old.iloc[-6:].copy()
    fetched.iloc[0, fetched.columns.get_loc("Close")] += 0.01
    fetched.iloc[1, fetched.columns.get_loc("Close")] += 1e-9  # float noise is not a change
    got = sh.changed_dates(old, fetched)
    assert list(got) == [fetched.index[0]]


def test_nothing_changed_is_not_measurable_not_a_number():
    raw, old, _ = _model(n=50)
    preds = sh.predict(old, raw, old.iloc[-6:])
    res = sh.score(preds, old, old, old.iloc[-6:], raw)
    assert [r.status for r in res] == ["not_measurable:no_changed_overlap_bars"] * 3
    assert all(r.max_abs_cents is None and r.r_estimate is None and r.n_bars == 0 for r in res)


def test_factor_segments_split_at_each_dividend():
    raw, old, _ = _model(n=400, div=2.0)  # big dividends: every jump is far beyond the cent bound
    segs = sh._factor_segments(old["Close"], raw["Close"])
    assert [s[0] for s in segs] == [0, 63, 126, 189, 252, 315, 378]
    assert all(lo <= hi for _, _, lo, hi in segs)


def test_a_perfect_prediction_scores_exact_and_a_one_cent_slip_is_an_unsafe_miss():
    raw, old, f = _model(n=120)
    new = _rescaled(raw, f, 0.99)
    fetched = new.iloc[-6:]
    changed = sh.changed_dates(old, fetched)
    exact = sh._score("X", new.copy(), new, fetched, changed, 0.99)
    assert exact.status == "measured" and exact.n_exact_ohlc == exact.n_bars == 120
    assert exact.overlap_exact and exact.first_diff_date is None and exact.max_abs_cents == 0.0
    slipped = new.copy()
    slipped.iloc[10, slipped.columns.get_loc("Close")] += 0.01
    miss = sh._score("X", slipped, new, fetched, changed, 0.99)
    assert miss.n_exact_close == 119 and miss.first_diff_date == sh._day(new.index[10])
    assert miss.overlap_exact  # the overlap matched: a phase-3 gate would NOT have caught this one
    assert miss.max_abs_cents == pytest.approx(1.0)


def test_estimators_run_on_model_data_and_report_their_r():
    raw, old, f = _model(n=400, price=50.0)
    r_true = 1 - 0.45 / float(raw["Close"].iloc[-1])
    new = _rescaled(raw, f, r_true)
    fetched = new.iloc[-6:]
    res = {r.estimator: r for r in sh.score(sh.predict(old, raw, fetched), old, new, fetched, raw)}
    assert set(res) == {"E1", "E2", "E2_oracle_r"}
    for r in res.values():
        assert r.status == "measured" and r.n_bars == 400 and r.n_missing == 0
        assert r.r_estimate == pytest.approx(r_true, abs=5e-4)


def test_e2_without_as_traded_history_is_not_measurable():
    raw, old, f = _model(n=60)
    new = _rescaled(raw, f, 0.99)
    fetched = new.iloc[-6:]
    res = {r.estimator: r for r in sh.score(sh.predict(old, None, fetched), old, new, fetched, None)}
    assert res["E1"].status == "measured"
    assert res["E2"].status == "not_measurable:no_raw_history"
    assert res["E2_oracle_r"].status == "not_measurable:no_raw_history"
    gappy = raw.drop(raw.index[5])
    res2 = {r.estimator: r for r in sh.score(sh.predict(old, gappy, fetched), old, new, fetched, gappy)}
    assert res2["E2"].status == "not_measurable:raw_missing_dates"


def test_rows_round_trip_and_the_report_separates_caught_from_unsafe_misses():
    conn = sqlite3.connect(":memory:")
    ok = sh.ShadowResult("E1", "measured", n_bars=10, n_exact_close=10, n_exact_ohlc=10, max_abs_cents=0.0,
                         r_estimate=0.99, overlap_exact=True)
    unsafe = sh.ShadowResult("E1", "measured", n_bars=10, n_exact_close=9, n_exact_ohlc=9, max_abs_cents=1.0,
                             r_estimate=0.99, first_diff_date="2024-01-03", overlap_exact=True)
    caught = sh.ShadowResult("E1", "measured", n_bars=10, n_exact_close=5, n_exact_ohlc=5, max_abs_cents=3.0,
                             r_estimate=0.98, first_diff_date="2024-01-02", overlap_exact=False)
    nm = sh.ShadowResult("E2", "not_measurable:no_raw_history")
    sh.write_rows(conn, "2026-12-18T07:40:00Z", "j", DIV, "AAA", "every_bar", [ok, nm])
    sh.write_rows(conn, "2026-12-18T07:41:00Z", "j", DIV, "BBB", "every_bar", [unsafe])
    sh.write_rows(conn, "2026-12-18T07:42:00Z", "j", DIV, "CCC", "scattered", [caught])
    rep = sh.report(conn)
    assert rep["events"] == 3
    e1 = rep["by_estimator"]["E1"]
    assert (e1["events"], e1["exact"], e1["unsafe_misses"], e1["caught_misses"]) == (3, 1, 1, 1)
    assert e1["exact_share_of_events"] == pytest.approx(1 / 3)
    assert e1["by_pattern"]["scattered"] == {"events": 1, "exact": 0}
    assert rep["by_estimator"]["E2"]["not_measurable"] == {"no_raw_history": 1}
    assert "misses it would NOT catch 1" in sh.report_text(rep)
    assert sh.report(conn, since="2026-12-18T07:41:30Z")["events"] == 1


def test_report_on_a_store_without_the_table_says_so_and_creates_nothing():
    conn = sqlite3.connect(":memory:")
    assert sh.report(conn)["events"] == 0
    assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='eod_rescale_shadow'").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# The hook in the bar store: measurement only
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def clock(monkeypatch):
    pin_clock(monkeypatch, et(2026, 11, 30, 20, 0))


def _rescale_run(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(ebs, "RESCALE_SHADOW_ENABLED", enabled)
    vendor = install_fake_vendor(monkeypatch)
    store = ebs.EodBarStore(db_path=tmp_path / f"bars_{enabled}.db")
    full = make_bars(START, "2026-12-01", seed=11)
    vendor.set(DIV, "AAA", full.loc[:"2026-11-30"])
    vendor.set(RAW, "AAA", full.loc[:"2026-11-30"])
    store.ensure(object(), ["AAA"], [RAW, DIV], START, "2026-11-30")
    rescaled = full.copy()
    rescaled[["Open", "High", "Low", "Close"]] = (rescaled[["Open", "High", "Low", "Close"]] * 0.99).round(2)
    vendor.set(DIV, "AAA", rescaled)
    vendor.set(RAW, "AAA", full)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    store.ensure(object(), ["AAA"], [RAW, DIV], START, "2026-12-01")
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        bars = conn.execute("SELECT variant, symbol, date, open, high, low, close, volume FROM eod_bars "
                            "ORDER BY variant, symbol, date").fetchall()
        cov = conn.execute("SELECT variant, symbol, covered_from, last_bar, checked_through, status "
                           "FROM eod_coverage ORDER BY variant, symbol").fetchall()
        has = conn.execute("SELECT count(*) FROM sqlite_master WHERE name='eod_rescale_shadow'").fetchone()[0]
        shadow_rows = conn.execute("SELECT symbol, estimator, status FROM eod_rescale_shadow ORDER BY estimator"
                                   ).fetchall() if has else []
    calls = [(c.from_date, c.to_date) for c in vendor.calls]
    return bars, cov, calls, shadow_rows, rescaled


def test_the_shadow_changes_no_stored_row_coverage_or_fetch(tmp_path, monkeypatch):
    on = _rescale_run(tmp_path, monkeypatch, True)
    off = _rescale_run(tmp_path, monkeypatch, False)
    assert on[0] == off[0]          # every stored bar
    assert on[1] == off[1]          # every coverage record
    assert on[2] == off[2]          # the same FMP requests, same windows
    assert off[3] == []
    assert [(s, e) for s, e, _ in on[3]] == [("AAA", "E1"), ("AAA", "E2"), ("AAA", "E2_oracle_r")]
    assert all(st == "measured" for _, _, st in on[3])


def test_a_failing_shadow_never_stops_the_refetch(tmp_path, monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("shadow broke")

    monkeypatch.setattr(sh, "predict", boom)
    with caplog.at_level("WARNING", logger="data.eod_bar_store"):
        bars, _, _, shadow_rows, rescaled = _rescale_run(tmp_path, monkeypatch, True)
    stored = [b for b in bars if b[0] == DIV and b[2] == "2026-11-02"]
    assert stored and stored[0][6] == pytest.approx(float(rescaled.loc["2026-11-02", "Close"]))
    assert shadow_rows == []
    assert any("rescale shadow prediction for AAA skipped" in r.getMessage() for r in caplog.records)


def test_report_cli_is_read_only(tmp_path, monkeypatch, capsys):
    store = ebs.EodBarStore(db_path=tmp_path / "absent.db")
    monkeypatch.setattr(ebs, "get_store", lambda: store)
    assert ebs.main(["rescale-shadow-report"]) == 1          # no database: unavailable, not created
    assert not (tmp_path / "absent.db").exists()
    _rescale_run(tmp_path, monkeypatch, True)
    store2 = ebs.EodBarStore(db_path=tmp_path / "bars_True.db")
    monkeypatch.setattr(ebs, "get_store", lambda: store2)
    assert ebs.main(["rescale-shadow-report"]) == 0
    assert "dividend-rescale shadow: 1 refetch events" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# batch review 30: br004 empty refetch, br005 allowance, br006 every_bar share,
# br007 report path with URI characters
# ---------------------------------------------------------------------------

def _ctx(allowance=1, used=0):
    return ebs._JobContext(job=None, name="job", now_et=et(2026, 12, 1, 20), end="2026-12-01",
                           refetch_allowance=allowance, refetch_used=used)


def test_an_empty_refetch_that_kept_the_stored_rows_writes_no_shadow_row(tmp_path, monkeypatch):
    monkeypatch.setattr(ebs, "RESCALE_SHADOW_ENABLED", True)
    vendor = install_fake_vendor(monkeypatch)
    store = ebs.EodBarStore(db_path=tmp_path / "bars.db")
    full = make_bars(START, "2026-11-30", seed=11)
    vendor.set(DIV, "AAA", full)
    vendor.set(RAW, "AAA", full)
    store.ensure(object(), ["AAA"], [RAW, DIV], START, "2026-11-30")
    conn = store._connect()
    try:
        old = store._stored(conn, DIV, "AAA")
        raw = store._stored(conn, RAW, "AAA")
        fetched = old.iloc[-6:]
        preds = sh.predict(old, raw, fetched)
        cov = ebs.Coverage(variant=DIV, symbol="AAA")
        store._rescale_shadow_record(conn, _ctx(), cov, "every_bar", (old, raw, preds), fetched)
        has = conn.execute("SELECT count(*) FROM sqlite_master WHERE name='eod_rescale_shadow'").fetchone()[0]
        n = conn.execute("SELECT count(*) FROM eod_rescale_shadow").fetchone()[0] if has else 0
    finally:
        conn.close()
    assert n == 0


def test_the_shadow_predicts_nothing_when_the_refetch_allowance_is_spent():
    class NoReads:
        def __getattr__(self, name):
            raise AssertionError("the shadow read the database although no refetch can run")

    cov = ebs.Coverage(variant=DIV, symbol="AAA")
    store = ebs.EodBarStore.__new__(ebs.EodBarStore)  # no database: the guard must return first
    out = store._rescale_shadow_predict(NoReads(), _ctx(allowance=1, used=1), cov, pd.DataFrame())
    assert out is None


def test_the_shadow_predicts_nothing_when_the_refetch_would_not_be_admitted(monkeypatch):
    """Review 31: used < allowance, but used + the refetch's own estimate exceeds it."""
    monkeypatch.setattr(ebs, "RESCALE_SHADOW_ENABLED", True)

    class NoReads:
        def __getattr__(self, name):
            raise AssertionError("the shadow read the database although the refetch would be refused")

    cov = ebs.Coverage(variant=DIV, symbol="AAA", covered_from="2015-01-01")
    store = ebs.EodBarStore.__new__(ebs.EodBarStore)
    ctx = _ctx(allowance=100, used=99)
    assert ctx.refetch_used < ctx.refetch_allowance
    assert 99 + ebs._estimate_bytes("2015-01-01", "2026-12-01") > 100
    out = store._rescale_shadow_predict(NoReads(), ctx, cov, pd.DataFrame(), "2020-01-01", "2026-12-01")
    assert out is None


def test_report_gives_every_bar_exact_share_over_every_bar_rows_only():
    conn = sqlite3.connect(":memory:")
    ok = sh.ShadowResult("E1", "measured", n_bars=10, n_exact_close=10, n_exact_ohlc=10, max_abs_cents=0.0,
                         r_estimate=0.99, overlap_exact=True)
    bad = sh.ShadowResult("E1", "measured", n_bars=10, n_exact_close=5, n_exact_ohlc=5, max_abs_cents=3.0,
                          r_estimate=0.98, first_diff_date="2024-01-02", overlap_exact=False)
    sh.write_rows(conn, "2026-12-18T07:40:00Z", "j", DIV, "AAA", "every_bar", [ok])
    sh.write_rows(conn, "2026-12-18T07:41:00Z", "j", DIV, "BBB", "every_bar", [bad])
    sh.write_rows(conn, "2026-12-18T07:42:00Z", "j", DIV, "CCC", "scattered", [ok])
    sh.write_rows(conn, "2026-12-18T07:43:00Z", "j", DIV, "DDD", "scattered", [ok])
    rep = sh.report(conn)
    e1 = rep["by_estimator"]["E1"]
    assert e1["every_bar_exact_share"] == pytest.approx(0.5)       # 1 of 2 every_bar rows
    assert e1["exact_share_of_events"] == pytest.approx(3 / 4)     # the all-pattern share is unchanged
    assert "every_bar (dividend rescale) exact 50.0%" in sh.report_text(rep)


def test_every_bar_exact_share_is_none_without_every_bar_rows():
    conn = sqlite3.connect(":memory:")
    ok = sh.ShadowResult("E1", "measured", n_bars=10, n_exact_close=10, n_exact_ohlc=10, max_abs_cents=0.0,
                         r_estimate=0.99, overlap_exact=True)
    sh.write_rows(conn, "2026-12-18T07:42:00Z", "j", DIV, "CCC", "scattered", [ok])
    rep = sh.report(conn)
    assert rep["by_estimator"]["E1"]["every_bar_exact_share"] is None
    assert "every_bar (dividend rescale) exact n/a" in sh.report_text(rep)


def test_report_cli_opens_a_database_whose_path_has_uri_characters(tmp_path, monkeypatch, capsys):
    weird = tmp_path / "a#b?c%d"
    _rescale_run(weird, monkeypatch, True)
    store = ebs.EodBarStore(db_path=weird / "bars_True.db")
    monkeypatch.setattr(ebs, "get_store", lambda: store)
    assert ebs.main(["rescale-shadow-report"]) == 0
    assert "dividend-rescale shadow: 1 refetch events" in capsys.readouterr().out
