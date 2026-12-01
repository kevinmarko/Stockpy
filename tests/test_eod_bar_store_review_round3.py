"""Regression tests for the PR 2b bar-store re-review (round 3): malformed
answers are never "no data", per-symbol isolation of every error, the end-bar
rerun, outages on follow-up pages, an honest ``ohlc_from``, small top-up
reservations for halted names, settled Volume, and a manifest of the data
served. Offline: fake FMP at one page under the real strict paginator."""
from __future__ import annotations

import pandas as pd
import pytest

from data import eod_bar_store as ebs
from data import fmp_client
from tests._eod_bar_store_fakes import et, install_fake_vendor, make_bars, pin_clock, to_payload

DIV = ebs.RETURNS_VARIANT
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


def _ensure(store, syms, end="2026-11-30", start=START, **kw):
    return store.ensure(object(), list(syms), [DIV], start, end, **kw)


def _page_vendor(monkeypatch, pages):
    """FMP pages keyed by ``to_date``; the real strict paginator runs on top."""
    calls = []

    def hist(symbol, *, variant, from_date=None, to_date=None, job=None):
        calls.append((from_date, to_date))
        return pages.get(to_date, [])

    monkeypatch.setattr(fmp_client, "historical_eod", hist)
    return calls


# -- 1. only a literal [] is a definite empty answer ---------------------------

@pytest.mark.parametrize("first", [{}, None, {"Error Message": "x"}, "oops", [{"close": 1.0}],
                                   [{"date": "not-a-date", "adjClose": 1.0}], [["2026-11-30", 1.0]]])
def test_1_a_malformed_first_page_is_unparseable_never_empty(store, monkeypatch, first):
    _page_vendor(monkeypatch, {"2026-11-30": first})
    m = _ensure(store, ["AAA"])
    assert store.coverage(DIV, "AAA") is None
    assert m.outcomes[0].cause == "not_fetched:unparseable" and not m.complete


@pytest.mark.parametrize("follow", [{}, None, [{"close": 1.0}], {"Error Message": "x"}])
def test_1_a_malformed_follow_up_page_never_sets_a_floor(store, monkeypatch, follow):
    bars = make_bars("2026-09-01", "2026-11-30", seed=40)
    _page_vendor(monkeypatch, {"2026-11-30": to_payload(bars), "2026-08-31": follow})
    m = _ensure(store, ["IPO"])
    assert store.coverage(DIV, "IPO") is None and not m.complete
    assert m.outcomes[0].cause == "not_fetched:unparseable"


def test_1_only_a_literal_empty_list_is_a_definite_answer(store, monkeypatch):
    bars = make_bars("2026-09-01", "2026-11-30", seed=41)
    _page_vendor(monkeypatch, {"2026-11-30": to_payload(bars), "2026-08-31": []})
    assert _ensure(store, ["IPO"]).complete
    assert store.coverage(DIV, "IPO").history_exhausted == START
    _page_vendor(monkeypatch, {"2026-11-30": []})
    pin_clock(monkeypatch, et(2026, 12, 1, 2, 30))  # 11-30 is past: an empty answer through it is definite
    assert _ensure(store, ["NONE"]).complete


def test_1_the_client_strict_mode_raises_unparseable_directly(monkeypatch):
    _page_vendor(monkeypatch, {"2026-11-30": {}})
    with pytest.raises(fmp_client.FMPUnavailable) as exc:
        fmp_client.historical_eod_full_range("X", variant=DIV, from_date=START, to_date="2026-11-30", strict=True)
    assert exc.value.kind == "unparseable"
    # the non-strict default is unchanged for other callers
    assert fmp_client.historical_eod_full_range("X", variant=DIV, from_date=START, to_date="2026-11-30") == []


# -- 2. no error escapes ensure ------------------------------------------------

def test_2_lock_calendar_and_parse_errors_stay_per_symbol(store, vendor, monkeypatch):
    for s in ("AAA", "BBB", "CCC", "DDD"):
        vendor.set(DIV, s, make_bars(START, "2026-11-30", seed=42))
    real_lock = store._symbol_lock

    def lock(variant, symbol):
        if symbol == "AAA":
            raise OSError("lock dir unwritable")
        return real_lock(variant, symbol)

    monkeypatch.setattr(store, "_symbol_lock", lock)
    real_parse = ebs._parse_payload
    marker = {"bbb": True}

    def parse(payload, end):
        if marker.pop("bbb", False):
            raise ValueError("parser bug")
        return real_parse(payload, end)

    real_fetch = ebs._fetch_frame

    def fetch(ctx, variant, symbol, lo, hi):
        if symbol == "BBB":
            monkeypatch.setattr(ebs, "_parse_payload", parse)
        else:
            monkeypatch.setattr(ebs, "_parse_payload", real_parse)
        return real_fetch(ctx, variant, symbol, lo, hi)

    monkeypatch.setattr(ebs, "_fetch_frame", fetch)
    real_cold = store._cold

    def cold(conn, ctx, variant, sym, *a):
        if sym == "CCC":
            raise ebs.EodBarsUnavailable("calendar unavailable")
        return real_cold(conn, ctx, variant, sym, *a)

    monkeypatch.setattr(store, "_cold", cold)
    m = _ensure(store, ["AAA", "BBB", "CCC", "DDD"])
    causes = {o.symbol: o.cause for o in m.outcomes}
    assert causes["AAA"] == "not_fetched:error:OSError"
    assert causes["BBB"] == "not_fetched:unparseable"
    assert causes["CCC"] == "not_fetched:error:EodBarsUnavailable"
    assert causes["DDD"] == "ok"
    assert set(m.incomplete) == {f"{DIV}:AAA", f"{DIV}:BBB", f"{DIV}:CCC"}


def test_2_no_calendar_is_eod_bars_unavailable(monkeypatch):
    monkeypatch.setattr(ebs, "_sessions", lambda a, b: pd.DatetimeIndex([]))
    with pytest.raises(ebs.EodBarsUnavailable):
        ebs.effective_end("2026-11-30")


# -- 3. the (d) fix: a SPY rerun re-requests the end bar ------------------------

def test_3_spy_rerun_after_publication_re_requests_the_end_bar(store, vendor, monkeypatch):
    from tests._eod_bar_store_fakes import install_fake_usage

    install_fake_usage(monkeypatch)
    full = make_bars(START, "2026-12-01", seed=43)
    vendor.set(DIV, "SPY", full.loc[:"2026-11-30"])
    store.run_job("t", ["SPY"], [DIV], START, "2026-11-30")
    pin_clock(monkeypatch, et(2026, 12, 1, 16, 31))
    m1 = store.run_job("t", ["SPY"], [DIV], START, "2026-12-01")
    assert not m1.complete and store.coverage(DIV, "SPY").checked_through == "2026-11-30"
    assert dict(store.estimate(["SPY"], [DIV], START, "2026-12-01"))["SPY"] > 0  # still owed work
    vendor.set(DIV, "SPY", full)
    pin_clock(monkeypatch, et(2026, 12, 1, 17, 30))
    n = len(vendor.calls)
    m2 = store.run_job("t", ["SPY"], [DIV], START, "2026-12-01")
    assert m2.complete and len(vendor.calls) == n + 1 and vendor.calls[-1].to_date == "2026-12-01"


# -- 4. an outage on a follow-up page stops the job with its cause -------------

@pytest.mark.parametrize("err,stop_cause", [
    (lambda: fmp_client.FMPUnavailable("429", kind="http_429"), "not_fetched:incomplete_pages:http_429"),
    (lambda: fmp_client.FMPRequestSkipped("reservation used", "not_admitted"), "not_fetched:skipped:not_admitted"),
])
def test_4_an_outage_on_a_follow_up_page_stops_the_job_with_its_cause(store, vendor, err, stop_cause):
    vendor.set(DIV, "IPO", make_bars("2026-09-01", "2026-11-30", seed=44))
    vendor.set(DIV, "NEXT", make_bars(START, "2026-11-30", seed=45))
    vendor.errors[(DIV, "IPO")] = lambda call: err() if call.to_date == "2026-08-31" else None
    m = _ensure(store, ["IPO", "NEXT"])
    assert {o.symbol: o.cause for o in m.outcomes} == {"IPO": stop_cause, "NEXT": stop_cause}
    assert vendor.calls_for("NEXT") == []


def test_4_a_non_outage_follow_up_failure_stays_per_symbol(store, vendor):
    vendor.set(DIV, "IPO", make_bars("2026-09-01", "2026-11-30", seed=44))
    vendor.set(DIV, "NEXT", make_bars(START, "2026-11-30", seed=45))
    vendor.errors[(DIV, "IPO")] = (lambda call: fmp_client.FMPNotFound("404")
                                   if call.to_date == "2026-08-31" else None)
    m = _ensure(store, ["IPO", "NEXT"])
    assert {o.symbol: o.cause for o in m.outcomes} == {"IPO": "not_fetched:incomplete_pages", "NEXT": "ok"}


# -- 5. ohlc_from never spans a Close-only gap ---------------------------------

def test_5_ohlc_from_never_spans_a_close_only_gap(store, vendor):
    bars = make_bars("2026-03-02", "2026-11-30", seed=46)
    close_only = bars.copy()
    close_only[["Open", "High", "Low", "Volume"]] = float("nan")
    cov = ebs.Coverage(DIV, "AAA", covered_from="2026-03-02", last_bar="2026-11-30", checked_through="2026-11-30",
                       history_exhausted="2026-03-01", adjustment_epoch="x", last_audit_utc=ebs._now_utc_iso(),
                       source="pickle:t.pkl")
    with store._conn() as conn, store._tx(conn):
        store._insert_new(conn, DIV, "AAA", close_only, "2026-11-27T22:00:00+00:00")
        store._write_cov(conn, cov)
    assert store.coverage(DIV, "AAA").ohlc_from is None
    vendor.set(DIV, "AAA", bars)
    _ensure(store, ["AAA"], need_ohlc=True)  # fills from START only
    assert store.coverage(DIV, "AAA").ohlc_from == START  # [03-02, START) is still Close-only
    assert not store.manifest(["AAA"], [DIV], "2026-03-01", "2026-11-30", need_ohlc=True).complete
    m = _ensure(store, ["AAA"], start="2026-03-01", need_ohlc=True)
    assert m.complete and store.coverage(DIV, "AAA").ohlc_from == "2026-03-02"


def test_5_a_top_up_row_without_ohlc_withdraws_ohlc_from(store, vendor, monkeypatch):
    full = make_bars(START, "2026-12-01", seed=50)
    vendor.set(DIV, "AAA", full.loc[:"2026-11-30"])
    _ensure(store, ["AAA"])
    assert store.coverage(DIV, "AAA").ohlc_from == START
    with store._conn() as conn, store._tx(conn):
        conn.execute("UPDATE eod_bars SET open = NULL WHERE symbol = 'AAA' AND date = '2026-11-30'")
        store._write_cov(conn, store._read_cov(conn, DIV, "AAA"))
    assert store.coverage(DIV, "AAA").ohlc_from is None


# -- 6. a halted name reserves a small top-up ----------------------------------

def test_6_a_halted_name_reserves_a_small_top_up(store, vendor, monkeypatch):
    vendor.set(DIV, "HALT", make_bars("2024-01-02", "2024-06-28", seed=47))
    pin_clock(monkeypatch, et(2026, 12, 1, 2, 30))
    _ensure(store, ["HALT"], start="2024-01-02")
    cov = store.coverage(DIV, "HALT")
    assert cov.last_bar == "2024-06-28" and cov.checked_through == "2026-11-30"
    pin_clock(monkeypatch, et(2026, 12, 2, 2, 30))
    est = dict(store.estimate(["HALT"], [DIV], "2024-01-02", "2026-12-01"))["HALT"]
    assert est <= ebs._estimate_bytes("2026-11-30", "2026-12-01") + ebs.OVERLAP_SESSIONS * ebs.ROW_BYTES_ESTIMATE
    assert est < ebs._estimate_bytes("2024-06-28", "2026-12-01") / 10


# -- 7. settled Volume is refreshed, prices are not ----------------------------

def test_7_a_top_up_refreshes_recent_volume_only(store, vendor, monkeypatch):
    full = make_bars(START, "2026-12-01", seed=48)
    vendor.set(DIV, "AAA", full.loc[:"2026-11-30"])
    _ensure(store, ["AAA"])
    settled = full.copy()
    settled.loc["2026-11-30", "Volume"] += 12345.0
    vendor.set(DIV, "AAA", settled)
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    _ensure(store, ["AAA"], end="2026-12-01")
    got = store.read("AAA", DIV, START, "2026-12-01")
    assert got.loc["2026-11-30", "Volume"] == settled.loc["2026-11-30", "Volume"]
    assert got.loc["2026-11-30", "Close"] == full.loc["2026-11-30", "Close"]
    with store._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM eod_mismatch_log").fetchone()[0] == 0


# -- 8. the manifest records the data served -----------------------------------

def test_8_the_manifest_records_the_last_bar_served(store, vendor, monkeypatch):
    vendor.set(DIV, "SPY", make_bars(START, "2026-12-01", seed=49))
    vendor.set(DIV, "AAA", make_bars(START, "2026-12-01", seed=51))
    pin_clock(monkeypatch, et(2026, 12, 1, 20))
    m_before = None
    _ensure(store, ["SPY"], end="2026-11-25")
    m_before = store.manifest(["SPY"], [DIV], START, "2026-11-25")
    _ensure(store, ["SPY"], end="2026-12-01")  # more bars stored past 11-25
    m_after = store.manifest(["SPY"], [DIV], START, "2026-11-25")
    assert m_after.last_bars[DIV]["SPY"] == "2026-11-25"
    assert m_after.manifest_sha == m_before.manifest_sha
