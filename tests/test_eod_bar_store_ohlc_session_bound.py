"""A ``need_ohlc`` window that starts on a non-session day (a weekend or an
NYSE holiday) over a symbol whose stored history reaches further back than the
window (the pickle-seeded case: Close-only rows since 2004).

Live incident 2026-12-08: the lgbm retrain asked for 731 calendar days, which
began on Saturday 2024-12-07. The store filled OHLC from Monday 2024-12-09,
then judged ``ohlc_from`` 2024-12-09 > window start 2024-12-07 as
``ohlc_missing`` and dropped 8 of 10 tickers. Every later run refetched the
same fill and failed again. Offline: fake FMP under the real strict paginator.
"""
from __future__ import annotations

import numpy as np
import pytest

from data import eod_bar_store as ebs
from tests._eod_bar_store_fakes import et, install_fake_vendor, make_bars, pin_clock

DIV = ebs.RETURNS_VARIANT
END = "2026-11-30"
HISTORY_FROM = "2026-03-02"  # Close-only history reaching well before each window


@pytest.fixture
def vendor(monkeypatch):
    return install_fake_vendor(monkeypatch)


@pytest.fixture
def store(tmp_path):
    return ebs.EodBarStore(db_path=tmp_path / "bars.db")


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    pin_clock(monkeypatch, et(2026, 11, 30, 20))


def _seed_close_only(store, vendor, symbol="AAA", seed=71):
    """Pickle-style seed: Close-only rows on every session since HISTORY_FROM;
    FMP serves the full OHLCV for the same sessions."""
    bars = make_bars(HISTORY_FROM, END, seed=seed)
    close_only = bars.copy()
    close_only[["Open", "High", "Low", "Volume"]] = np.nan
    cov = ebs.Coverage(DIV, symbol, covered_from=HISTORY_FROM, last_bar=END, checked_through=END,
                       history_exhausted="2026-03-01", adjustment_epoch="x",
                       last_audit_utc=ebs._now_utc_iso(), source="pickle:t.pkl")
    with store._conn() as conn, store._tx(conn):
        store._insert_new(conn, DIV, symbol, close_only, "2026-11-27T22:00:00+00:00")
        store._write_cov(conn, cov)
    vendor.set(DIV, symbol, bars)
    return bars


# 2026-05-30 is a Saturday (first session 06-01); 2026-07-03 is the observed
# Independence Day holiday, a Friday (first session 07-06).
@pytest.mark.parametrize("start,first_session", [("2026-05-30", "2026-06-01"),
                                                 ("2026-05-31", "2026-06-01"),
                                                 ("2026-07-03", "2026-07-06")])
def test_non_session_start_is_complete_once_ohlc_is_filled(store, vendor, start, first_session):
    bars = _seed_close_only(store, vendor)
    m = store.ensure(object(), ["AAA"], [DIV], start, END, need_ohlc=True)
    assert m.complete, m.incomplete
    assert store.coverage(DIV, "AAA").ohlc_from == first_session
    frame = store.read("AAA", DIV, start, END)
    assert frame.index.min().strftime("%Y-%m-%d") == first_session
    assert not frame[["Open", "High", "Low", "Close"]].isna().any().any()
    np.testing.assert_allclose(frame["Close"].to_numpy(), bars.loc[first_session:, "Close"].to_numpy())


def test_a_second_run_fetches_no_ohlc_again(store, vendor):
    _seed_close_only(store, vendor)
    store.ensure(object(), ["AAA"], [DIV], "2026-05-30", END, need_ohlc=True)
    n = len(vendor.calls)
    m = store.ensure(object(), ["AAA"], [DIV], "2026-05-30", END, need_ohlc=True)
    assert m.complete, m.incomplete
    assert len(vendor.calls) == n  # nothing left to fill: no repeat bandwidth


def test_estimator_reserves_nothing_once_filled(store, vendor):
    _seed_close_only(store, vendor)
    store.ensure(object(), ["AAA"], [DIV], "2026-05-30", END, need_ohlc=True)
    assert dict(store.estimate(["AAA"], [DIV], "2026-05-30", END, need_ohlc=True)) == {"AAA": 0}


def test_a_close_only_session_inside_the_window_still_fails_closed(store, vendor):
    """The normalisation only skips days with no session: a real session in the
    window that still lacks OHLC keeps the symbol incomplete."""
    _seed_close_only(store, vendor)
    assert not store.manifest(["AAA"], [DIV], "2026-05-30", END, need_ohlc=True).complete
    store.ensure(object(), ["AAA"], [DIV], "2026-06-02", END, need_ohlc=True)  # fills from 06-02 only
    m = store.manifest(["AAA"], [DIV], "2026-05-30", END, need_ohlc=True)
    assert not m.complete and "ohlc_missing" in m.incomplete[f"{DIV}:AAA"]


def test_a_halted_session_at_the_window_start_is_not_missing(store, vendor):
    """No bar on the window's first session (a halt) in the store or at FMP:
    nothing stored in the window lacks OHLC, so the symbol is complete. A
    session-normalised comparison would keep it ``ohlc_missing`` forever."""
    bars = _seed_close_only(store, vendor).drop("2026-06-01")
    with store._conn() as conn, store._tx(conn):
        conn.execute("DELETE FROM eod_bars WHERE symbol = 'AAA' AND date = '2026-06-01'")
        store._write_cov(conn, store._read_cov(conn, DIV, "AAA"))
    vendor.set(DIV, "AAA", bars)
    m = store.ensure(object(), ["AAA"], [DIV], "2026-06-01", END, need_ohlc=True)
    assert m.complete, m.incomplete
    assert store.coverage(DIV, "AAA").ohlc_from == "2026-06-02"


def test_a_delisted_seeded_symbol_older_than_the_window_needs_no_fill(store, vendor):
    """Close-only history that ends before the window: no stored row in the
    window lacks OHLC, so nothing is fetched and nothing is reserved."""
    bars = make_bars(HISTORY_FROM, "2026-04-30", seed=72)
    close_only = bars.copy()
    close_only[["Open", "High", "Low", "Volume"]] = np.nan
    cov = ebs.Coverage(DIV, "OLD", covered_from=HISTORY_FROM, last_bar="2026-04-30", checked_through=END,
                       history_exhausted="2026-03-01", adjustment_epoch="x",
                       last_audit_utc=ebs._now_utc_iso(), source="pickle:t.pkl")
    with store._conn() as conn, store._tx(conn):
        store._insert_new(conn, DIV, "OLD", close_only, "2026-11-27T22:00:00+00:00")
        store._write_cov(conn, cov)
    assert store._ohlc_missing(store.coverage(DIV, "OLD"), "2026-05-30") is False
    assert dict(store.estimate(["OLD"], [DIV], "2026-05-30", END, need_ohlc=True)) == {"OLD": 0}
    assert store.manifest(["OLD"], [DIV], "2026-05-30", END, need_ohlc=True).complete
    # A window that reaches the Close-only rows still fails closed.
    assert store._ohlc_missing(store.coverage(DIV, "OLD"), "2026-04-01") is True


def test_incomplete_reason_without_a_probe_keeps_the_strict_comparison():
    cov = ebs.Coverage(DIV, "AAA", covered_from=HISTORY_FROM, last_bar=END, checked_through=END,
                       ohlc_from="2026-06-01")
    assert cov.incomplete_reason("2026-05-30", END, True) == "ohlc_missing"
    assert cov.incomplete_reason("2026-05-30", END, True, ohlc_missing=False) is None
    assert cov.incomplete_reason("2026-06-01", END, True) is None
    assert cov.incomplete_reason("2026-05-30", END, False) is None


def test_load_frames_with_a_saturday_start_serves_every_seeded_symbol(store, vendor, monkeypatch):
    """The retrain's own call: ``load_frames(..., need_ohlc=True)`` from a
    Saturday over pickle-seeded symbols serves all of them with full OHLC."""
    from tests._eod_bar_store_fakes import install_fake_usage

    install_fake_usage(monkeypatch)
    monkeypatch.setattr(ebs, "get_store", lambda: store)
    for i, s in enumerate(("SPY", "AAA", "BBB")):
        _seed_close_only(store, vendor, symbol=s, seed=80 + i)
    res = ebs.load_frames("train_lgbm", ["AAA", "BBB"], DIV, "2026-05-30", END, need_ohlc=True)
    assert res.unavailable == {}
    for s in ("AAA", "BBB"):
        f = res.frames[s]
        assert f.index.min().strftime("%Y-%m-%d") == "2026-06-01"
        assert not f[["Open", "High", "Low", "Close"]].isna().any().any()


def _count_connections(store, monkeypatch):
    opened = []
    real = store._conn

    def counting():
        opened.append(1)
        return real()

    monkeypatch.setattr(store, "_conn", counting)
    return opened


def test_the_estimator_shares_one_probe_connection_across_symbols(store, vendor, monkeypatch):
    """Batch review 27 br003/br005: a Saturday ``start`` probes every filled
    symbol (``ohlc_from`` is the Monday after it). ``estimate`` must not open a
    connection per symbol-variant for those probes, as ``manifest`` already
    doesn't: the number of connections is the same for one symbol as for three."""
    syms = ["AAA", "BBB", "CCC"]
    for i, sym in enumerate(syms):
        _seed_close_only(store, vendor, symbol=sym, seed=71 + i)
    store.ensure(object(), syms, [DIV], "2026-05-30", END, need_ohlc=True)

    with monkeypatch.context() as m:
        one = _count_connections(store, m)
        assert dict(store.estimate(["AAA"], [DIV], "2026-05-30", END, need_ohlc=True)) == {"AAA": 0}
    with monkeypatch.context() as m:
        three = _count_connections(store, m)
        assert dict(store.estimate(syms, [DIV], "2026-05-30", END, need_ohlc=True)) == dict.fromkeys(syms, 0)
    assert len(three) == len(one)


def test_the_estimator_opens_no_probe_connection_without_need_ohlc(store, vendor, monkeypatch):
    _seed_close_only(store, vendor)
    with monkeypatch.context() as m:
        without = _count_connections(store, m)
        store.estimate(["AAA"], [DIV], "2026-05-30", END, need_ohlc=False)
    with monkeypatch.context() as m:
        with_ohlc = _count_connections(store, m)
        store.estimate(["AAA"], [DIV], "2026-05-30", END, need_ohlc=True)
    assert len(with_ohlc) == len(without) + 1
