"""Phantom weekend / holiday bars never reach a reader of the FMP bar store.

Live defect 2026-12: FMP answered a Sunday bar (2026-12-06, a copy of Monday's)
for nine symbols and a Saturday bar (2025-11-08) for BEP. The union-dated frame
``refresh_validations`` builds then had a NaN SPY row on the Sunday and every
rolling-window strategy ended at 2026-12-04. Offline: fake FMP, tmp store.
"""
from __future__ import annotations

import builtins

import numpy as np
import pandas as pd
import pytest

from data import eod_bar_store as ebs
from tests._eod_bar_store_fakes import (
    et, install_fake_usage, install_fake_vendor, make_bars, pin_clock, to_payload,
)

DIV = ebs.RETURNS_VARIANT
START = "2026-11-02"
END = "2026-12-11"
SUNDAY = "2026-12-06"


@pytest.fixture
def store(tmp_path):
    return ebs.EodBarStore(db_path=tmp_path / "bars.db")


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    pin_clock(monkeypatch, et(2026, 12, 11, 20))


def _phantom(bars: pd.DataFrame, day: str) -> pd.DataFrame:
    """``bars`` plus a bar on ``day`` copied from the next later row."""
    nxt = bars[bars.index > pd.Timestamp(day)].iloc[0]
    out = pd.concat([bars, pd.DataFrame([nxt.to_numpy()], columns=bars.columns,
                                        index=pd.DatetimeIndex([pd.Timestamp(day)], name="date"))])
    return out.sort_index()


def _seed(store, symbol, frame, start=START, end=END):
    cov = ebs.Coverage(DIV, symbol, covered_from=start, last_bar=end, checked_through=end,
                       history_exhausted="2026-11-01", adjustment_epoch="x",
                       last_audit_utc=ebs._now_utc_iso(), source="pickle:t.pkl")
    with store._conn() as conn, store._tx(conn):
        store._insert_new(conn, DIV, symbol, frame, "2026-12-11T22:00:00+00:00")
        store._write_cov(conn, cov)


def _no_non_session(index):
    return len(ebs._non_session_dates(index)) == 0


# -- ingest -----------------------------------------------------------------
def test_parse_drops_a_sunday_and_a_holiday_and_keeps_the_rest_identical(caplog):
    clean = make_bars("2025-12-15", "2026-01-09", seed=3)
    assert pd.Timestamp("2025-12-25") not in clean.index
    dirty = clean.copy()
    for day in ("2025-12-21", "2025-12-25"):  # Sunday, Christmas
        dirty.loc[pd.Timestamp(day)] = clean.iloc[0].to_numpy()
    dirty.index.name = "date"
    with caplog.at_level("WARNING", logger=ebs.logger.name):
        got = ebs._parse_payload(to_payload(dirty), "2026-01-31")
    pd.testing.assert_frame_equal(got, ebs._parse_payload(to_payload(clean), "2026-01-31"))
    assert len([r for r in caplog.records if "non-session" in r.getMessage()]) == 1
    assert "2" in caplog.records[-1].getMessage()


def test_weekend_only_payload_is_an_empty_frame_not_unparseable():
    weekend = make_bars("2026-12-07", "2026-12-07", seed=1)
    weekend.index = pd.DatetimeIndex([pd.Timestamp(SUNDAY)], name="date")
    got = ebs._parse_payload(to_payload(weekend), END)
    assert got.empty and list(got.columns) == list(ebs._COLUMNS)


def test_unparseable_payload_still_fails_with_phantoms_present():
    payload = to_payload(_phantom(make_bars(START, END, seed=2), SUNDAY))
    payload[0]["adjClose"] = None
    with pytest.raises(ebs._SymbolFailed):
        ebs._parse_payload(payload, END)


# -- read side ----------------------------------------------------------------
def test_stored_phantom_never_reaches_read_read_wide_or_load_frames(store, monkeypatch):
    spy = make_bars(START, END, seed=11)
    lh = _phantom(make_bars(START, END, seed=12), SUNDAY)
    assert pd.Timestamp(SUNDAY) in lh.index
    _seed(store, "SPY", spy)
    _seed(store, "LH", lh)

    one = store.read("LH", DIV, START, END)
    assert _no_non_session(one.index) and len(one) == len(spy)

    wide = store.read_wide(["SPY", "LH"], DIV, START, END)
    assert _no_non_session(wide.index)
    assert not wide["SPY"].isna().any()  # the 2026-12-04 symptom
    assert pd.Timestamp(SUNDAY) not in wide.index

    vendor = install_fake_vendor(monkeypatch)
    install_fake_usage(monkeypatch)
    monkeypatch.setattr(ebs, "get_store", lambda: store)
    vendor.set(DIV, "SPY", spy)
    vendor.set(DIV, "LH", lh.drop(pd.Timestamp(SUNDAY)))
    res = ebs.load_frames("t", ["SPY", "LH"], DIV, START, END)
    assert res.unavailable == {}
    assert all(_no_non_session(f.index) for f in res.frames.values())


def test_read_leaves_the_stored_row_in_place(store):
    _seed(store, "LH", _phantom(make_bars(START, END, seed=12), SUNDAY))
    store.read("LH", DIV, START, END)
    with store._conn() as conn:
        n = conn.execute("SELECT COUNT(*) FROM eod_bars WHERE symbol='LH' AND date=?", (SUNDAY,)).fetchone()[0]
    assert n == 1


# -- no holiday calendar ------------------------------------------------------
def test_without_the_holidays_package_weekends_drop_and_columbus_day_stays(monkeypatch):
    real_import = builtins.__import__

    def no_holidays(name, *a, **kw):
        if name == "holidays":
            raise ImportError("holidays unavailable")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_holidays)
    idx = pd.DatetimeIndex(["2025-10-11", "2025-10-12", "2025-10-13", "2025-12-25"])  # Sat, Sun, Columbus, Xmas
    bad = ebs._non_session_dates(idx)
    assert [ebs._d(t) for t in bad] == ["2025-10-11", "2025-10-12"]


def test_with_the_calendar_a_holiday_drops_and_columbus_day_stays():
    idx = pd.DatetimeIndex(["2025-10-13", "2025-12-25", "2025-12-26"])
    assert [ebs._d(t) for t in ebs._non_session_dates(idx)] == ["2025-12-25"]
    assert len(ebs._non_session_dates(pd.DatetimeIndex([]))) == 0
    frame = make_bars("2025-12-22", "2025-12-31", seed=5)
    assert ebs._drop_non_session(frame) is frame and not np.isnan(frame["Close"]).any()


# -- batch review 29 ------------------------------------------------------------
def test_br003_a_tz_aware_index_drops_holidays_and_keeps_its_tz():
    idx = pd.DatetimeIndex(["2026-12-24", "2026-12-25", "2026-12-26"]).tz_localize("America/New_York")
    bad = ebs._non_session_dates(idx)
    assert [t.strftime("%Y-%m-%d") for t in bad] == ["2026-12-25", "2026-12-26"]
    assert bad.tz is not None  # still matches the caller's own index
    frame = pd.DataFrame({"Close": [1.0, 2.0, 3.0]}, index=idx)
    assert [t.strftime("%Y-%m-%d") for t in ebs._drop_non_session(frame).index] == ["2026-12-24"]


def test_br001_a_missing_calendar_warns_once_per_process(monkeypatch, caplog):
    real_import = builtins.__import__

    def no_holidays(name, *a, **kw):
        if name == "holidays":
            raise ImportError("holidays unavailable")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_holidays)
    monkeypatch.setattr(ebs, "_NYSE_CALENDAR_WARNED", False)
    idx = pd.DatetimeIndex(["2025-12-25", "2025-12-27"])
    with caplog.at_level("WARNING", logger=ebs.logger.name):
        ebs._non_session_dates(idx)
        ebs._non_session_dates(idx)
    hits = [r for r in caplog.records if "holiday calendar unavailable" in r.getMessage()]
    assert len(hits) == 1
