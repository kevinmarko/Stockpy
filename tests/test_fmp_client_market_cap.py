"""Tests for data/fmp_client.py::historical_market_cap (L8's share-class
screen input until 2026-12-22; no production caller now). ``_fmp_get`` is replaced; no network."""
from __future__ import annotations

import pytest

from data import fmp_client


def test_windows_cover_the_range_once_and_rows_come_back_sorted(monkeypatch):
    calls = []

    def fake(path, params):
        calls.append((path, params["from"], params["to"]))
        return [{"symbol": "X", "date": params["to"], "marketCap": 2.0},
                {"symbol": "X", "date": params["from"], "marketCap": 1.0}]

    monkeypatch.setattr(fmp_client, "_fmp_get", fake)
    rows = fmp_client.historical_market_cap("X", from_date="2009-01-01", to_date="2018-06-30")
    assert {c[0] for c in calls} == {"historical-market-capitalization"}
    spans = [(c[1], c[2]) for c in calls]
    assert spans == [("2009-01-01", "2012-12-31"), ("2013-01-01", "2016-12-31"), ("2017-01-01", "2018-06-30")]
    dates = [r["date"] for r in rows]
    assert dates == sorted(dates) and len(dates) == len(set(dates)) == 6


def test_a_failed_window_raises_rather_than_returning_a_partial_history(monkeypatch):
    def fake(path, params):
        if params["from"] > "2012":
            raise fmp_client.FMPUnavailable("down")
        return []

    monkeypatch.setattr(fmp_client, "_fmp_get", fake)
    with pytest.raises(fmp_client.FMPUnavailable):
        fmp_client.historical_market_cap("X", from_date="2009-01-01", to_date="2018-06-30")
    monkeypatch.setattr(fmp_client, "_fmp_get", lambda p, q: {"error": "x"})
    with pytest.raises(fmp_client.FMPUnavailable):
        fmp_client.historical_market_cap("X", from_date="2009-01-01", to_date="2010-01-01")
