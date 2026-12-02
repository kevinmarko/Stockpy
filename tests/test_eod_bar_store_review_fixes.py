"""Regression tests for the PR 2b batch-review findings (a)-(l) on the FMP
bar store (``data/eod_bar_store.py``) and its job runners. Offline: fake FMP
at one page, the PR 2a ledger faked or real on the isolated root."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timezone

import pandas as pd
import pytest

from data import eod_bar_store as ebs
from data import fmp_client
from scripts import lab_backtest as bt
from tests._eod_bar_store_fakes import (
    FakeUsage,
    et,
    install_fake_usage,
    install_fake_vendor,
    make_bars,
    pin_clock,
)

DIV, RAW = ebs.RETURNS_VARIANT, ebs.UNIVERSE_VARIANT
START = "2026-06-01"


@pytest.fixture
def vendor(monkeypatch):
    return install_fake_vendor(monkeypatch)


@pytest.fixture
def store(tmp_path):
    return ebs.EodBarStore(db_path=tmp_path / "bars.db")


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    pin_clock(monkeypatch, et(2026, 11, 30, 20))


def _ensure(store, syms, end="2026-11-30", **kw):
    return store.ensure(object(), list(syms), [DIV], START, end, **kw)


# -- (a) a store error never escapes ------------------------------------------

def test_a_store_error_in_ensure_stops_the_job_with_an_incomplete_manifest(store, vendor, monkeypatch):
    for s in ("AAA", "BBB", "CCC"):
        vendor.set(DIV, s, make_bars(START, "2026-11-30"))
    real = store._ensure_one

    def busy(ctx, variant, sym, *a, **k):
        if sym == "BBB":
            raise sqlite3.OperationalError("database is locked")
        return real(ctx, variant, sym, *a, **k)

    monkeypatch.setattr(store, "_ensure_one", busy)
    m = _ensure(store, ["AAA", "BBB", "CCC"])
    causes = {o.symbol: o.cause for o in m.outcomes}
    assert causes == {"AAA": "ok", "BBB": "not_fetched:store_error:OperationalError",
                      "CCC": "not_fetched:store_error:OperationalError"}
    assert not m.complete and [c.symbol for c in vendor.calls] == ["AAA"]


def test_a_sleeve_builder_turns_any_store_failure_into_no_targets(tmp_path, monkeypatch):
    from scripts import lab_sleeve_build as sb

    builder = sb.SleeveBuilder(output_dir=tmp_path / "out", cache_dir=tmp_path / "cache",
                               now_utc=datetime(2026, 12, 1, 7, tzinfo=timezone.utc),
                               candidates_file=lambda: tmp_path / "c.txt", exclusions_file=lambda: tmp_path / "x.txt",
                               cost_model=object(), is_trading_day=lambda d: True, guards_fn=lambda _o: {})
    for exc in (sqlite3.OperationalError("database is locked"), OSError("disk full"),
                RuntimeError("no NYSE session"), ebs.EodBarsUnavailable("SPY: no bar")):
        def boom(*a, _exc=exc, **k):
            raise _exc
        monkeypatch.setattr(ebs.EodBarStore, "run_job", boom)
        builder.events.clear()
        assert builder.load_family("price", date(2026, 11, 30), date(2026, 12, 1), symbols=["SPY"],
                                   exclusions=set(), ex_sha=None) is None
        assert [e.kind for e in builder.events] == ["error"]
        assert "no targets built; retried next pass" in builder.events[0].detail


# -- (b) a delisted symbol never blocks the lab ---------------------------------

def test_b_an_empty_answer_for_a_held_symbol_keeps_rows_and_is_complete(store, vendor, monkeypatch):
    bars = make_bars(START, "2026-11-30", seed=3)
    vendor.set(DIV, "GONE", bars)
    _ensure(store, ["GONE"])
    vendor.set(DIV, "GONE", bars.iloc[:0])  # FMP no longer serves it
    pin_clock(monkeypatch, et(2026, 12, 2, 2, 30))
    m = _ensure(store, ["GONE"], end="2026-12-01")
    cov = store.coverage(DIV, "GONE")
    assert m.complete, m.incomplete
    assert cov.status == "ok" and cov.last_bar == "2026-11-30" and cov.checked_through == "2026-12-01"
    pd.testing.assert_series_equal(store.read("GONE", DIV, START, "2026-12-01")["Close"], bars["Close"],
                                   check_freq=False, check_names=False)
    # ...and a later weekly audit of an empty answer is not a mismatch.
    pin_clock(monkeypatch, et(2026, 12, 10, 2, 30))
    m = _ensure(store, ["GONE"], end="2026-12-09")
    assert m.complete and store.coverage(DIV, "GONE").status == "ok"


def test_b_an_empty_full_refetch_keeps_rows(store, vendor, monkeypatch):
    bars = make_bars(START, "2026-11-30", seed=4)
    vendor.set(DIV, "GONE", bars)
    _ensure(store, ["GONE"])
    with store._conn() as conn, store._tx(conn):
        cov = store._read_cov(conn, DIV, "GONE")
        cov.status = ebs.STATUS_RESCALE_PENDING
        store._write_cov(conn, cov)
    vendor.set(DIV, "GONE", bars.iloc[:0])
    pin_clock(monkeypatch, et(2026, 12, 2, 2, 30))
    m = _ensure(store, ["GONE"], end="2026-12-01")
    assert m.complete and store.coverage(DIV, "GONE").status == "ok"
    assert len(store.read("GONE", DIV, START, "2026-12-01")) == len(bars)


def test_b_vendor_truncated_alert_names_the_remedy_and_the_cli_clears_it(store, vendor, monkeypatch, capsys):
    alerts = []
    monkeypatch.setattr(ebs, "_alert", lambda t, msg: alerts.append(msg))
    full = make_bars(START, "2026-12-01", seed=5)
    vendor.set(DIV, "AAA", full.loc[:"2026-11-30"])
    _ensure(store, ["AAA"])
    trunc = full.loc["2026-09-01":].copy()
    trunc.loc[:"2026-11-30", "Close"] *= 0.98
    vendor.set(DIV, "AAA", trunc)
    pin_clock(monkeypatch, et(2026, 12, 2, 2, 30))
    _ensure(store, ["AAA"], end="2026-12-01")
    assert store.coverage(DIV, "AAA").status == "vendor_truncated"
    assert "clear-truncated AAA" in alerts[0] and "exclusion" in alerts[0]
    monkeypatch.setattr(ebs, "get_store", lambda: store)
    assert ebs.main(["clear-truncated", "AAA"]) == 0
    assert store.coverage(DIV, "AAA").status == "ok"
    assert ebs.main(["clear-truncated", "AAA"]) == 1  # nothing left to clear


# -- (c) the strict paginator's empty follow-up IS the explicit probe ---------

def test_c_the_floor_is_set_only_by_an_explicit_request_for_the_earlier_window(store, vendor):
    """A short first page is never taken as the floor by itself: the strict
    paginator then requests exactly ``[start, earliest - 1]`` (the probe), and
    only its empty answer sets ``history_exhausted``."""
    vendor.set(DIV, "IPO", make_bars("2026-09-01", "2026-11-30", seed=7))
    _ensure(store, ["IPO"])
    pages = [(c.from_date, c.to_date) for c in vendor.calls_for("IPO")]
    assert pages == [(START, "2026-11-30"), (START, "2026-08-31")]
    assert store.coverage(DIV, "IPO").history_exhausted == START


def test_c_an_earlier_window_that_returns_rows_is_never_a_floor(store, vendor):
    """If FMP's earlier window is not empty but adds no earlier date, the
    strict paginator raises and nothing is stored or floored."""
    bars = make_bars("2026-09-01", "2026-11-30", seed=7)
    vendor.set(DIV, "ODD", bars)
    vendor.errors[(DIV, "ODD")] = None
    real = vendor.__call__

    def odd(symbol, **kw):
        if kw.get("to_date") == "2026-08-31":
            return real(symbol, **{**kw, "from_date": "2026-09-01", "to_date": "2026-09-02"})
        return real(symbol, **kw)

    import data.fmp_client as fc

    fc_hist = fc.historical_eod
    try:
        fc.historical_eod = odd
        m = _ensure(store, ["ODD"])
    finally:
        fc.historical_eod = fc_hist
    assert store.coverage(DIV, "ODD") is None
    assert m.outcomes[0].cause == "not_fetched:incomplete_pages"


# -- (d) checked_through never claims an unpublished bar ----------------------

def test_d_today_without_its_bar_stops_at_the_previous_session_and_a_rerun_retries(store, vendor, monkeypatch):
    full = make_bars(START, "2026-12-01", seed=6)
    vendor.set(DIV, "SPY", full.loc[:"2026-11-30"])
    _ensure(store, ["SPY"])
    pin_clock(monkeypatch, et(2026, 12, 1, 16, 31))  # final by the clock, not yet published by FMP
    m = _ensure(store, ["SPY"], end="2026-12-01")
    cov = store.coverage(DIV, "SPY")
    assert cov.checked_through == "2026-11-30" and cov.last_bar == "2026-11-30"
    assert not m.complete
    with pytest.raises(ebs.EodBarsUnavailable):
        store.read("SPY", DIV, START, "2026-12-01")
    vendor.set(DIV, "SPY", full)  # published
    pin_clock(monkeypatch, et(2026, 12, 1, 18, 0))
    n = len(vendor.calls)
    m = _ensure(store, ["SPY"], end="2026-12-01")
    assert len(vendor.calls) == n + 1 and m.complete
    assert store.coverage(DIV, "SPY").checked_through == "2026-12-01"


def test_d_a_cold_fetch_today_without_its_bar_is_not_checked_through_today(store, vendor, monkeypatch):
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-30", seed=8))
    pin_clock(monkeypatch, et(2026, 12, 1, 16, 45))
    _ensure(store, ["AAA"], end="2026-12-01")
    assert store.coverage(DIV, "AAA").checked_through == "2026-11-30"


# -- (e)/(j) the forecast backfill fetches EOD only through the store ---------

def _backfill(tickers, **kw):
    from ml.forecast_backfill import AgenticForecastBackfiller

    return AgenticForecastBackfiller(tickers=list(tickers), start_date=START, end_date="2026-11-30",
                                     horizons=[10], **kw)


@pytest.fixture
def no_provider(monkeypatch):
    import data.market_data as md

    class _NoProvider:
        def get_intraday_bars(self, *a, **k):
            raise AssertionError("no EOD fetch outside the bar store")

    monkeypatch.setattr(md, "CompositeProvider", _NoProvider)
    struck = []
    monkeypatch.setattr("pilots.watchlist_writer.record_fetch_failures",
                        lambda missing, succeeded_symbols=None: struck.append(list(missing)) or [])
    return struck


def test_e_an_empty_store_answer_is_dropped_without_strike_or_provider(vendor, no_provider):
    vendor.set(DIV, "AAA", make_bars(START, "2026-11-30", seed=9))
    vendor.set(DIV, "EMPTY", make_bars(START, "2026-11-30").iloc[:0])
    engine = _backfill(["AAA", "EMPTY"], use_fmp=True)
    engine.step_1_fetch_data()
    assert engine.tickers == ["AAA"] and "EMPTY" in engine.dropped_tickers
    assert no_provider == [[]]


def test_e_a_provider_only_run_is_refused_while_the_store_is_on(vendor, no_provider):
    engine = _backfill(["AAA"], use_fmp=False)
    with pytest.raises(RuntimeError, match="EOD_BAR_STORE_ENABLED"):
        engine.step_1_fetch_data()
    assert vendor.calls == []


def test_j_a_prefix_admission_builds_nothing(vendor, no_provider, monkeypatch):
    for s in ("AAA", "BBB"):
        vendor.set(DIV, s, make_bars(START, "2026-11-30", seed=10))
    install_fake_usage(monkeypatch, FakeUsage(admit_prefix=1))
    engine = _backfill(["AAA", "BBB"], use_fmp=True)
    with pytest.raises(ebs.PartialAdmission):
        engine.step_1_fetch_data()
    assert ebs.get_store().coverage(DIV, "AAA") is not None  # the prefix is kept for the next run


# -- (f)/(g) snapshot consistency and a failed snapshot write -----------------

def _lab_world(vendor):
    for i, s in enumerate(["SPY", "AAA"]):
        for v in (DIV, RAW):
            vendor.set(v, s, make_bars(START, "2026-11-30", seed=20 + i))


def test_f_a_store_change_during_the_read_is_read_again_or_refused(vendor, monkeypatch):
    """A re-adjustment between run_job and the read changes the manifest: the
    read is repeated on the new state; a store that never settles is refused."""
    _lab_world(vendor)
    store = ebs.get_store()
    bt.load_bars(["SPY", "AAA"], START, "2026-11-30", None, None)  # fill the store
    real_read = ebs.EodBarStore.read_wide
    bumps = {"n": 0, "every": False}

    def readjusting(self, *a, **k):
        if bumps["every"] or bumps["n"] == 0:
            bumps["n"] += 1
            with self._conn() as conn, self._tx(conn):
                conn.execute("UPDATE eod_coverage SET adjustment_epoch = ? WHERE symbol = 'AAA'",
                             (f"refetch-{bumps['n']}",))
        return real_read(self, *a, **k)

    monkeypatch.setattr(ebs.EodBarStore, "read_wide", readjusting)
    data = bt.load_bars(["SPY", "AAA"], START, "2026-11-30", None, None)
    assert data["epoch_sha"] == store.manifest(["SPY", "AAA"], [DIV, RAW], START, "2026-11-30").epoch_sha
    bumps["every"] = True
    with pytest.raises(bt.BarsUnavailable, match="kept changing"):
        bt.load_bars(["SPY", "AAA"], START, "2026-11-30", None, None)


def test_g_a_failed_snapshot_write_keeps_the_read(vendor, tmp_path, monkeypatch):
    _lab_world(vendor)

    def broken(path, obj):
        raise OSError("disk full")

    monkeypatch.setattr(bt, "_write_pickle_atomic", broken)
    data = bt.load_bars(["SPY", "AAA"], START, "2026-11-30", None, tmp_path / "snap.pkl")
    assert list(data["adj_close"].columns) == ["SPY", "AAA"]


# -- (k)/(l) refresh_validations ------------------------------------------------

def test_k_a_definite_per_symbol_refusal_is_absent_not_a_failure(vendor):
    from scripts.refresh_validations import _download_closes

    for s in ("SPY", "AAA"):
        vendor.set(DIV, s, make_bars(START, "2026-11-30", seed=30))
    vendor.errors[(DIV, "BAD")] = fmp_client.FMPNotFound("404")
    closes = _download_closes(["AAA", "BAD"], START, "2026-11-30")
    assert list(closes.columns) == ["AAA"]
    vendor.errors[(DIV, "BAD")] = fmp_client.FMPIncompletePages("page 2 failed")
    with pytest.raises(RuntimeError, match="BAD"):  # stays fail-closed
        _download_closes(["AAA", "BAD"], START, "2026-11-30")


def test_l_exit_75_only_for_a_refusal(vendor, monkeypatch):
    from data.fmp_usage import NotAdmitted
    from scripts.refresh_validations import _download_closes

    for s in ("SPY", "AAA", "BBB"):
        vendor.set(DIV, s, make_bars(START, "2026-11-30", seed=31))
    usage = install_fake_usage(monkeypatch, FakeUsage(admit_prefix=1))
    with pytest.raises(ebs.PartialAdmission) as exc:
        _download_closes(["AAA", "BBB"], START, "2026-11-30")
    assert not isinstance(exc.value, NotAdmitted)
    usage.admit_prefix, usage.refuse = None, "hours"
    with pytest.raises(NotAdmitted):
        _download_closes(["BBB"], START, "2026-11-30")


# -- (h) the sleeve builder's --force ------------------------------------------

def test_h_sleeve_builder_force_reaches_admission(tmp_path, monkeypatch, vendor):
    from scripts import lab_sleeve_build as sb

    usage = install_fake_usage(monkeypatch)
    _lab_world(vendor)
    monkeypatch.setattr(bt, "DEFAULT_STARTS", {**bt.DEFAULT_STARTS, "l5": START})
    # The real family_schedules always returns a "universe" (load_family reads it for
    # the stale-last-bar hold, lr020); an empty one holds nothing.
    monkeypatch.setattr(sb, "family_schedules", lambda family, data, *a, **k: {"family": family, "universe": {}})
    builder = sb.SleeveBuilder(output_dir=tmp_path / "out", cache_dir=tmp_path / "cache",
                               now_utc=datetime(2026, 12, 1, 7, tzinfo=timezone.utc),
                               candidates_file=lambda: tmp_path / "c.txt", exclusions_file=lambda: tmp_path / "x.txt",
                               cost_model=object(), is_trading_day=lambda d: True, guards_fn=lambda _o: {},
                               force=True)
    assert builder.load_family("price", date(2026, 11, 30), date(2026, 12, 1), symbols=["SPY", "AAA"],
                               exclusions=set(), ex_sha=None) is not None
    assert usage.requests and usage.requests[-1][3] is True
    assert "--force" in sb.build_parser().format_help()
