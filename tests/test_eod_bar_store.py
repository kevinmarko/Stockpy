"""data/eod_bar_store.py: ensure, top-up rules, dates, pages, finality and
mechanics (plan ``.claude/fmp_bar_store_implementation_plan.md`` section 8).

Offline: FMP is :class:`tests._eod_bar_store_fakes.FakeVendor` and the PR 2a
usage ledger is :class:`tests._eod_bar_store_fakes.FakeUsage`.
"""
from __future__ import annotations

import os
import subprocess  # nosec B404 - the two-process lock test runs this repo's own Python
import sys
import threading
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from data import eod_bar_store as ebs
from data import fmp_client
from tests._eod_bar_store_fakes import (
    FakeUsage,
    FakeVendor,
    et,
    install_fake_usage,
    install_fake_vendor,
    make_bars,
    pin_clock,
)

DIV = ebs.RETURNS_VARIANT
RAW = ebs.UNIVERSE_VARIANT
START = "2026-06-01"


@pytest.fixture
def vendor(monkeypatch) -> FakeVendor:
    return install_fake_vendor(monkeypatch)


@pytest.fixture
def usage(monkeypatch) -> FakeUsage:
    return install_fake_usage(monkeypatch)


@pytest.fixture
def store(tmp_path) -> ebs.EodBarStore:
    return ebs.EodBarStore(db_path=tmp_path / "bars.db")


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    pin_clock(monkeypatch, et(2026, 11, 30, 20, 0))


def _job():
    return object()


def _ensure(store, symbols, variants=(DIV,), start=START, end="2026-11-30", **kw):
    return store.ensure(_job(), list(symbols), list(variants), start, end, **kw)


def test_cold_fetch_stores_fmp_rows_and_reads_them_back(store, vendor):
    bars = make_bars(START, "2026-11-30", seed=1)
    vendor.set(DIV, "SPY", bars)
    m = _ensure(store, ["SPY"])
    assert m.complete, m.incomplete
    got = store.read("SPY", DIV, START, "2026-11-30")
    pd.testing.assert_frame_equal(got, bars, check_freq=False, check_names=False)
    cov = store.coverage(DIV, "SPY")
    assert (cov.covered_from, cov.last_bar, cov.checked_through) == (START, "2026-11-30", "2026-11-30")
    assert cov.ohlc_from == START and cov.source == "fmp" and cov.status == "ok"
    assert len(vendor.calls) == 1 and vendor.range_calls[0].strict is True


def test_adapter_passes_strict_and_the_job(store, vendor):
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-30"))
    job = _job()
    store.ensure(job, ["AAA"], [DIV], START, "2026-11-30")
    assert vendor.range_calls[0].strict is True and vendor.range_calls[0].job is job
    assert vendor.calls[0].job is job  # PR 2a's paginator hands the job to every page


def test_second_run_issues_zero_requests(store, vendor, usage):
    vendor.set(DIV, "SPY", make_bars(START, "2026-11-30", seed=1))
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-30", seed=2))
    m1 = store.run_job("t", ["SPY", "AAA"], [DIV], START, "2026-11-30")
    assert m1.complete and len(vendor.calls) == 2
    m2 = store.run_job("t", ["SPY", "AAA"], [DIV], START, "2026-11-30")
    assert m2.complete and len(vendor.calls) == 2
    assert len(usage.requests) == 1  # no work -> no admission either
    assert m1.manifest_sha == m2.manifest_sha


def test_next_day_is_one_top_up_per_symbol_variant(store, vendor, usage, monkeypatch):
    full = make_bars(START, "2026-12-01", seed=3)
    vendor.set(DIV, "SPY", full.loc[:"2026-11-30"])
    store.run_job("t", ["SPY"], [DIV], START, "2026-11-30")
    vendor.set(DIV, "SPY", full)
    pin_clock(monkeypatch, et(2026, 12, 1, 17, 0))
    n0 = len(vendor.calls)
    m = store.run_job("t", ["SPY"], [DIV], START, "2026-12-01")
    assert m.complete and len(vendor.calls) == n0 + 1
    c = vendor.calls[-1]
    # last_bar - 5 sessions (11-27, 11-25, 11-24, 11-23, 11-20; Thanksgiving is closed)
    assert c.from_date == "2026-11-20" and c.to_date == "2026-12-01"
    assert store.coverage(DIV, "SPY").last_bar == "2026-12-01"


def _seed(store, vendor, symbol="AAA", seed=4):
    full = make_bars(START, "2026-12-01", seed=seed)
    vendor.set(DIV, symbol, full.loc[:"2026-11-30"])
    _ensure(store, [symbol])
    return full


def test_unchanged_answer_appends(store, vendor, monkeypatch):
    full = _seed(store, vendor)
    vendor.set(DIV, "AAA", full)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    epoch = store.coverage(DIV, "AAA").adjustment_epoch
    m = _ensure(store, ["AAA"], end="2026-12-01")
    assert m.complete and len(vendor.calls) == 2
    assert store.coverage(DIV, "AAA").adjustment_epoch == epoch


def test_newest_bar_only_change_is_upserted(store, vendor, monkeypatch):
    full = _seed(store, vendor)
    revised = full.copy()
    revised.loc["2026-11-30", "Close"] += 0.01
    vendor.set(DIV, "AAA", revised)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    epoch = store.coverage(DIV, "AAA").adjustment_epoch
    _ensure(store, ["AAA"], end="2026-12-01")
    assert len(vendor.calls) == 2  # the top-up only, no full refetch
    got = store.read("AAA", DIV, START, "2026-12-01")
    assert got.loc["2026-11-30", "Close"] == revised.loc["2026-11-30", "Close"]
    assert store.coverage(DIV, "AAA").adjustment_epoch == epoch


@pytest.mark.parametrize("factor", [0.997, 1 - 3e-5])
def test_common_ratio_move_is_a_full_refetch(store, vendor, monkeypatch, factor):
    full = _seed(store, vendor)
    adj = full.copy()
    adj.loc[:"2026-11-30", ["Open", "High", "Low", "Close"]] *= factor  # an ex-dividend on 12-01
    vendor.set(DIV, "AAA", adj)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    epoch = store.coverage(DIV, "AAA").adjustment_epoch
    m = _ensure(store, ["AAA"], end="2026-12-01")
    assert m.complete
    assert len(vendor.calls) == 3  # cold, top-up, full refetch
    assert vendor.calls[-1].from_date == START
    pd.testing.assert_series_equal(store.read("AAA", DIV, START, "2026-12-01")["Close"], adj["Close"],
                                   check_freq=False, check_names=False)
    assert store.coverage(DIV, "AAA").adjustment_epoch != epoch  # a new epoch (the clock moved a day)
    with store._conn() as conn:
        rows = conn.execute("SELECT pattern, action FROM eod_mismatch_log").fetchall()
    assert rows == [("every_bar", "full_refetch")]


def test_scattered_rerounding_is_a_full_refetch(store, vendor, monkeypatch):
    full = _seed(store, vendor)
    rr = full.copy()
    rr.loc["2026-11-24", "Close"] += 1e-6
    rr.loc["2026-11-25", "Low"] -= 1e-6
    vendor.set(DIV, "AAA", rr)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    _ensure(store, ["AAA"], end="2026-12-01")
    assert len(vendor.calls) == 3
    with store._conn() as conn:
        assert conn.execute("SELECT pattern FROM eod_mismatch_log").fetchall() == [("scattered",)]


def test_past_the_allowance_goes_rescale_pending_with_no_append(store, vendor, monkeypatch):
    full = _seed(store, vendor)
    adj = full.copy()
    adj.loc[:"2026-11-30", "Close"] *= 0.99
    vendor.set(DIV, "AAA", adj)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    m = _ensure(store, ["AAA"], end="2026-12-01", refetch_allowance_bytes=10)
    cov = store.coverage(DIV, "AAA")
    assert cov.status == "rescale_pending" and cov.last_bar == "2026-11-30" and cov.checked_through == "2026-11-30"
    assert not m.complete and "rescale_pending" in m.incomplete[f"{DIV}:AAA"]
    # next pass: it goes first and is refetched
    est = store.estimate(["BBB", "AAA"], [DIV], START, "2026-12-01")
    assert [s for s, _ in est][0] == "AAA"
    m2 = _ensure(store, ["AAA"], end="2026-12-01")
    assert m2.complete and store.coverage(DIV, "AAA").status == "ok"


def test_halted_name_is_complete_without_an_end_bar(store, vendor, monkeypatch):
    vendor.set(DIV, "HALT", make_bars(START, "2026-11-20", seed=5))
    vendor.set(DIV, "SPY", make_bars(START, "2026-12-01", seed=6))
    pin_clock(monkeypatch, et(2026, 12, 2, 2, 30))  # the next morning: 12-01 is past (finding d)
    m = _ensure(store, ["SPY", "HALT"], end="2026-12-01")
    assert m.complete, m.incomplete
    cov = store.coverage(DIV, "HALT")
    assert cov.last_bar == "2026-11-20" and cov.checked_through == "2026-12-01"
    assert m.last_bars[DIV]["HALT"] == "2026-11-20"
    assert store.read("HALT", DIV, START, "2026-12-01").index.max() == pd.Timestamp("2026-11-20")


# ── A series that stopped weeks ago must not fail a run that ends today ──────
# 2026-12-01 is a session; the sessions before it are 11-30, 11-27, 11-25, 11-24,
# 11-23 and 11-20 (11-26 is Thanksgiving).


def _run_ending_today(store, vendor, monkeypatch, last_bar, symbols=("SPY", "STOP")):
    vendor.set(DIV, "STOP", make_bars(START, last_bar, seed=5))
    vendor.set(DIV, "SPY", make_bars(START, "2026-12-01", seed=6))
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    return _ensure(store, list(symbols), end="2026-12-01")


def test_a_series_that_stopped_weeks_ago_is_complete_on_a_run_ending_today(store, vendor, monkeypatch):
    m = _run_ending_today(store, vendor, monkeypatch, "2026-11-11")
    assert m.complete, m.incomplete
    cov = store.coverage(DIV, "STOP")
    assert cov.last_bar == "2026-11-11" and cov.checked_through == "2026-12-01"
    assert store.read("STOP", DIV, START, "2026-12-01").index.max() == pd.Timestamp("2026-11-11")


@pytest.mark.parametrize("last_bar, complete", [("2026-11-23", False), ("2026-11-20", True)])
def test_only_more_than_five_missing_sessions_count_as_stopped(store, vendor, monkeypatch, last_bar, complete):
    m = _run_ending_today(store, vendor, monkeypatch, last_bar)
    assert m.complete is complete, m.incomplete


@pytest.mark.parametrize("answers_nothing", [False, True])
def test_a_stored_series_that_stopped_tops_up_as_complete_today(store, vendor, monkeypatch, answers_nothing):
    vendor.set(DIV, "STOP", make_bars(START, "2026-11-11", seed=5))
    pin_clock(monkeypatch, et(2026, 11, 12, 2, 30))
    _ensure(store, ["STOP"], end="2026-11-11")
    if answers_nothing:
        vendor.set(DIV, "STOP", make_bars(START, "2026-11-11", seed=5).iloc[0:0])
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    m = _ensure(store, ["STOP"], end="2026-12-01")
    assert m.complete, m.incomplete
    assert store.coverage(DIV, "STOP").last_bar == "2026-11-11"


def test_spy_stopped_still_fails_a_run_ending_today(store, vendor, monkeypatch):
    vendor.set(DIV, "SPY", make_bars(START, "2026-11-11", seed=6))
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    m = _ensure(store, ["SPY"], end="2026-12-01")
    assert not m.complete


def test_failed_page_writes_nothing_and_never_sets_history_exhausted(store, vendor):
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-30"))
    vendor.errors[(DIV, "AAA")] = RuntimeError("strict: page 2 failed")
    m = _ensure(store, ["AAA"])
    assert store.coverage(DIV, "AAA") is None
    assert not m.complete and m.outcomes[0].cause == "not_fetched:error:RuntimeError"
    with store._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM eod_bars").fetchone()[0] == 0


def test_only_an_explicit_empty_follow_up_sets_history_exhausted(store, vendor):
    """PR 2a's strict paginator returns on an EMPTY follow-up page (FMP's
    definite "nothing before this date"); that alone sets the history floor."""
    vendor.set(DIV, "IPO", make_bars("2026-09-01", "2026-11-30", seed=7))
    m = _ensure(store, ["IPO"])
    assert m.complete
    cov = store.coverage(DIV, "IPO")
    assert cov.history_exhausted == START and cov.covered_from == "2026-09-01"
    follow_up = vendor.calls[-1]
    assert (follow_up.from_date, follow_up.to_date) == (START, "2026-08-31")
    assert len(vendor.calls) == 2 and len(vendor.range_calls) == 1  # no separate probe


def test_a_failed_follow_up_page_writes_nothing_and_leaves_history_unknown(store, vendor):
    """``FMPIncompletePages`` (a failed second page under strict=True): nothing
    is written for that symbol and it stays out of the manifest."""
    vendor.set(DIV, "IPO", make_bars("2026-09-01", "2026-11-30", seed=7))
    vendor.errors[(DIV, "IPO")] = lambda call: RuntimeError("boom") if call.to_date == "2026-08-31" else None
    m = _ensure(store, ["IPO"])
    assert store.coverage(DIV, "IPO") is None
    assert m.outcomes[0].cause == "not_fetched:incomplete_pages"
    assert not m.complete and f"{DIV}:IPO" in m.incomplete


def test_capped_pages_are_stitched_and_a_failed_middle_page_writes_nothing(store, vendor):
    """FMP caps a page at its newest rows; the strict paginator walks back."""
    bars = make_bars(START, "2026-11-30", seed=8)
    vendor.set(DIV, "AAA", bars)
    vendor.set(DIV, "BBB", bars)
    vendor.page_cap = 50
    vendor.errors[(DIV, "BBB")] = lambda call: RuntimeError("page 2") if call.to_date != "2026-11-30" else None
    m = _ensure(store, ["AAA", "BBB"])
    pd.testing.assert_frame_equal(store.read("AAA", DIV, START, "2026-11-30"), bars, check_freq=False,
                                  check_names=False)
    assert len(vendor.calls_for("AAA")) == -(-len(bars) // 50)
    assert store.coverage(DIV, "BBB") is None and m.incomplete[f"{DIV}:BBB"].startswith(
        "not_fetched:incomplete_pages")


def test_truncation_is_detected_and_nothing_is_written(store, vendor, monkeypatch):
    alerts = []
    monkeypatch.setattr(ebs, "_alert", lambda t, msg: alerts.append(t))
    full = _seed(store, vendor)
    trunc = full.loc["2026-09-01":].copy()
    trunc.loc[:"2026-11-30", "Close"] *= 0.98  # forces a full refetch on the top-up
    vendor.set(DIV, "AAA", trunc)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    m = _ensure(store, ["AAA"], end="2026-12-01")
    cov = store.coverage(DIV, "AAA")
    assert cov.status == "vendor_truncated" and cov.covered_from == START and cov.last_bar == "2026-11-30"
    assert alerts == ["FMP history truncated"]
    assert not m.complete
    assert store.read("AAA", DIV, START, "2026-11-30")["Close"].equals(full.loc[:"2026-11-30", "Close"])


def test_backward_extension_checks_the_seam(store, vendor):
    older = make_bars("2026-03-02", "2026-11-30", seed=8)
    vendor.set(DIV, "AAA", older.loc[START:])
    _ensure(store, ["AAA"])
    vendor.set(DIV, "AAA", older)
    m = _ensure(store, ["AAA"], start="2026-03-01")
    assert m.complete, m.incomplete
    assert store.coverage(DIV, "AAA").covered_from == "2026-03-02"
    assert store.coverage(DIV, "AAA").history_exhausted == "2026-03-01"
    pd.testing.assert_frame_equal(store.read("AAA", DIV, "2026-03-01", "2026-11-30"), older,
                                  check_freq=False, check_names=False)


def test_a_seam_mismatch_refetches_on_todays_scale(store, vendor):
    older = make_bars("2026-03-02", "2026-11-30", seed=8)
    vendor.set(DIV, "AAA", older.loc[START:])
    _ensure(store, ["AAA"])
    rescaled = older.copy()
    rescaled[["Open", "High", "Low", "Close"]] *= 0.995
    vendor.set(DIV, "AAA", rescaled)
    m = _ensure(store, ["AAA"], start="2026-03-01")
    assert m.complete
    pd.testing.assert_series_equal(store.read("AAA", DIV, "2026-03-01", "2026-11-30")["Close"],
                                   rescaled["Close"], check_freq=False, check_names=False)


def test_need_ohlc_fills_ohlc_and_volume_on_close_only_rows(store, vendor):
    bars = make_bars(START, "2026-11-30", seed=9)
    close_only = bars.copy()
    close_only[["Open", "High", "Low", "Volume"]] = np.nan
    cov = ebs.Coverage(DIV, "AAA", covered_from=START, last_bar="2026-11-30", checked_through="2026-11-30",
                       adjustment_epoch="x", last_audit_utc=ebs._now_utc_iso(), source="pickle:t.pkl")
    with store._conn() as conn, store._tx(conn):
        store._insert_new(conn, DIV, "AAA", close_only, "2026-11-27T22:00:00+00:00")
        store._write_cov(conn, cov)
    vendor.set(DIV, "AAA", bars)
    assert not store.manifest(["AAA"], [DIV], START, "2026-11-30", need_ohlc=True).complete
    m = _ensure(store, ["AAA"], need_ohlc=True)
    assert m.complete, m.incomplete
    pd.testing.assert_frame_equal(store.read("AAA", DIV, START, "2026-11-30"), bars, check_freq=False,
                                  check_names=False)


def test_missing_volume_is_stored_as_null(store, vendor):
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-30", volume=False))
    _ensure(store, ["AAA"])
    with store._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM eod_bars WHERE volume IS NULL").fetchone()[0] > 0
        assert conn.execute("SELECT COUNT(*) FROM eod_bars WHERE volume = 0").fetchone()[0] == 0
    assert store.read("AAA", DIV, START, "2026-11-30")["Volume"].isna().all()


@pytest.mark.parametrize("hh,mm,expected_last", [(15, 59, "2026-11-23"), (16, 29, "2026-11-23"),
                                                 (16, 31, "2026-11-24")])
def test_no_partial_bar_is_stored(store, vendor, monkeypatch, hh, mm, expected_last):
    # The vendor already serves Tuesday 2026-11-24's (in-progress) bar; it is
    # final only from 16:30 ET.
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-24", seed=10))
    pin_clock(monkeypatch, et(2026, 11, 24, hh, mm))
    m = _ensure(store, ["AAA"], end="2026-11-24")
    assert store.coverage(DIV, "AAA").last_bar == expected_last
    assert m.end == expected_last
    with store._conn() as conn:
        assert conn.execute("SELECT MAX(date) FROM eod_bars").fetchone()[0] == expected_last


def test_half_day_bar_is_not_final_before_the_cutoff(store, vendor, monkeypatch):
    # 2026-11-27 (day after Thanksgiving) closes at 13:00; the cutoff stays 16:30.
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-27", seed=11))
    pin_clock(monkeypatch, et(2026, 11, 27, 14, 0))
    _ensure(store, ["AAA"], end="2026-11-27")
    assert store.coverage(DIV, "AAA").last_bar == "2026-11-25"
    pin_clock(monkeypatch, et(2026, 11, 27, 16, 31))
    _ensure(store, ["AAA"], end="2026-11-27")
    assert store.coverage(DIV, "AAA").last_bar == "2026-11-27"


def test_read_raises_only_when_not_checked_through_end_or_spy_lacks_the_end_bar(store, vendor, monkeypatch):
    vendor.set(DIV, "SPY", make_bars(START, "2026-11-25", seed=12))
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-25", seed=13))
    pin_clock(monkeypatch, et(2026, 12, 1, 2, 30))  # 11-30 is past: a missing bar on it is definite
    _ensure(store, ["SPY", "AAA"])
    assert store.read("AAA", DIV, START, "2026-11-30").index.max() == pd.Timestamp("2026-11-25")
    with pytest.raises(ebs.EodBarsUnavailable, match="no bar on 2026-11-30"):
        store.read("SPY", DIV, START, "2026-11-30")
    assert not store.read("SPY", DIV, START, "2026-11-25").empty
    pin_clock(monkeypatch, et(2026, 12, 2, 20))
    with pytest.raises(ebs.EodBarsUnavailable, match="checked only through"):
        store.read("AAA", DIV, START, "2026-12-02")
    with pytest.raises(ebs.EodBarsUnavailable, match="not in the bar store"):
        store.read("ZZZ", DIV, START, "2026-11-30")


def test_allow_fetch_false_makes_zero_calls(store, vendor):
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-30"))
    with pytest.raises(ebs.EodBarsUnavailable):
        store.read("AAA", DIV, START, "2026-11-30")
    with pytest.raises(ebs.EodBarsUnavailable):
        store.read_wide(["AAA"], DIV, START, "2026-11-30")
    assert vendor.calls == []
    got = store.read("AAA", DIV, START, "2026-11-30", allow_fetch=True, job=_job())
    assert len(got) and len(vendor.calls) == 1


def test_sixteen_threads_produce_one_fetch(store, vendor):
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-30"))
    vendor.delay = 0.2
    results = []

    def run():
        results.append(_ensure(store, ["AAA"]).complete)

    threads = [threading.Thread(target=run) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert results == [True] * 16
    assert len(vendor.calls) == 1


_CHILD = r"""
import sys, time
sys.path.insert(0, {root!r})
from pathlib import Path
from data import eod_bar_store as ebs
from tests._eod_bar_store_fakes import FakeVendor, make_bars, et
import data.fmp_client as fc
v = FakeVendor(delay=0.5)
v.set(ebs.RETURNS_VARIANT, "AAA", make_bars("2026-06-01", "2026-11-30"))
v.on_call = lambda c: open({count!r}, "a").write("x\n")
fc.historical_eod = v
ebs._now_et = lambda: et(2026, 11, 30, 20)
s = ebs.EodBarStore(db_path=Path({db!r}))
m = s.ensure(object(), ["AAA"], [ebs.RETURNS_VARIANT], "2026-06-01", "2026-11-30")
print("complete" if m.complete else "incomplete:" + str(m.incomplete))
"""


def test_two_processes_produce_one_fetch(tmp_path):
    root = str(Path(__file__).resolve().parent.parent)
    count = tmp_path / "count.txt"
    db = tmp_path / "bars.db"
    code = _CHILD.format(root=root, count=str(count), db=str(db))
    env = dict(os.environ, NO_VENV_REEXEC="1")
    procs = [subprocess.Popen([sys.executable, "-c", code], cwd=root, env=env,  # nosec B603
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
    outs = [p.communicate(timeout=120) for p in procs]
    assert all(p.returncode == 0 for p in procs), outs
    assert [o[0].strip() for o in outs] == ["complete", "complete"], outs
    assert count.read_text().count("x") == 1


def test_a_busy_lock_serves_stored_rows_and_leaves_checked_through(store, vendor, monkeypatch):
    _seed(store, vendor)
    store.lock_wait_seconds = 0.2
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    results: list = []
    with store._symbol_lock(DIV, "AAA") as got:
        assert got
        waiter = threading.Thread(target=lambda: results.append(_ensure(store, ["AAA"], end="2026-12-01")))
        waiter.start()
        waiter.join(10)
    m = results[0]
    assert m.outcomes[0].cause == "lock_busy" and not m.complete
    assert store.coverage(DIV, "AAA").checked_through == "2026-11-30"


def test_the_outage_stop_holds(store, vendor):
    for i, s in enumerate(["AAA", "BBB", "CCC", "DDD"]):
        vendor.set(DIV, s, make_bars(START, "2026-11-30", seed=20 + i))
    vendor.errors[(DIV, "BBB")] = fmp_client.FMPUnavailable("429", kind="http_429")
    m = _ensure(store, ["AAA", "BBB", "CCC", "DDD"])
    assert [c.symbol for c in vendor.calls] == ["AAA", "BBB"]
    causes = {o.symbol: o.cause for o in m.outcomes}
    assert causes == {"AAA": "ok", "BBB": "not_fetched:http_429", "CCC": "not_fetched:http_429",
                      "DDD": "not_fetched:http_429"}
    assert not m.complete


@pytest.mark.parametrize("exc,stops", [
    (fmp_client.FMPRequestSkipped("cap", cause="local_cap"), True),
    (fmp_client.FMPRequestSkipped("not admitted", cause="not_admitted"), True),
    (fmp_client.FMPRequestSkipped("value", cause="dead_param_value"), False),
    (fmp_client.FMPNotFound("404"), False),
    (fmp_client.FMPUnavailable("entitlement", kind="entitlement"), True),
])
def test_refusals_stop_the_job_and_symbol_errors_do_not(store, vendor, exc, stops):
    for s in ("AAA", "BBB"):
        vendor.set(DIV, s, make_bars(START, "2026-11-30"))
    vendor.errors[(DIV, "AAA")] = exc
    _ensure(store, ["AAA", "BBB"])
    assert [c.symbol for c in vendor.calls] == (["AAA"] if stops else ["AAA", "BBB"])


def test_weekly_audit_runs_once_a_week_and_refetches_on_mismatch(store, vendor, monkeypatch):
    full = make_bars("2026-01-02", "2026-12-08", seed=14)
    vendor.set(DIV, "AAA", full.loc[:"2026-11-30"])
    _ensure(store, ["AAA"], start="2026-01-02")
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    vendor.set(DIV, "AAA", full.loc[:"2026-12-01"])
    n = len(vendor.calls)
    _ensure(store, ["AAA"], start="2026-01-02", end="2026-12-01")
    assert len(vendor.calls) == n + 1  # top-up only: audited at the cold fetch
    pin_clock(monkeypatch, et(2026, 12, 8, 20))
    old = full.copy()
    old.loc[:"2026-11-20", "Close"] *= 1.0001  # a revision of all history older than the top-up overlap
    vendor.set(DIV, "AAA", old)
    n = len(vendor.calls)
    m = _ensure(store, ["AAA"], start="2026-01-02", end="2026-12-08")
    assert m.complete
    steps = [(c.from_date, c.to_date) for c in vendor.calls[n:]]
    assert len(steps) == 3  # the top-up (overlap unchanged), the 20-bar audit, the full refetch
    assert len(make_bars(steps[1][0], steps[1][1])) == ebs.AUDIT_WINDOW_BARS
    assert steps[2] == ("2026-01-02", "2026-12-08")
    pd.testing.assert_series_equal(store.read("AAA", DIV, "2026-01-02", "2026-12-08")["Close"], old["Close"],
                                   check_freq=False, check_names=False)
    n = len(vendor.calls)
    pin_clock(monkeypatch, et(2026, 12, 8, 21))
    _ensure(store, ["AAA"], start="2026-01-02", end="2026-12-08")
    assert len(vendor.calls) == n  # audited: nothing more this week


def test_a_refetch_by_a_job_pinned_to_a_past_end_keeps_the_newer_bars(store, vendor, monkeypatch):
    full = make_bars("2026-01-02", "2026-12-08", seed=14)
    vendor.set(DIV, "AAA", full)
    pin_clock(monkeypatch, et(2026, 12, 8, 20))
    _ensure(store, ["AAA"], start="2026-01-02", end="2026-12-08")
    revised = full.copy()
    revised["Close"] *= 1.0001
    vendor.set(DIV, "AAA", revised)
    pin_clock(monkeypatch, et(2026, 12, 16, 20))  # the weekly audit is due
    _ensure(store, ["AAA"], start="2026-01-02", end="2026-11-02")
    assert store.coverage(DIV, "AAA").checked_through == "2026-12-08"
    pd.testing.assert_series_equal(store.read("AAA", DIV, "2026-01-02", "2026-12-08")["Close"], revised["Close"],
                                   check_freq=False, check_names=False)


def test_mismatch_rate_above_twenty_percent_alerts(store, vendor, monkeypatch):
    alerts = []
    monkeypatch.setattr(ebs, "_alert", lambda t, msg: alerts.append(t))
    syms = [f"S{i:02d}" for i in range(25)]
    fulls = {}
    for i, s in enumerate(syms):
        fulls[s] = make_bars(START, "2026-12-01", seed=100 + i)
        vendor.set(DIV, s, fulls[s].loc[:"2026-11-30"])
    _ensure(store, syms)
    for i, s in enumerate(syms):
        f = fulls[s].copy()
        if i < 8:
            f.loc[:"2026-11-30", "Close"] *= 0.99
        vendor.set(DIV, s, f)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    _ensure(store, syms, end="2026-12-01")
    assert alerts == ["FMP bar mismatch rate high"]
    assert store.status()["mismatch_rate"][-1]["mismatched"] == 8


def _revise_and_top_up(store, vendor, monkeypatch, n_newest, n_history):
    """25 symbols: ``n_newest`` get a newest-bar-only revision (rule 1's
    upsert), the next ``n_history`` a revision of older history (a full
    refetch); returns the alert messages of the top-up job."""
    alerts = []
    monkeypatch.setattr(ebs, "_alert", lambda t, msg: alerts.append(msg))
    syms = [f"S{i:02d}" for i in range(25)]
    fulls = {}
    for i, s in enumerate(syms):
        fulls[s] = make_bars(START, "2026-12-01", seed=200 + i)
        vendor.set(DIV, s, fulls[s].loc[:"2026-11-30"])
    _ensure(store, syms)
    for i, s in enumerate(syms):
        f = fulls[s].copy()
        if i < n_newest:
            f.loc["2026-11-30", "Close"] += 0.01
        elif i < n_newest + n_history:
            f.loc[:"2026-11-30", "Close"] *= 0.99
        vendor.set(DIV, s, f)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    _ensure(store, syms, end="2026-12-01")
    return alerts


def test_newest_bar_only_revisions_do_not_trip_the_mismatch_alert(store, vendor, monkeypatch):
    # 2026-12-06..12: ~99% of mismatches were rule 1's newest-bar upsert and
    # alone pushed the raw rate to 28-69% every night, a false alarm.
    alerts = _revise_and_top_up(store, vendor, monkeypatch, n_newest=20, n_history=0)
    assert alerts == []
    day = store.status()["mismatch_rate"][-1]
    assert day["mismatched"] == 20  # the raw count is still recorded
    assert store.status()["mismatch_patterns"] == {"newest_only": 20}


def test_history_revisions_still_alert_alongside_newest_bar_ones(store, vendor, monkeypatch):
    alerts = _revise_and_top_up(store, vendor, monkeypatch, n_newest=10, n_history=6)
    assert len(alerts) == 1
    assert "6 of 25 compares needed a full refetch" in alerts[0]
    assert "10 newest-bar-only revisions not counted" in alerts[0]


def test_a_dropped_newest_bar_counts_although_its_pattern_is_newest_only(store, vendor, monkeypatch):
    # FMP no longer returning the newest stored bar is pattern ``newest_only``
    # but not a late revision: the store refetches in full, so the alert
    # counts it (it keys on the action, not on the pattern).
    alerts = []
    monkeypatch.setattr(ebs, "_alert", lambda t, msg: alerts.append(msg))
    syms = [f"S{i:02d}" for i in range(25)]
    fulls = {}
    for i, s in enumerate(syms):
        fulls[s] = make_bars(START, "2026-12-01", seed=300 + i)
        vendor.set(DIV, s, fulls[s].loc[:"2026-11-30"])
    _ensure(store, syms)
    for i, s in enumerate(syms):
        f = fulls[s].copy()
        if i < 6:
            f = f.drop(pd.Timestamp("2026-11-30"))
        elif i < 20:
            f.loc["2026-11-30", "Close"] += 0.01
        vendor.set(DIV, s, f)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    _ensure(store, syms, end="2026-12-01")
    assert len(alerts) == 1
    assert "6 of 25 compares needed a full refetch" in alerts[0]
    assert "14 newest-bar-only revisions not counted" in alerts[0]
    assert store.status()["mismatch_patterns"] == {"newest_only": 20}


def test_a_one_bar_overlap_rescale_is_a_full_refetch_not_an_upsert(store, vendor, monkeypatch):
    # A name with a gap (halted) has one stored bar in the top-up overlap: a
    # rescale of its whole history then looks like a newest-bar-only change.
    # Upserting that bar alone would leave the older bars on the old scale.
    full = make_bars(START, "2026-12-01", seed=7)
    gap = full.drop(full.loc["2026-11-16":"2026-11-27"].index)  # wider than the 5-session overlap
    vendor.set(DIV, "AAA", gap.loc[:"2026-11-30"])
    _ensure(store, ["AAA"])
    rescaled = gap.copy()
    rescaled[["Open", "High", "Low", "Close"]] *= 0.99
    vendor.set(DIV, "AAA", rescaled)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    epoch = store.coverage(DIV, "AAA").adjustment_epoch
    _ensure(store, ["AAA"], end="2026-12-01")
    got = store.read("AAA", DIV, START, "2026-12-01")
    pd.testing.assert_series_equal(got["Close"], rescaled["Close"], check_freq=False, check_names=False)
    assert store.coverage(DIV, "AAA").adjustment_epoch != epoch


def test_newest_bar_revision_size_is_logged_not_alerted(store, vendor, monkeypatch, caplog):
    full = _seed(store, vendor)
    revised = full.copy()
    old_close = float(full.loc["2026-11-30", "Close"])
    revised.loc["2026-11-30", "Close"] = old_close * 1.02
    vendor.set(DIV, "AAA", revised)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    with caplog.at_level("INFO", logger="data.eod_bar_store"):
        _ensure(store, ["AAA"], end="2026-12-01")
    lines = [r.getMessage() for r in caplog.records if "newest-bar revisions upserted" in r.getMessage()]
    assert len(lines) == 1
    assert "1 newest-bar revisions upserted" in lines[0]
    assert "largest Close change 2.0000% (AAA dividend-adjusted 2026-11-30)" in lines[0]


def test_history_revisions_at_or_below_the_threshold_do_not_alert(store, vendor, monkeypatch):
    # 5 of 25 = 20%, not above 20%, even with 15 newest-bar revisions on top.
    assert _revise_and_top_up(store, vendor, monkeypatch, n_newest=15, n_history=5) == []


def test_admission_prefix_and_refusal_with_the_fake_ledger(store, vendor, monkeypatch):
    for s_ in ("SPY", "AAA", "BBB"):
        vendor.set(DIV, s_, make_bars(START, "2026-11-30"))
    usage = install_fake_usage(monkeypatch, FakeUsage(refuse="bulk jobs run 20:00-04:00 ET"))
    m = store.run_job("t", ["SPY", "AAA", "BBB"], [DIV], START, "2026-11-30")
    assert m.refused == "bulk jobs run 20:00-04:00 ET" and m.job.refused and vendor.calls == []
    usage.refuse, usage.admit_prefix = None, 2
    m = store.run_job("t", ["SPY", "AAA", "BBB"], [DIV], START, "2026-11-30")
    assert m.admitted == 2 and not m.complete and set(m.incomplete) == {f"{DIV}:BBB"}
    assert [c.symbol for c in vendor.calls] == ["SPY", "AAA"] and usage.jobs[-1].closed
    name, est, allowance, force = usage.requests[-1]
    assert [s_ for s_, _ in est] == ["SPY", "AAA", "BBB"] and allowance == ebs.REFETCH_ALLOWANCE_MB and not force
    from data import fmp_usage

    assert est[0][1] == fmp_usage.estimate_eod_bytes(START, "2026-11-30")  # the ledger's own estimator
    usage.admit_prefix = None
    m = store.run_job("t", ["SPY", "AAA", "BBB"], [DIV], START, "2026-11-30", force=True)
    assert m.complete and [c.symbol for c in vendor.calls] == ["SPY", "AAA", "BBB"]  # resumed: no refetch
    assert usage.requests[-1][3] is True
    assert [s_ for s_, b in usage.requests[-1][1] if b > 0] == ["BBB"]


def test_the_real_ledger_refuses_without_an_anchor_and_admits_a_prefix(store, vendor, monkeypatch):
    """PR 2a's real ``fmp_usage.admit`` on the isolated per-test ledger."""
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo

    from settings import settings
    from tests._eod_bar_store_fakes import metered_ledger

    for s_ in ("SPY", "AAA", "BBB"):
        vendor.set(DIV, s_, make_bars("2016-01-04", "2026-11-30", seed=9))
    saturday = _dt(2026, 12, 5, 21, 0, tzinfo=ZoneInfo("America/New_York"))
    metered_ledger(monkeypatch, saturday, anchor=False)
    m = store.run_job("t", ["SPY", "AAA", "BBB"], [DIV], "2016-01-04", "2026-11-30")
    assert m.refused and m.job.refused and not m.job.admitted and vendor.calls == []
    metered_ledger(monkeypatch, saturday, anchor=True)
    one = ebs._estimate_bytes("2016-01-04", "2026-11-30")
    monkeypatch.setattr(settings, "FMP_BULK_DAILY_BUDGET_MB", (2 * one) / 1e6 + ebs.REFETCH_ALLOWANCE_MB + 0.01)
    m = store.run_job("t", ["SPY", "AAA", "BBB"], [DIV], "2016-01-04", "2026-11-30")
    assert m.job.admitted == ["SPY", "AAA"] and not m.job.complete and m.job.closed
    assert set(m.incomplete) == {f"{DIV}:BBB"} and {c.symbol for c in vendor.calls} == {"SPY", "AAA"}
    assert all(c.job is m.job for c in vendor.calls)


def test_estimate_orders_spy_then_pending_then_free_then_rest(store, vendor):
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-30"))
    _ensure(store, ["AAA"])
    est = store.estimate(["ZZZ", "AAA", "SPY"], [DIV], START, "2026-11-30")
    assert [s for s, _ in est] == ["SPY", "AAA", "ZZZ"]
    assert dict(est)["AAA"] == 0 and dict(est)["ZZZ"] > 0


def test_read_wide_matches_reads(store, vendor, monkeypatch):
    pin_clock(monkeypatch, et(2026, 12, 1, 2, 30))  # 11-30 is past: EMPTY's empty answer is definite
    for i, s in enumerate(["SPY", "AAA", "BBB"]):
        vendor.set(DIV, s, make_bars(START, "2026-11-30", seed=30 + i))
    vendor.set(DIV, "EMPTY", make_bars(START, "2026-11-30").iloc[:0])
    _ensure(store, ["SPY", "AAA", "BBB", "EMPTY"])
    wide = store.read_wide(["SPY", "AAA", "BBB", "EMPTY"], DIV, START, "2026-11-30")
    assert list(wide.columns) == ["SPY", "AAA", "BBB"]
    for s in ("SPY", "AAA", "BBB"):
        pd.testing.assert_series_equal(wide[s], store.read(s, DIV, START, "2026-11-30")["Close"],
                                       check_freq=False, check_names=False)


def test_nothing_is_written_under_the_real_local_data_root(tmp_path):
    from settings import settings

    store = ebs.get_store()
    assert store.db_path is not None
    real = Path("~/.stockpy_local").expanduser().resolve()
    assert real not in store.db_path.resolve().parents
    assert store.db_path.name == "pytest_isolated_fmp_eod_bars.db"
    assert store.locks_dir.parent == store.db_path.parent
    assert Path(settings.LOCAL_DATA_ROOT).resolve() != real


def test_resolver_is_the_sibling_file_and_never_the_main_db(monkeypatch, tmp_path):
    import db_config
    from settings import settings

    monkeypatch.setattr(settings, "LOCAL_DATA_ROOT", tmp_path)
    url, reason = db_config.resolve_eod_bar_store_url(main_url=f"sqlite:///{tmp_path / 'quant_platform.db'}")
    assert reason is None and url == f"sqlite:///{tmp_path / 'fmp_eod_bars.db'}"
    url, reason = db_config.resolve_eod_bar_store_url(main_url=f"sqlite:///{tmp_path / 'fmp_eod_bars.db'}")
    assert url is None and "main database" in reason
    url, reason = db_config.resolve_eod_bar_store_url(main_url="postgresql://u:p@h/db")
    assert url is not None and reason is None


def test_light_variant_is_refused(store):
    with pytest.raises(ValueError):
        store.ensure(_job(), ["AAA"], ["light"], START, "2026-11-30")


def test_disabled_store_is_a_metered_pass_through(monkeypatch, vendor, usage):
    from settings import settings

    monkeypatch.setattr(settings, "EOD_BAR_STORE_ENABLED", False, raising=False)
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-30"))
    res = ebs.load_frames("t", ["AAA"], DIV, START, "2026-11-30")
    assert res.passthrough and list(res.frames) == ["AAA"] and usage.jobs[-1].closed
    assert ebs.get_store().coverage(DIV, "AAA") is None


def test_run_job_builds_the_manifest_once(store, vendor, usage, monkeypatch):
    """Batch review 28 br001: run_job used ensure() (which built a manifest) and
    then built its own; the store was scanned twice per job."""
    vendor.set(DIV, "SPY", make_bars(START, "2026-11-30", seed=1))
    calls = []
    real = store._manifest

    def spy(*a, **kw):
        calls.append(1)
        return real(*a, **kw)

    monkeypatch.setattr(store, "_manifest", spy)
    m = store.run_job("t", ["SPY"], [DIV], START, "2026-11-30")
    assert m.complete and m.requests == 1
    assert len(calls) == 1


def test_run_job_maps_an_unreadable_store_like_ensure(store, vendor, usage, monkeypatch):
    import sqlite3

    vendor.set(DIV, "SPY", make_bars(START, "2026-11-30", seed=1))

    def boom(*a, **kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "_manifest", boom)
    with pytest.raises(ebs.EodBarsUnavailable):
        store.run_job("t", ["SPY"], [DIV], START, "2026-11-30")
