"""FMP PR 4, items A4 and A5 (``data/historical_store.py``):

* A4: a READONLY store that is behind serves its stored rows plus only the
  missing tail (cached per symbol for 55 minutes while the DB's last bar is
  unchanged), and a whole-window fetch asks a BAR count, not calendar days.
* A5: an unstored fallback frame is kept per symbol; the next cycle's small
  same-vendor top-up is spliced onto it instead of re-requesting the window.

Offline: counting fake vendors from the existing bar-store tests; the store's
clock seam is pinned.
"""
from __future__ import annotations

import pandas as pd
import pytest

import data.historical_store as hs
from data.historical_store import HistoricalStore
from tests.test_historical_store import (  # noqa: F401 - pr1b_seeded is a fixture
    _PR1BVendor,
    _pr1b_fmp_error,
    _pr1b_get,
    _pr1b_rows,
    pr1b_seeded,
)
from tests.test_historical_store_integrity_fixes import _WIDE, _Vendor, _new_store, _pin, _seed


class _IntradayVendor(_PR1BVendor):
    """``_PR1BVendor`` whose bar on ``end`` is the in-progress one: its price
    is ``partial`` (when set), so two fetches in the same session disagree
    on today's close only."""

    partial = None

    def frame(self, n: int) -> pd.DataFrame:
        out = super().frame(n)
        if self.partial is not None and len(out) and out.index[-1] == self.end:
            out.loc[out.index[-1], ["Open", "High", "Low", "Close"]] = float(self.partial)
        return out


def _topup_bars(today: str, last: str) -> int:
    return max((pd.Timestamp(today) - pd.Timestamp(last)).days + 5, 7)


# ---------------------------------------------------------------------------
# A4: readonly store
# ---------------------------------------------------------------------------

class TestReadonlyTail:
    def _seeded(self, tmp_path, monkeypatch, symbol="RDT"):
        db, writer = _new_store(tmp_path)
        vendor = _Vendor(end="2026-11-13")
        _seed(writer, vendor, monkeypatch, symbol, "2026-11-13", 17, 30)
        vendor.calls.clear()
        return db, vendor

    def test_behind_readonly_asks_only_the_tail_then_nothing(self, tmp_path, monkeypatch):
        db, vendor = self._seeded(tmp_path, monkeypatch)
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        reader = HistoricalStore(db_path=db, readonly=True)

        first = reader.get_bars("RDT", lookback_days=_WIDE, provider=vendor)
        assert vendor.calls == [_topup_bars("2026-11-18", "2026-11-13")]
        assert first.index[-1] == pd.Timestamp("2026-11-18")
        for d, c in zip(first.index, first["Close"]):
            assert c == pytest.approx(vendor.close_on(d)), d
        assert hs.STALE_BARS_ATTR not in first.attrs

        _pin(monkeypatch, "2026-11-18", 17, 50)
        for lookback in (_WIDE, 120, 30):  # any window, one entry per symbol
            again = reader.get_bars("RDT", lookback_days=lookback, provider=vendor)
            assert again.index[-1] == pd.Timestamp("2026-11-18")
        assert len(vendor.calls) == 1
        # Nothing was written by the readonly store.
        assert hs.HistoricalStore(db_path=db).latest_bar_date("RDT") == pd.Timestamp("2026-11-13")

    def test_cache_expires_after_55_minutes(self, tmp_path, monkeypatch):
        db, vendor = self._seeded(tmp_path, monkeypatch)
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 0)
        reader = HistoricalStore(db_path=db, readonly=True)
        reader.get_bars("RDT", lookback_days=_WIDE, provider=vendor)
        _pin(monkeypatch, "2026-11-18", 17, 56)
        reader.get_bars("RDT", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 2
        assert vendor.calls[1] == vendor.calls[0]  # still only the tail

    def test_a_daemon_top_up_invalidates_the_entry(self, tmp_path, monkeypatch):
        db, vendor = self._seeded(tmp_path, monkeypatch)
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 17, 30)
        reader = HistoricalStore(db_path=db, readonly=True)
        reader.get_bars("RDT", lookback_days=_WIDE, provider=vendor)
        HistoricalStore(db_path=db).get_bars("RDT", lookback_days=_WIDE, provider=vendor)  # the daemon
        vendor.calls.clear()
        out = reader.get_bars("RDT", lookback_days=_WIDE, provider=vendor)
        assert vendor.calls == []  # now current in the DB: no top-up due at all
        assert out.index[-1] == pd.Timestamp("2026-11-18")

    def test_drifted_tail_is_not_spliced_the_whole_window_is_fetched_once(self, tmp_path, monkeypatch):
        db, vendor = self._seeded(tmp_path, monkeypatch)
        vendor.end = pd.Timestamp("2026-11-18")
        vendor.factor = lambda d: 0.5  # a 2:1 re-adjustment of every price
        _pin(monkeypatch, "2026-11-18", 17, 30)
        reader = HistoricalStore(db_path=db, readonly=True)
        out = reader.get_bars("RDT", lookback_days=400, provider=vendor)
        assert vendor.calls == [_topup_bars("2026-11-18", "2026-11-13"),
                                hs._bar_count_for_calendar_window(400)]
        for d, c in zip(out.index, out["Close"]):
            assert c == pytest.approx(vendor.close_on(d)), d  # one scale, no splice
        reader.get_bars("RDT", lookback_days=300, provider=vendor)
        assert len(vendor.calls) == 2  # the whole frame serves a narrower window
        reader.get_bars("RDT", lookback_days=500, provider=vendor)
        assert len(vendor.calls) == 4  # not a wider one

    def test_a_tail_holding_todays_in_progress_bar_expires_at_the_final_cutoff(self, tmp_path, monkeypatch):
        # Review round F2: a 15:45 ET tail carries today's mid-session bar; it
        # must not be served from the 55-minute cache past 16:30 ET.
        db, vendor = self._seeded(tmp_path, monkeypatch)
        vendor.end = pd.Timestamp("2026-11-18")
        _pin(monkeypatch, "2026-11-18", 15, 45)
        reader = HistoricalStore(db_path=db, readonly=True)
        first = reader.get_bars("RDT", lookback_days=_WIDE, provider=vendor)
        assert first.index[-1] == pd.Timestamp("2026-11-18") and len(vendor.calls) == 1
        _pin(monkeypatch, "2026-11-18", 16, 20)  # still before the cutoff: cached
        reader.get_bars("RDT", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 1
        _pin(monkeypatch, "2026-11-18", 16, 35)  # past the cutoff: asked again
        reader.get_bars("RDT", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 2
        _pin(monkeypatch, "2026-11-18", 17, 0)  # the post-cutoff tail is final: cached
        reader.get_bars("RDT", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 2

    def test_cold_readonly_symbol_whole_window_asks_a_bar_count(self, tmp_path, monkeypatch):
        db, _writer = _new_store(tmp_path)
        _pin(monkeypatch, "2026-11-18", 17, 30)
        vendor = _Vendor(end="2026-11-18")
        reader = HistoricalStore(db_path=db, readonly=True)
        out = reader.get_bars("COLDR", lookback_days=365, provider=vendor)
        assert vendor.calls == [hs._bar_count_for_calendar_window(365)]
        assert out.index.min() >= pd.Timestamp(hs._bars_lookback_cutoff(365))
        reader.get_bars("COLDR", lookback_days=365, provider=vendor)
        assert len(vendor.calls) == 1


class TestBarCountUnit:
    def test_bar_count_is_sessions_in_the_calendar_window_not_calendar_days(self, monkeypatch):
        _pin(monkeypatch, "2026-11-18", 12)
        n = hs._bar_count_for_calendar_window(365)
        assert 245 <= n <= 260  # ~252 sessions + 2, not 365
        assert hs._bar_count_for_calendar_window(731) < 731 / 1.3


# ---------------------------------------------------------------------------
# A5: unstored fallback frames
# ---------------------------------------------------------------------------

class TestFallbackTailReuse:
    def test_next_cycle_splices_the_same_vendor_top_up(self, pr1b_seeded, monkeypatch):
        db, store = pr1b_seeded
        fmp = _PR1BVendor("2026-11-19", exc=_pr1b_fmp_error("outage"))
        yf = _PR1BVendor("2026-11-19", scale=0.97)
        first = _pr1b_get(store, monkeypatch, fmp, yf, hour=17, minute=0)
        whole = hs._bar_count_for_calendar_window(20_000)
        assert yf.calls == [_topup_bars("2026-11-19", "2026-11-17"), whole]

        # A later cycle (23 h on, inside the 24 h reuse window): FMP still
        # out, yfinance one bar further. Only the small top-up is asked; it
        # is spliced on.
        fmp.end = yf.end = pd.Timestamp("2026-11-20")
        second = _pr1b_get(store, monkeypatch, fmp, yf, day="2026-11-20", hour=16, minute=0)
        assert len(yf.calls) == 3 and yf.calls[2] < 30
        assert second.index[-1] == pd.Timestamp("2026-11-20")
        assert second.attrs["source"] == "yfinance"
        assert second.index[0] <= first.index[0] + pd.Timedelta(days=3)
        ref = yf.frame(len(second) + 10)["Close"]
        pd.testing.assert_series_equal(second["Close"], ref.loc[second.index], check_names=False,
                                       check_freq=False)
        assert set(_pr1b_rows(db)["source"]) == {"fmp"}  # still nothing stored

    def test_a_rescaled_top_up_is_not_spliced_the_window_is_re_requested(self, pr1b_seeded, monkeypatch):
        db, store = pr1b_seeded
        fmp = _PR1BVendor("2026-11-19", exc=_pr1b_fmp_error("outage"))
        yf = _PR1BVendor("2026-11-19", scale=0.97)
        _pr1b_get(store, monkeypatch, fmp, yf, hour=17, minute=0)
        fmp.end = yf.end = pd.Timestamp("2026-11-20")
        yf.scale = 0.95  # the fallback vendor re-adjusted its history (ex-dividend)
        out = _pr1b_get(store, monkeypatch, fmp, yf, day="2026-11-20", hour=16, minute=0)
        assert len(yf.calls) == 4 and yf.calls[3] > 1000  # the whole window again
        ref = yf.frame(len(out) + 10)["Close"]
        pd.testing.assert_series_equal(out["Close"], ref.loc[out.index], check_names=False,
                                       check_freq=False)

    def test_a_frame_kept_mid_session_is_extended_by_the_next_hours_top_up(self, pr1b_seeded, monkeypatch):
        # Review round F1: the frame kept at 10:00 ET carries today's partial
        # bar; an hour later the same vendor's top-up has a newer partial close
        # for today. That bar was not final when kept, so it is not compared:
        # the top-up is spliced on and the whole window is not re-requested.
        db, store = pr1b_seeded
        fmp = _PR1BVendor("2026-11-19", exc=_pr1b_fmp_error("outage"))
        yf = _IntradayVendor("2026-11-19", scale=0.97)
        yf.partial = 21.0
        first = _pr1b_get(store, monkeypatch, fmp, yf, hour=10, minute=0)
        assert first["Close"].iloc[-1] == pytest.approx(21.0)
        assert len(yf.calls) == 2  # the top-up, then the whole window once
        yf.partial = 21.5  # the session moved on
        second = _pr1b_get(store, monkeypatch, fmp, yf, hour=11, minute=0)
        assert len(yf.calls) == 3 and yf.calls[2] < 30, yf.calls
        assert second.index[-1] == pd.Timestamp("2026-11-19")
        assert second["Close"].iloc[-1] == pytest.approx(21.5)  # the tail's row wins
        assert len(second) >= len(first)
        assert set(_pr1b_rows(db)["source"]) == {"fmp"}  # still nothing stored

    def test_a_frame_kept_mid_session_still_refuses_a_rescaled_final_history(self, pr1b_seeded, monkeypatch):
        _db, store = pr1b_seeded
        fmp = _PR1BVendor("2026-11-19", exc=_pr1b_fmp_error("outage"))
        yf = _IntradayVendor("2026-11-19", scale=0.97)
        yf.partial = 21.0
        _pr1b_get(store, monkeypatch, fmp, yf, hour=10, minute=0)
        yf.scale = 0.95  # re-adjusted final bars: still a disagreement
        _pr1b_get(store, monkeypatch, fmp, yf, hour=11, minute=0)
        assert len(yf.calls) == 4 and yf.calls[3] > 1000  # the whole window again

    def test_splice_helper_refuses_another_vendor_or_no_overlap(self):
        a = _PR1BVendor("2026-11-19").frame(10)
        a.attrs["source"] = "yfinance"
        b = _PR1BVendor("2026-11-20").frame(3)
        b.attrs["source"] = "fmp"
        assert hs._splice_same_vendor_tail(a, b) is None
        b.attrs["source"] = "yfinance"
        assert hs._splice_same_vendor_tail(a, b) is not None
        far = _PR1BVendor("2026-12-31").frame(3)
        far.attrs["source"] = "yfinance"
        assert hs._splice_same_vendor_tail(a, far) is None  # nothing to compare
