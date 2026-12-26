"""The price-jump check inside ``data/eod_bar_store.py`` jobs (warn only): what is
recorded, what alerts, and that it never touches bars, manifests or FMP requests
(docs/FMP_INTEGRATION.md section 33). Offline: ``tests._eod_bar_store_fakes``."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pandas as pd
import pytest

from data import eod_bar_store as ebs
from data import eod_jump_check as jc
from tests._eod_bar_store_fakes import et, install_fake_usage, install_fake_vendor, pin_clock, sessions

DIV, RAW = ebs.RETURNS_VARIANT, ebs.UNIVERSE_VARIANT
START, END = "2026-01-02", "2026-11-30"
NEXT = "2026-12-01"
OLD_DAY, NEW_DAY = "2026-07-01", "2026-11-20"


def _bars(end=NEXT, jump=None, factor=1.4, price=50.0, shares=2_000_000.0):
    """Flat bars; from ``jump`` on, closes are ``factor`` times higher."""
    idx = sessions(START, end)
    c = pd.Series(price, idx)
    if jump:
        c[idx >= pd.Timestamp(jump)] *= factor
    df = pd.DataFrame({"Open": c, "High": c, "Low": c, "Close": c, "Volume": shares}, index=idx)
    df.index.name = "date"
    return df


@pytest.fixture
def lab(tmp_path, monkeypatch):
    pin_clock(monkeypatch, et(2026, 12, 1, 2, 30))
    alerts = []
    monkeypatch.setattr(ebs, "_alert", lambda title, message: alerts.append((title, message)))
    vendor = install_fake_vendor(monkeypatch)
    install_fake_usage(monkeypatch)

    class Lab:
        store = ebs.EodBarStore(db_path=tmp_path / "bars.db")
        path = tmp_path / "bars.db"

        def put(self, sym, adj_jump=None, **kw):
            vendor.set(DIV, sym, _bars(jump=adj_jump, **kw))
            vendor.set(RAW, sym, _bars(**{k: v for k, v in kw.items() if k != "factor"}))

        def job(self, *syms, end=END):
            return self.store.run_job("lab", ["SPY", *syms], [DIV, RAW], START, end)

        def next_day(self):
            pin_clock(monkeypatch, et(2026, 12, 2, 2, 30))

        def rows(self):
            return {(c["symbol"], c["date"]): c
                    for c in self.store.price_jump_cases(open_liquid_only=False)}

    out = Lab()
    out.vendor, out.alerts, out.monkeypatch = vendor, alerts, monkeypatch
    out.put("SPY")
    return out


def _forget_checks(path):
    """The store as it was before this feature: bars, no check tables' rows."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DELETE FROM eod_jump_log")
        conn.execute("DELETE FROM eod_jump_checked")
        conn.commit()


def test_the_first_check_of_stored_history_is_a_silent_baseline(lab, caplog):
    lab.put("AAA", OLD_DAY)
    lab.put("BBB", NEW_DAY)  # even a recent case: nothing alerts on the first run
    lab.job("AAA", "BBB")
    _forget_checks(lab.path)
    lab.alerts.clear()
    lab.next_day()
    with caplog.at_level("INFO", logger="data.eod_bar_store"):
        assert lab.job("AAA", "BBB", end=NEXT).complete
    assert set(lab.rows()) == {("AAA", OLD_DAY), ("BBB", NEW_DAY)}
    assert not lab.alerts
    assert sum("price-jump baseline: 3 symbol(s)" in r.getMessage() for r in caplog.records) == 1


def test_a_newly_added_symbol_alerts_only_on_a_recent_case(lab):
    lab.put("AAA", OLD_DAY)
    lab.put("BBB", NEW_DAY)
    lab.job("AAA", "BBB")
    rows = lab.rows()
    assert rows[("AAA", OLD_DAY)]["alerted"] == 0 and rows[("BBB", NEW_DAY)]["alerted"] == 1
    assert len(lab.alerts) == 1
    assert f"BBB {NEW_DAY}" in lab.alerts[0][1] and "AAA" not in lab.alerts[0][1]


def test_a_new_case_in_a_top_up_alerts_once(lab):
    lab.put("AAA", NEXT)
    lab.job("AAA")
    assert not lab.alerts and not lab.rows()
    lab.next_day()
    lab.job("AAA", end=NEXT)
    assert len(lab.alerts) == 1 and lab.rows()[("AAA", NEXT)]["alerted"] == 1
    lab.put("AAA", NEXT, end="2026-12-02")
    lab.put("SPY", end="2026-12-02")
    pin_clock(lab.monkeypatch, et(2026, 12, 3, 2, 30))
    lab.job("AAA", end="2026-12-02")  # checked again: still flagged, no second alert
    assert len(lab.alerts) == 1 and len(lab.rows()) == 1


def test_a_factor_applied_later_to_old_bars_is_found_in_the_refetch(lab):
    """FMP rescales history days later: the whole history is checked again, and an old day alerts."""
    lab.put("AAA")
    lab.job("AAA")
    lab.vendor.set(DIV, "AAA", _bars(jump=OLD_DAY))
    lab.next_day()
    lab.job("AAA", end=NEXT)
    assert lab.rows()[("AAA", OLD_DAY)]["alerted"] == 1 and len(lab.alerts) == 1


def test_a_case_is_resolved_after_a_clean_refetch_reopened_silently_and_never_deleted(lab):
    lab.put("AAA", NEW_DAY)
    lab.job("AAA")
    lab.vendor.set(DIV, "AAA", _bars())
    lab.next_day()
    lab.job("AAA", end=NEXT)
    assert lab.rows()[("AAA", NEW_DAY)]["resolved_utc"] is not None
    assert lab.store.price_jump_cases() == []
    lab.put("AAA", NEW_DAY, end="2026-12-02")
    lab.put("SPY", end="2026-12-02")
    pin_clock(lab.monkeypatch, et(2026, 12, 3, 2, 30))
    lab.job("AAA", end="2026-12-02")
    assert lab.rows()[("AAA", NEW_DAY)]["resolved_utc"] is None
    assert len(lab.alerts) == 1


def test_a_day_that_can_no_longer_be_measured_stays_open(lab):
    lab.put("AAA", NEW_DAY)
    lab.job("AAA")
    lab.vendor.set(DIV, "AAA", _bars().drop(pd.Timestamp(NEW_DAY)))
    lab.next_day()
    lab.job("AAA", end=NEXT)
    assert lab.rows()[("AAA", NEW_DAY)]["resolved_utc"] is None


def test_an_illiquid_case_is_recorded_without_an_alert(lab):
    lab.put("AAA", NEW_DAY, shares=1_000.0)
    lab.job("AAA")
    row = lab.rows()[("AAA", NEW_DAY)]
    assert (row["liquid"], row["alerted"]) == (0, 0) and not lab.alerts
    assert lab.store.price_jump_cases() == []


def test_the_check_follows_the_last_shared_bar_when_one_variant_lags(lab):
    """A job on the adjusted variant alone must not let a day slip past the 30-session tail."""
    lab.put("AAA", "2026-09-01")
    early = "2026-08-20"
    pin_clock(lab.monkeypatch, et(2026, 8, 21, 2, 30))
    lab.job("AAA", end=early)
    pin_clock(lab.monkeypatch, et(2026, 12, 1, 2, 30))
    lab.store.run_job("adj-only", ["AAA"], [DIV], START, END)
    assert not lab.rows()  # the as-traded side is missing: not measured, not clean
    lab.job("AAA")
    assert ("AAA", "2026-09-01") in lab.rows()


def test_the_job_is_identical_with_the_check_broken(lab, tmp_path, caplog):
    lab.put("AAA", NEW_DAY)
    good = lab.job("AAA")
    n_calls = len(lab.vendor.calls)

    def dump(path):
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute("SELECT variant, symbol, date, open, high, low, close, volume FROM eod_bars "
                                "ORDER BY 1, 2, 3").fetchall()

    lab.monkeypatch.setattr(jc, "find_mismatches", lambda *a: 1 / 0)
    other = ebs.EodBarStore(db_path=tmp_path / "other.db")
    with caplog.at_level("WARNING", logger="data.eod_bar_store"):
        bad = other.run_job("lab", ["SPY", "AAA"], [DIV, RAW], START, END)
    assert bad.complete and good.complete
    assert (bad.last_bars, bad.incomplete, bad.requests) == (good.last_bars, good.incomplete, good.requests)
    assert len(lab.vendor.calls) == 2 * n_calls
    assert dump(lab.path) == dump(tmp_path / "other.db")
    warned = [r for r in caplog.records if "price-jump check skipped" in r.getMessage()]
    assert len(warned) == 1 and "2 symbol(s)" in warned[0].getMessage()


def test_the_check_leaves_the_manifest_hash_alone(lab):
    lab.put("AAA", NEW_DAY)
    sha = lab.job("AAA").manifest_sha
    _forget_checks(lab.path)
    ctx = ebs._JobContext(job=None, name="x", now_et=et(2026, 12, 1, 2, 30), end=END, refetch_allowance=0)
    ctx.touch("AAA")
    lab.store._check_price_jumps(ctx)
    assert ("AAA", NEW_DAY) in lab.rows()
    assert lab.store.manifest(["SPY", "AAA"], [DIV, RAW], START, END).manifest_sha == sha


def test_one_failing_symbol_does_not_stop_the_others(lab, caplog):
    lab.put("AAA", NEW_DAY)
    lab.put("BBB", NEW_DAY)
    real = ebs.EodBarStore._check_symbol_jumps

    def flaky(self, conn, ctx, sym, recent):
        if sym == "AAA":
            raise RuntimeError("boom")
        return real(self, conn, ctx, sym, recent)

    lab.monkeypatch.setattr(ebs.EodBarStore, "_check_symbol_jumps", flaky)
    with caplog.at_level("WARNING", logger="data.eod_bar_store"):
        assert lab.job("AAA", "BBB").complete
    assert set(lab.rows()) == {("BBB", NEW_DAY)}
    assert any("AAA (RuntimeError: boom)" in r.getMessage() for r in caplog.records)


def test_the_report_reads_a_read_only_file_and_never_creates_one(lab, capsys, tmp_path):
    lab.put("AAA", NEW_DAY)
    lab.put("BBB", NEW_DAY, shares=1_000.0)
    lab.job("AAA", "BBB")
    lab.monkeypatch.setattr(ebs, "get_store", lambda: lab.store)
    before = lab.path.stat().st_mtime_ns
    lab.path.chmod(0o444)
    try:
        assert ebs.main(["jump-report", "--json"]) == 0
        assert [c["symbol"] for c in json.loads(capsys.readouterr().out)["cases"]] == ["AAA"]
        assert ebs.main(["jump-report", "--all"]) == 0
        text = capsys.readouterr().out
        assert "AAA" in text and "BBB" in text and "not liquid" in text
        assert ebs.main(["jump-report", "--since", "2026-11-23", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["cases"] == []
    finally:
        lab.path.chmod(0o644)
    assert lab.path.stat().st_mtime_ns == before
    missing = tmp_path / "none.db"
    lab.monkeypatch.setattr(ebs, "get_store", lambda: ebs.EodBarStore(db_path=missing))
    assert ebs.main(["jump-report"]) == 1
    assert not missing.exists()


def test_the_report_on_a_store_from_before_the_check_is_empty(tmp_path):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.commit()
    assert ebs.EodBarStore(db_path=path).price_jump_cases() == []
    assert ebs.EodBarStore(db_path=path).price_jump_coverage()["checked"] == 0


def _day(lab, day):
    """Extend SPY's vendor history and move the clock to the night after ``day``."""
    lab.put("SPY", end=day)
    nxt = pd.Timestamp(day) + pd.Timedelta(days=1)
    pin_clock(lab.monkeypatch, et(nxt.year, nxt.month, nxt.day, 2, 30))


def test_a_failed_check_after_a_full_refetch_is_made_up_by_the_next_top_up(lab):
    lab.put("AAA")
    lab.job("AAA")
    lab.vendor.set(DIV, "AAA", _bars(jump=OLD_DAY))
    lab.next_day()
    with lab.monkeypatch.context() as m:
        m.setattr(jc, "find_mismatches", lambda *a: 1 / 0)
        assert lab.job("AAA", end=NEXT).complete
    assert not lab.rows()
    lab.put("AAA", OLD_DAY, end="2026-12-02")
    _day(lab, "2026-12-02")
    lab.job("AAA", end="2026-12-02")
    assert lab.rows()[("AAA", OLD_DAY)]["alerted"] == 1 and len(lab.alerts) == 1


def test_a_new_symbol_whose_first_check_failed_still_alerts_its_recent_case(lab):
    lab.put("AAA", NEW_DAY)
    with lab.monkeypatch.context() as m:
        m.setattr(jc, "find_mismatches", lambda *a: 1 / 0)
        assert lab.job("AAA").complete
    assert lab.store.price_jump_coverage()["pending"] == 2  # AAA and SPY
    lab.put("AAA", NEW_DAY)
    lab.next_day()
    lab.job("AAA", end=NEXT)
    assert lab.rows()[("AAA", NEW_DAY)]["alerted"] == 1 and len(lab.alerts) == 1
    assert lab.store.price_jump_coverage()["pending"] == 0


def test_an_interrupted_push_is_sent_by_the_next_job_once(lab):
    lab.put("AAA", NEW_DAY)

    def killed(*a):
        raise KeyboardInterrupt

    with lab.monkeypatch.context() as m:
        m.setattr(ebs, "_alert", killed)
        with pytest.raises(KeyboardInterrupt):
            lab.job("AAA")
    assert lab.rows()[("AAA", NEW_DAY)]["alerted"] == 0
    lab.next_day()
    lab.job("AAA", end=NEXT)
    assert len(lab.alerts) == 1 and f"AAA {NEW_DAY}" in lab.alerts[0][1]
    assert lab.rows()[("AAA", NEW_DAY)]["alerted"] == 1
    lab.put("AAA", NEW_DAY, end="2026-12-02")
    _day(lab, "2026-12-02")
    lab.job("AAA", end="2026-12-02")
    assert len(lab.alerts) == 1


def test_a_held_write_lock_stops_the_check_at_the_first_symbol(lab, caplog):
    lab.put("AAA", NEW_DAY)
    lab.put("BBB", NEW_DAY)
    real_check = ebs.EodBarStore._check_price_jumps
    real_symbol = ebs.EodBarStore._check_symbol_jumps
    tried = []

    def locked(self, ctx):  # the bars are written; another writer then holds the database
        with closing(sqlite3.connect(lab.path, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")
            try:
                real_check(self, ctx)
            finally:
                other.execute("ROLLBACK")

    def counted(self, conn, ctx, sym, recent):
        tried.append(sym)
        return real_symbol(self, conn, ctx, sym, recent)

    with lab.monkeypatch.context() as m:
        m.setattr(ebs, "BUSY_TIMEOUT_MS", 50)
        m.setattr(ebs.EodBarStore, "_check_price_jumps", locked)
        m.setattr(ebs.EodBarStore, "_check_symbol_jumps", counted)
        with caplog.at_level("WARNING", logger="data.eod_bar_store"):
            assert lab.job("AAA", "BBB").complete
    assert tried == ["SPY"] and not lab.rows()
    warned = [r.getMessage() for r in caplog.records if "price-jump check" in r.getMessage()]
    assert len(warned) == 1 and "3 symbol(s) left" in warned[0]
    lab.put("AAA", NEW_DAY)
    lab.put("BBB", NEW_DAY)
    lab.next_day()
    lab.job("AAA", "BBB", end=NEXT)
    assert set(lab.rows()) == {("AAA", NEW_DAY), ("BBB", NEW_DAY)} and len(lab.alerts) == 1
    cov = lab.store.price_jump_coverage()
    assert (cov["checked"], cov["pending"]) == (3, 0)


def test_the_report_says_how_much_was_checked(lab, capsys, tmp_path):
    old = tmp_path / "old.db"
    with closing(sqlite3.connect(old)) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.commit()
    with lab.monkeypatch.context() as m:
        m.setattr(ebs, "get_store", lambda: ebs.EodBarStore(db_path=old))
        assert ebs.main(["jump-report"]) == 0
        assert capsys.readouterr().out.strip() == "not checked yet"
    early = "2026-01-20"  # too few sessions before it to measure liquidity
    lab.put("AAA", early)
    lab.put("BBB", NEW_DAY)
    lab.job("AAA", "BBB")
    lab.monkeypatch.setattr(ebs, "get_store", lambda: lab.store)
    assert ebs.main(["jump-report"]) == 0
    first = capsys.readouterr().out.splitlines()[0]
    assert first.startswith("3 symbol(s) checked, latest ")
    assert first.endswith("; 1 open case(s) with liquidity not measured (--all)")
    assert ebs.main(["jump-report", "--all", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["coverage"]["checked"] == 3 and out["coverage"]["open_unmeasured"] == 1
    assert [c["date"] for c in out["cases"]] == [NEW_DAY, early]  # newest first


def test_an_ohlc_fill_marks_the_symbol_for_a_whole_history_check(lab):
    lab.put("AAA")
    lab.job("AAA")
    with closing(sqlite3.connect(lab.path)) as conn:  # Close-only rows, as a seeded store holds
        conn.execute("UPDATE eod_bars SET open = NULL, high = NULL, low = NULL WHERE symbol = 'AAA'")
        conn.execute("UPDATE eod_coverage SET ohlc_from = NULL WHERE symbol = 'AAA'")
        conn.commit()
    with lab.monkeypatch.context() as m:
        m.setattr(jc, "find_mismatches", lambda *a: 1 / 0)
        lab.store.run_job("fill", ["AAA"], [DIV, RAW], START, END, need_ohlc=True)
    with closing(sqlite3.connect(lab.path)) as conn:
        assert jc.check_state(conn, "AAA")[1] == "whole"


def test_price_check_note_names_only_the_targets_open_liquid_cases(lab):
    from scripts import lab_sleeve_build as sb

    lab.put("AAA", NEW_DAY)
    lab.put("BBB", NEW_DAY)
    lab.job("AAA", "BBB")
    lab.monkeypatch.setattr(ebs, "get_store", lambda: lab.store)
    assert sb.price_check_note({"AAA", "SPY"}, END) == f"; check prices: AAA ({NEW_DAY})"
    assert sb.price_check_note({"SPY"}, END) == "" and sb.price_check_note(set(), END) == ""
    # Too old to matter to any look-back.
    assert sb.price_check_note({"AAA"}, "2028-06-01") == ""

    def broken(*a, **k):
        raise sqlite3.OperationalError("locked")

    lab.monkeypatch.setattr(lab.store, "price_jump_cases", broken)
    assert sb.price_check_note({"AAA"}, END) == ""
