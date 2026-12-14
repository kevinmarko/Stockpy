from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
import pytest

# Imported here, before any test patches ASVICalculator: data.trends_view reads
# compute_asvi's real signature (its lookback_weeks default) ONCE, at import time.
# _apply_google_trends_asvi imports it lazily, so without this the first import
# could happen while a test's fake ASVICalculator is patched in, raise KeyError
# 'lookback_weeks' (swallowed as non-fatal: all NaN), and pass or fail depending
# on which test ran first in the worker.
import data.trends_view  # noqa: F401
from pipeline.production_steps import _apply_google_trends_asvi
from settings import settings

#: A fixed "now" (naive UTC) and a stitch time one hour before it, so the
#: stored series is fresh under any refresh interval.
NOW = datetime(2026, 11, 20, 12, 0)
FRESH = NOW - timedelta(hours=1)

def test_disabled_gate_leaves_nan(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", False)
    df = pd.DataFrame({"Symbol": ["AAPL", "MSFT"]})
    _apply_google_trends_asvi(df)
    assert "Google_Trends_ASVI" in df.columns
    assert df["Google_Trends_ASVI"].isna().all()

def test_empty_universe_leaves_nan(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    df = pd.DataFrame({"Symbol": []})
    _apply_google_trends_asvi(df)
    assert "Google_Trends_ASVI" in df.columns
    assert df["Google_Trends_ASVI"].isna().all()

def test_exception_degrades_to_nan(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    df = pd.DataFrame({"Symbol": ["AAPL"]})
    
    # Force an exception to simulate failure
    class MockTrendsStore:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("DB Connection Failed")
            
    # _apply_google_trends_asvi does a LOCAL `from data.trends_store import
    # TrendsStore` inside its own body, so patching the name onto
    # pipeline.production_steps's module namespace has no effect -- the local
    # import re-resolves the name fresh from data.trends_store every call.
    # Patch the real source module instead (matches
    # test_normal_success_writes_values below).
    monkeypatch.setattr("data.trends_store.TrendsStore", MockTrendsStore)

    _apply_google_trends_asvi(df)
    assert "Google_Trends_ASVI" in df.columns
    assert df["Google_Trends_ASVI"].isna().all()

def test_normal_success_writes_values(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    df = pd.DataFrame({"Symbol": ["AAPL", "TSLA"]})
    
    class MockTrendsStore:
        def __init__(self, *args, **kwargs): pass
        def stitched_summary(self):
            return {"AAPL": {"stitched_at": FRESH}}
        def get_stitched_rows_bulk(self, terms):
            rows = [{"date": "2026-01-01", "value": 10}, {"date": "2026-01-02", "value": 20}]
            return {t: rows for t in terms if t == "AAPL"}
            
    class MockASVICalculator:
        # Same signature as the real ASVICalculator.compute_asvi.
        @staticmethod
        def compute_asvi(svi_series, lookback_weeks: int = 12, epsilon: float = 0.1):
            if len(svi_series) == 2:
                return pd.Series([0.5, 1.5], index=svi_series.index)
            return pd.Series()

        compute_asvi_tail = compute_asvi
            
    import pipeline.production_steps
    # Because _apply_google_trends_asvi imports them locally, we need to patch the actual module imports,
    # but the easiest is to patch the module sys.modules or just let it import and patch the classes there.
    # Wait, the function does `from data.trends_store import TrendsStore` locally.
    monkeypatch.setattr("data.trends_store.TrendsStore", MockTrendsStore)
    monkeypatch.setattr("data.trends_stitcher.ASVICalculator", MockASVICalculator)
    
    _apply_google_trends_asvi(df, now=NOW)
    
    assert df.loc[df["Symbol"] == "AAPL", "Google_Trends_ASVI"].iloc[0] == 1.5
    assert pd.isna(df.loc[df["Symbol"] == "TSLA", "Google_Trends_ASVI"].iloc[0])


def _store_returning(rows_by_sym, stitched_at=None):
    stamps = stitched_at if stitched_at is not None else {sym: FRESH for sym in rows_by_sym}

    class _Store:
        def __init__(self, *args, **kwargs):
            pass

        def stitched_summary(self):
            return {sym: {"stitched_at": at} for sym, at in stamps.items()}

        def get_stitched_rows_bulk(self, terms):
            return {t: rows_by_sym[t] for t in terms if t in rows_by_sym}

    return _Store


def test_dashboard_value_is_last_row_of_real_asvi(monkeypatch):
    """With the real ASVICalculator, the dashboard value is the ASVI of the
    last stored day (the daemon no longer stores the partial current day, so
    that is the last complete day)."""
    from data.trends_stitcher import ASVICalculator

    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    dates = pd.date_range("2026-06-01", periods=120, freq="D")
    values = [40.0 + (i % 9) for i in range(120)]
    rows = [{"date": d.date(), "value": v} for d, v in zip(dates, values)]
    monkeypatch.setattr("data.trends_store.TrendsStore", _store_returning({"AAL": rows}))

    df = pd.DataFrame({"Symbol": ["AAL"]})
    _apply_google_trends_asvi(df, now=NOW)

    expected = ASVICalculator.compute_asvi(pd.Series(values, index=[r["date"] for r in rows])).iloc[-1]
    assert df["Google_Trends_ASVI"].iloc[0] == pytest.approx(expected, abs=0)


def test_series_shorter_than_warmup_yields_nan_not_a_made_up_value(monkeypatch):
    """ASVI warm-up rows are NaN, so a term with only a few stored days has
    no ASVI rather than one computed from a forward-looking baseline."""
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    rows = [{"date": d.date(), "value": 50.0} for d in pd.date_range("2026-06-01", periods=5, freq="D")]
    monkeypatch.setattr("data.trends_store.TrendsStore", _store_returning({"AAL": rows}))

    df = pd.DataFrame({"Symbol": ["AAL"]})
    _apply_google_trends_asvi(df, now=NOW)
    assert pd.isna(df["Google_Trends_ASVI"].iloc[0])


def _rows(n=120):
    dates = pd.date_range("2026-07-01", periods=n, freq="D")
    return [{"date": d.date(), "value": 40.0 + (i % 9)} for i, d in enumerate(dates)]


def test_stale_series_yields_nan_not_its_old_value(monkeypatch):
    """A term whose downloads kept failing is frozen at its last good stitch
    (ARR sat 13 days old in the live DB, 2026-11). Its old ASVI must not be
    shown as today's. Same threshold as the Search Attention screen."""
    from data.trends_view import stale_after_hours

    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", 24.0)
    limit = timedelta(hours=stale_after_hours())
    stamps = {
        "FRESH": NOW - timedelta(hours=1),
        "EDGE": NOW - limit,
        "STALE": NOW - limit - timedelta(minutes=1),
        "ARR": NOW - timedelta(days=13),
    }
    rows = {sym: _rows() for sym in stamps}
    monkeypatch.setattr("data.trends_store.TrendsStore", _store_returning(rows, stamps))

    df = pd.DataFrame({"Symbol": list(stamps)})
    _apply_google_trends_asvi(df, now=NOW)
    got = dict(zip(df["Symbol"], df["Google_Trends_ASVI"]))
    assert not pd.isna(got["FRESH"])
    assert not pd.isna(got["EDGE"])
    assert pd.isna(got["STALE"])
    assert pd.isna(got["ARR"])


def test_unknown_age_yields_nan(monkeypatch):
    """No summary row (or a summary read that failed and returned {}) means
    the age is unknown, so the value is not shown."""
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    monkeypatch.setattr(
        "data.trends_store.TrendsStore", _store_returning({"AAL": _rows()}, stitched_at={})
    )
    df = pd.DataFrame({"Symbol": ["AAL"]})
    _apply_google_trends_asvi(df, now=NOW)
    assert pd.isna(df["Google_Trends_ASVI"].iloc[0])
