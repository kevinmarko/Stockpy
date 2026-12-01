"""FMP PR 3: the earnings feed refetches only what can have changed.

``pipeline/production_steps.py::_apply_fmp_earnings`` used to download every
symbol's full earnings history every ``FMP_EARNINGS_REFRESH_HOURS`` (12 h). Now
(``_earnings_refetch_hours``):

* a symbol with no successful fetch is fetched;
* a stored event within ``FMP_EARNINGS_NEAR_EVENT_DAYS`` of today (either
  side) keeps the 12 h cadence (the date can move; the actual lands after the
  report);
* every other symbol waits ``FMP_EARNINGS_STALE_HOURS`` (default and maximum
  48 h, jittered to 0.75-1.0x), which stays inside the paper earnings
  blackout's 72 h freshness limit.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from data.historical_store import HistoricalStore
from pipeline.production_steps import _apply_fmp_earnings, _earnings_refetch_hours
from settings import Settings, settings


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "earnings_refresh.db"
    real = HistoricalStore(db_path=str(path))
    monkeypatch.setattr("data.historical_store.HistoricalStore", lambda *a, **kw: real)
    monkeypatch.setattr(settings, "FMP_EARNINGS_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_EARNINGS_REFRESH_HOURS", 12)
    monkeypatch.setattr(settings, "FMP_EARNINGS_NEAR_EVENT_DAYS", 2)
    monkeypatch.setattr(settings, "FMP_EARNINGS_STALE_HOURS", 48)
    monkeypatch.setattr(settings, "FMP_MAX_SECONDS_PER_CYCLE", 120.0)
    real.test_path = path  # type: ignore[attr-defined]
    return real


def _today():
    return datetime.now(timezone.utc).date()


def _row(symbol: str, days_from_today: int) -> dict:
    return {
        "symbol": symbol,
        "event_date": (_today() + timedelta(days=days_from_today)).isoformat(),
        "eps_actual": None, "eps_estimated": 1.0,
        "revenue_actual": None, "revenue_estimated": None,
        "last_updated": None, "source": "fmp",
    }


def _age(store: HistoricalStore, symbol: str, hours: float) -> None:
    """Make every stored row of ``symbol`` look fetched ``hours`` ago."""
    stamp = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with sqlite3.connect(str(store.test_path)) as conn:  # type: ignore[attr-defined]
        conn.execute("UPDATE earnings_events SET fetched_at = ? WHERE symbol = ?", (stamp, symbol))


def _run(symbol: str, rows) -> int:
    df = pd.DataFrame([{"Symbol": symbol, "Price": 100.0, "Earnings_Date": ""}])
    with patch("data.fmp_feeds_company.fetch_earnings_rows", return_value=rows) as fetch:
        _apply_fmp_earnings(df)
    return fetch.call_count


class TestRefreshRule:
    def test_never_fetched_symbol_is_fetched(self, store):
        assert _run("AAPL", [_row("AAPL", 30)]) == 1

    @pytest.mark.parametrize("event_offset", [-2, -1, 0, 1, 2])
    def test_near_event_uses_the_12h_cadence(self, store, event_offset):
        store.upsert_earnings_events([_row("AAPL", event_offset), _row("AAPL", 90)])
        _age(store, "AAPL", 11)
        assert _run("AAPL", [_row("AAPL", event_offset)]) == 0
        _age(store, "AAPL", 13)
        assert _run("AAPL", [_row("AAPL", event_offset)]) == 1

    def test_far_event_waits_for_the_stale_interval(self, store):
        store.upsert_earnings_events([_row("AAPL", -60), _row("AAPL", 20)])
        _age(store, "AAPL", 13)  # past the old 12 h gate
        assert _run("AAPL", [_row("AAPL", 20)]) == 0
        _age(store, "AAPL", 35)  # below 0.75 x 48 h
        assert _run("AAPL", [_row("AAPL", 20)]) == 0
        _age(store, "AAPL", 48.5)
        assert _run("AAPL", [_row("AAPL", 20)]) == 1

    def test_event_just_outside_the_near_window_is_far(self, store):
        store.upsert_earnings_events([_row("AAPL", 3)])
        _age(store, "AAPL", 13)
        assert _run("AAPL", [_row("AAPL", 3)]) == 0

    def test_checked_none_listed_sentinel_waits_for_the_stale_interval(self, store):
        store.mark_earnings_fetched("SPY")
        _age(store, "SPY", 13)
        assert _run("SPY", []) == 0
        _age(store, "SPY", 49)
        assert _run("SPY", []) == 1

    def test_future_fetched_at_is_refetched(self, store):
        store.upsert_earnings_events([_row("AAPL", 20)])
        _age(store, "AAPL", -5)  # a clock-skewed stamp in the future
        assert _run("AAPL", [_row("AAPL", 20)]) == 1

    def test_failed_fetch_still_writes_no_sentinel(self, store):
        assert _run("AAPL", None) == 1
        assert store.latest_earnings_fetched_at("AAPL") is None


class TestRefetchHoursHelper:
    def test_stale_interval_is_jittered_within_three_quarters_to_full(self, store):
        values = {_earnings_refetch_hours(store, f"S{i}", _today().isoformat(), 12.0) for i in range(60)}
        assert all(36.0 <= v <= 48.0 for v in values)
        assert len(values) > 40
        assert _earnings_refetch_hours(store, "AAPL", _today().isoformat(), 12.0) == \
            _earnings_refetch_hours(store, "aapl", _today().isoformat(), 12.0)

    def test_never_longer_than_the_blackout_freshness_limit(self, store):
        from execution.paper_entry_rules import EARNINGS_MAX_FETCH_AGE_HOURS

        top = Settings.model_fields["FMP_EARNINGS_STALE_HOURS"].metadata
        le = [m.le for m in top if hasattr(m, "le")][0]
        assert le <= EARNINGS_MAX_FETCH_AGE_HOURS - 24
        for i in range(50):
            assert _earnings_refetch_hours(store, f"S{i}", _today().isoformat(), 12.0) <= le

    def test_stale_hours_above_48_is_rejected(self):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            Settings.__pydantic_validator__.validate_assignment(
                settings.model_copy(), "FMP_EARNINGS_STALE_HOURS", 168,
            )

    def test_read_failure_falls_back_to_the_refresh_cadence(self):
        class _Broken:
            def get_earnings_events(self, *a, **k):
                raise RuntimeError("db down")

        assert _earnings_refetch_hours(_Broken(), "AAPL", _today().isoformat(), 12.0) == 12.0

    def test_defaults(self):
        fields = Settings.model_fields
        assert fields["FMP_EARNINGS_NEAR_EVENT_DAYS"].default == 2
        assert fields["FMP_EARNINGS_STALE_HOURS"].default == 48
        assert fields["FMP_EARNINGS_REFRESH_HOURS"].default == 12
