"""Batch review 14, br004: ``paper_liquidity._fetch_daily_bars`` reads the
stored bars before the provider.

Doc: ``docs/known_issues/batch_review_14_fixes_2026_12.md``.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

import data.historical_store as hs
import data.market_data as md
import execution.paper_liquidity as pl

pytestmark = pytest.mark.real_paper_liquidity

TODAY = datetime(2026, 12, 1, 11, 0, tzinfo=ZoneInfo("America/New_York"))


def _bars(n=30, end="2026-11-30", volume=1_000_000.0):
    idx = pd.bdate_range(end=end, periods=n)
    close = 100.0 + np.arange(n) * 0.5 + (np.arange(n) % 3)
    return pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close,
                         "Volume": np.full(n, volume)}, index=idx)


class _Provider:
    def __init__(self, frame=None, exc=None):
        self.calls, self.frame, self.exc = [], frame, exc

    def get_daily_bars_between(self, symbol, start, end):
        self.calls.append((symbol, start, end))
        if self.exc:
            raise self.exc
        return self.frame


@pytest.fixture
def seams(monkeypatch):
    monkeypatch.setattr(pl, "_et_today", lambda: TODAY)
    provider = _Provider(frame=_bars(volume=7.0))
    monkeypatch.setattr(md, "get_provider", lambda: provider)
    return provider


def _stored(monkeypatch, frame):
    monkeypatch.setattr(hs.HistoricalStore, "read_stored_bars",
                        lambda self, symbol, lookback_days=3650: frame)


def test_stored_bars_serve_without_a_provider_request(seams, monkeypatch):
    _stored(monkeypatch, _bars())
    out = pl._fetch_daily_bars("AAPL")
    assert seams.calls == []
    assert out is not None and float(out["Volume"].iloc[-1]) == 1_000_000.0
    adv, sessions, dvol, _ = pl._from_bars(out)
    assert adv == pytest.approx(1_000_000.0) and sessions == pl.ADV_SESSIONS and dvol is not None


@pytest.mark.parametrize("frame", [
    pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"]),  # nothing stored
    _bars(n=5),                                                        # too few sessions
    _bars(end="2026-11-11"),                                           # frozen / stale
])
def test_store_that_cannot_serve_falls_through_to_the_provider(seams, monkeypatch, frame):
    _stored(monkeypatch, frame)
    out = pl._fetch_daily_bars("AAPL")
    assert len(seams.calls) == 1
    assert float(out["Volume"].iloc[-1]) == 7.0


def test_a_bar_dated_today_is_never_served(seams, monkeypatch):
    f = _bars(n=30, end="2026-12-01")  # includes the unfinished session
    _stored(monkeypatch, f)
    out = pl._fetch_daily_bars("AAPL")
    assert out.index.max() <= pd.Timestamp("2026-11-30")


def test_store_error_falls_through_and_nothing_available_fails_closed(monkeypatch):
    monkeypatch.setattr(pl, "_et_today", lambda: TODAY)
    monkeypatch.setattr(hs.HistoricalStore, "read_stored_bars",
                        lambda self, symbol, lookback_days=3650: (_ for _ in ()).throw(RuntimeError("db")))
    provider = _Provider(exc=RuntimeError("down"))
    monkeypatch.setattr(md, "get_provider", lambda: provider)
    monkeypatch.setattr(pl, "_fetch_profile", lambda s: None)
    info = pl.get_liquidity("ZZZ")  # the provider error is caught by the caller as today
    assert provider.calls and info.adv_shares is None and info.daily_vol is None
