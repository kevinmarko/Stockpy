"""
tests/test_historical_store_stale_primary_substitution.py -- frozen FMP bars
(2026-11 fix, ``docs/known_issues/bar_staleness_and_dual_momentum_bil_2026_11.md``).

FMP answered ET with a NON-EMPTY daily frame frozen at 2026-11-11, so the
``FMP_FALLBACK_ENABLED`` chain (which only fell back on a raise / empty frame)
never tried yfinance and the bar store kept serving stale rows. Now
``CompositeProvider._get_bars_via_fmp_chain`` treats an FMP daily frame more
than two completed NYSE sessions behind as failed and uses the yfinance frame
WHOLE when its last bar is strictly later. ``HistoricalStore`` serves such a
substituted frame but never writes it to ``price_bars`` (the two vendors'
adjustment scales differ: storing one next to the other is the splice PR #1185
removed).

End to end through the real ``CompositeProvider`` (both vendors' network
methods patched with deterministic fakes), a temp SQLite DB per test, and the
store's clock seam pinned. Fully offline.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import List
from unittest.mock import patch

import pandas as pd
import pytest

import data.historical_store as hs
from data.historical_store import (
    STALE_BARS_ATTR,
    SUBSTITUTED_BARS_ATTR,
    HistoricalStore,
)

_WIDE = 20_000  # calendar-day read window that includes every pinned date
SYM = "ET"
FROZEN = "2026-11-11"  # FMP's last bar
NOW_DAY = "2026-11-19"  # Thursday; 5 completed sessions after 11-11 at 17:00


def _pin(monkeypatch, day: str, hour: int, minute: int = 0) -> None:
    d = pd.Timestamp(day)
    moment = datetime(d.year, d.month, d.day, hour, minute, tzinfo=hs._SENTIMENT_ET)
    monkeypatch.setattr(hs, "_now_et", lambda: moment)


class _FakeVendor:
    """Daily bars ending at ``end``; ``lookback_days`` read as a BAR count
    (as FMP/yfinance ``.tail(n)``). ``scale`` models a vendor's own
    back-adjustment: the two fakes disagree on every date, as FMP and
    yfinance do after a distribution neither has caught up with."""

    def __init__(self, end: str, scale: float = 1.0, *, fail: bool = False) -> None:
        self.end = pd.Timestamp(end)
        self.scale = scale
        self.fail = fail
        self.calls: List[int] = []

    def __call__(self, symbol=None, lookback_days=252, interval="1d", **_kw):
        self.calls.append(int(lookback_days))
        if self.fail:
            from data.market_data import MarketDataError

            raise MarketDataError("vendor down")
        idx = pd.bdate_range(end=self.end, periods=int(lookback_days))
        close = [
            (20.0 + (d - pd.Timestamp("2020-01-01")).days * 0.001) * self.scale
            for d in idx
        ]
        return pd.DataFrame(
            {"Open": close, "High": close, "Low": close, "Close": close,
             "Volume": [1_000_000] * len(idx)},
            index=idx,
        )


def _settings(**overrides):
    base = dict(
        MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
        FUNDAMENTALS_SOURCE="yahoo", FMP_FALLBACK_ENABLED=True,
        FMP_QUOTES_ENABLED=True, FMP_BARS_ENABLED=True,
    )
    base.update(overrides)
    return patch.multiple("settings.settings", **base)


def _composite():
    from data.market_data import CompositeProvider

    return CompositeProvider()


def _db_rows(db: str, symbol: str = SYM) -> pd.DataFrame:
    with closing(sqlite3.connect(db)) as conn, conn:
        return pd.read_sql_query(
            "SELECT date, close, source, fetched_at FROM price_bars "
            "WHERE symbol = ? ORDER BY date",
            conn, params=(symbol,),
        )


def _scale_check_rows(db: str, symbol: str = SYM) -> int:
    with closing(sqlite3.connect(db)) as conn, conn:
        return conn.execute(
            "SELECT COUNT(*) FROM price_bars_scale_check WHERE symbol = ?", (symbol,)
        ).fetchone()[0]


def _seed_fmp_history(store: HistoricalStore, monkeypatch, fmp: _FakeVendor) -> None:
    """Cold-start the store from FMP while FMP was still current (11-11 after
    the close), with the fallback disabled so only FMP serves."""
    _pin(monkeypatch, FROZEN, 17, 30)
    from data.market_data import FMPProvider

    with _settings(FMP_FALLBACK_ENABLED=False), \
         patch.object(FMPProvider, "get_intraday_bars", side_effect=fmp):
        out = store.get_bars(SYM, lookback_days=_WIDE, provider=_composite())
    assert out.index[-1] == pd.Timestamp(FROZEN)


def _get(store, monkeypatch, fmp, yf, *, day=NOW_DAY, hour=17, fallback=True, readonly_store=None):
    from data.market_data import FMPProvider, YFinanceProvider

    _pin(monkeypatch, day, hour)
    with _settings(FMP_FALLBACK_ENABLED=fallback), \
         patch.object(FMPProvider, "get_intraday_bars", side_effect=fmp), \
         patch.object(YFinanceProvider, "get_intraday_bars", side_effect=yf):
        target = readonly_store or store
        return target.get_bars(SYM, lookback_days=_WIDE, provider=_composite())


@pytest.fixture(autouse=True)
def _fresh_substitution_reports():
    """The chain's once-per-freeze-state WARNING dedupe is process-wide."""
    import data.market_data as md

    md._SUBSTITUTION_REPORTS.clear()
    yield
    md._SUBSTITUTION_REPORTS.clear()


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    db = str(tmp_path / "bars.db")
    store = HistoricalStore(db_path=db)
    fmp = _FakeVendor(FROZEN, scale=1.0)
    _seed_fmp_history(store, monkeypatch, fmp)
    return db, store, fmp


class TestFrozenFmpWithFresherYfinance:
    def test_serves_the_whole_yfinance_frame_and_writes_nothing(self, seeded, monkeypatch, caplog):
        db, store, fmp = seeded
        before = _db_rows(db)
        checks_before = _scale_check_rows(db)
        yf = _FakeVendor(NOW_DAY, scale=0.97)  # a different adjustment scale

        with caplog.at_level(logging.WARNING):
            out = _get(store, monkeypatch, fmp, yf)

        # Whole yfinance frame: last bar 11-19, every row on yfinance's scale.
        assert out.index[-1] == pd.Timestamp(NOW_DAY)
        expected = yf(lookback_days=_WIDE)
        common = out.index.intersection(expected.index)
        assert len(common) == len(out)
        pd.testing.assert_series_equal(
            out["Close"], expected.loc[out.index, "Close"], check_names=False,
        )
        # No seam: a splice of the two scales would show a ~3% one-day step.
        recent = out.loc[out.index >= pd.Timestamp("2025-01-01"), "Close"]
        assert recent.pct_change().dropna().abs().max() < 0.005
        # Honest provenance.
        assert out.attrs["source"] == "yfinance"
        info = out.attrs[SUBSTITUTED_BARS_ATTR]
        assert info == {
            "primary_source": "fmp",
            "primary_last_bar_date": FROZEN,
            "served_last_bar_date": NOW_DAY,
        }
        assert STALE_BARS_ATTR not in out.attrs  # nothing completed is missing
        # Not persisted: rows, fetched_at and the scale-check table untouched.
        pd.testing.assert_frame_equal(_db_rows(db), before)
        assert _scale_check_rows(db) == checks_before
        # One WARNING naming the symbol and both last bars (the store's
        # top-up and its full-window re-request are two chain calls; the
        # repeat logs at INFO).
        subs = [r for r in caplog.records
                if r.levelno == logging.WARNING and "serving the WHOLE" in r.getMessage()]
        assert len(subs) == 1
        msg = subs[0].getMessage()
        assert SYM in msg and FROZEN in msg and NOW_DAY in msg

    def test_substitute_that_also_lags_is_still_marked_stale(self, seeded, monkeypatch):
        db, store, fmp = seeded
        before = _db_rows(db)
        yf = _FakeVendor("2026-11-17", scale=0.97)  # fresher than FMP, still behind

        out = _get(store, monkeypatch, fmp, yf)

        assert out.index[-1] == pd.Timestamp("2026-11-17")
        assert out.attrs[SUBSTITUTED_BARS_ATTR]["served_last_bar_date"] == "2026-11-17"
        assert out.attrs[STALE_BARS_ATTR] == "2026-11-17"
        pd.testing.assert_frame_equal(_db_rows(db), before)

    def test_cold_start_substitution_writes_nothing(self, tmp_path, monkeypatch):
        db = str(tmp_path / "cold.db")
        store = HistoricalStore(db_path=db)
        out = _get(store, monkeypatch, _FakeVendor(FROZEN), _FakeVendor(NOW_DAY, scale=0.97))
        assert out.index[-1] == pd.Timestamp(NOW_DAY)
        assert SUBSTITUTED_BARS_ATTR in out.attrs
        assert _db_rows(db).empty
        assert _scale_check_rows(db) == 0

    def test_readonly_store_serves_the_substitute(self, seeded, monkeypatch):
        db, store, fmp = seeded
        before = _db_rows(db)
        ro = HistoricalStore(db_path=db, readonly=True)
        out = _get(store, monkeypatch, fmp, _FakeVendor(NOW_DAY, scale=0.97), readonly_store=ro)
        assert out.index[-1] == pd.Timestamp(NOW_DAY)
        assert out.attrs["source"] == "yfinance"
        pd.testing.assert_frame_equal(_db_rows(db), before)

    def test_fmp_recovers_next_cycle_and_resumes_normal_writes(self, seeded, monkeypatch):
        db, store, fmp = seeded
        _get(store, monkeypatch, fmp, _FakeVendor(NOW_DAY, scale=0.97))
        fmp.end = pd.Timestamp("2026-11-20")
        out = _get(store, monkeypatch, fmp, _FakeVendor("2026-11-20", scale=0.97), day="2026-11-20")
        assert SUBSTITUTED_BARS_ATTR not in out.attrs
        rows = _db_rows(db)
        assert rows["date"].iloc[-1] == "2026-11-20"
        assert set(rows["source"]) == {"fmp"}


class TestFrozenFmpWithoutAFresherFallback:
    def test_equally_stale_yfinance_keeps_fmp_and_marks_stale(self, seeded, monkeypatch, caplog):
        db, store, fmp = seeded
        yf = _FakeVendor(FROZEN, scale=0.97)

        with caplog.at_level(logging.WARNING):
            out = _get(store, monkeypatch, fmp, yf)

        assert yf.calls, "yfinance must have been tried"
        assert SUBSTITUTED_BARS_ATTR not in out.attrs
        assert out.index[-1] == pd.Timestamp(FROZEN)
        assert out.attrs[STALE_BARS_ATTR] == FROZEN
        assert set(_db_rows(db)["source"]) == {"fmp"}  # no yfinance row ever stored
        assert "no fallback provider served a fresher frame" in caplog.text

    def test_failing_yfinance_keeps_fmp_and_marks_stale(self, seeded, monkeypatch):
        db, store, fmp = seeded
        out = _get(store, monkeypatch, fmp, _FakeVendor(NOW_DAY, fail=True))
        assert SUBSTITUTED_BARS_ATTR not in out.attrs
        assert out.attrs[STALE_BARS_ATTR] == FROZEN
        assert set(_db_rows(db)["source"]) == {"fmp"}


class TestUnchangedPaths:
    def test_fresh_fmp_never_tries_yfinance(self, seeded, monkeypatch):
        db, store, fmp = seeded
        fmp.end = pd.Timestamp(NOW_DAY)
        yf = _FakeVendor(NOW_DAY, scale=0.97)
        out = _get(store, monkeypatch, fmp, yf)
        assert yf.calls == []
        assert SUBSTITUTED_BARS_ATTR not in out.attrs
        assert STALE_BARS_ATTR not in out.attrs
        assert _db_rows(db)["date"].iloc[-1] == NOW_DAY

    def test_fallback_disabled_keeps_the_old_behavior(self, seeded, monkeypatch):
        db, store, fmp = seeded
        yf = _FakeVendor(NOW_DAY, scale=0.97)
        out = _get(store, monkeypatch, fmp, yf, fallback=False)
        assert yf.calls == []
        assert SUBSTITUTED_BARS_ATTR not in out.attrs
        assert out.attrs[STALE_BARS_ATTR] == FROZEN


class TestWritePathRefusesSubstitutes:
    @staticmethod
    def _substitute() -> pd.DataFrame:
        df = _FakeVendor(NOW_DAY, scale=0.97)(lookback_days=10)
        df.attrs["source"] = "yfinance"
        df.attrs[SUBSTITUTED_BARS_ATTR] = {
            "primary_source": "fmp", "primary_last_bar_date": FROZEN,
            "served_last_bar_date": NOW_DAY,
        }
        return df

    @pytest.mark.parametrize("writer", ["_upsert_bars", "_replace_all_bars"])
    def test_writers_raise_and_store_nothing(self, tmp_path, writer):
        db = str(tmp_path / "w.db")
        store = HistoricalStore(db_path=db)
        with pytest.raises(ValueError, match="substituted"):
            getattr(store, writer)(SYM, self._substitute(), source="yfinance")
        assert _db_rows(db).empty

    def test_live_fetch_keeps_the_marker(self, tmp_path):
        store = HistoricalStore(db_path=str(tmp_path / "lf.db"))
        sub = self._substitute()

        class _P:
            def get_intraday_bars(self, symbol, lookback_days=252, interval="1d"):
                return sub

        out = store._live_fetch(SYM, 10, _P())
        assert out.attrs[SUBSTITUTED_BARS_ATTR]["primary_last_bar_date"] == FROZEN
        assert out.attrs["source"] == "yfinance"

    def test_rebackfill_refuses_a_substitute(self, seeded, monkeypatch):
        db, store, _fmp = seeded
        before = _db_rows(db)
        sub = self._substitute()

        class _P:
            source_name = "composite"

            def get_intraday_bars(self, symbol, lookback_days=252, interval="1d"):
                return sub

        assert store._rebackfill_bars(SYM, 50, _P()) is False
        pd.testing.assert_frame_equal(_db_rows(db), before)


def test_attr_key_is_stable():
    """The pipeline and tests read this exact key."""
    assert SUBSTITUTED_BARS_ATTR == "stale_primary_substitute"



class _AlertRecorder:
    """Hand-written stand-in for ``observability.alerts.send_alert``."""

    def __init__(self) -> None:
        self.calls: list = []

    def __call__(self, level, message, channels=None, extra=None, dedup_key=None):
        self.calls.append({"level": level, "message": message, "extra": extra})


class TestFrozenPrimaryAlert:
    """A primary vendor frozen for ``_FROZEN_PRIMARY_ALERT_SESSIONS`` completed
    sessions alerts the operator at most once per symbol per ET day (the
    every-cycle "serving STALE"/substitution logs never escalated). What is
    served and stored is unchanged."""

    @pytest.fixture
    def alerts(self, monkeypatch):
        import observability.alerts as alerts_mod

        rec = _AlertRecorder()
        monkeypatch.setattr(alerts_mod, "send_alert", rec)
        return rec

    def _wait_for(self, alerts, n):
        import time as _time

        deadline = _time.monotonic() + 3.0
        while _time.monotonic() < deadline and len(alerts.calls) < n:
            _time.sleep(0.01)
        return len(alerts.calls)

    def test_no_alert_before_n_sessions(self, seeded, monkeypatch, alerts):
        db, store, fmp = seeded
        yf = _FakeVendor("2026-11-17", scale=0.97)
        # 11-17 10:00 ET: 3 completed sessions after 11-11 -> substituted, below N.
        out = _get(store, monkeypatch, fmp, yf, day="2026-11-17", hour=10)
        assert SUBSTITUTED_BARS_ATTR in out.attrs
        assert store._alert_if_primary_frozen(SYM, out.attrs[SUBSTITUTED_BARS_ATTR], hs._now_et()) == 3
        assert self._wait_for(alerts, 1) == 0

    def test_alert_fires_once_per_day_after_n_sessions(self, seeded, monkeypatch, alerts):
        db, store, fmp = seeded
        before = _db_rows(db)
        yf = _FakeVendor(NOW_DAY, scale=0.97)
        for _ in range(3):  # three cycles on the same ET day
            _get(store, monkeypatch, fmp, yf)
        assert self._wait_for(alerts, 1) == 1
        call = alerts.calls[0]
        assert call["level"] == "WARNING"
        assert SYM in call["message"] and FROZEN in call["message"]
        assert call["extra"]["frozen_sessions"] >= hs._FROZEN_PRIMARY_ALERT_SESSIONS
        # A second frozen symbol the same day shares the one universe-wide
        # key: no second alert (a vendor-wide freeze is one alert, not N).
        assert store._alert_if_primary_frozen(
            "OTHR", {"primary_source": "fmp", "primary_last_bar_date": FROZEN,
                     "served_last_bar_date": NOW_DAY}, hs._now_et(),
        ) >= hs._FROZEN_PRIMARY_ALERT_SESSIONS
        assert self._wait_for(alerts, 2) == 1
        # Next ET day: alerts again (still frozen).
        yf_next = _FakeVendor("2026-11-20", scale=0.97)
        _get(store, monkeypatch, fmp, yf_next, day="2026-11-20")
        assert self._wait_for(alerts, 2) == 2
        # Observability only: nothing persisted.
        pd.testing.assert_frame_equal(_db_rows(db), before)

    def test_unknown_primary_date_is_silent(self, tmp_path, alerts):
        store = HistoricalStore(db_path=str(tmp_path / "b.db"))
        assert store._alert_if_primary_frozen(SYM, None, datetime(2026, 11, 19, 17, tzinfo=hs._SENTIMENT_ET)) is None
        assert store._alert_if_primary_frozen(SYM, {"primary_last_bar_date": None},
                                              datetime(2026, 11, 19, 17, tzinfo=hs._SENTIMENT_ET)) is None
        assert self._wait_for(alerts, 1) == 0
