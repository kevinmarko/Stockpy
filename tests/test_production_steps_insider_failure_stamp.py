"""Regression tests: the FMP insider feed stamps "fetched" only on a real answer.

Pipeline sweep P5 (``.claude/bug_sweep_pipeline_2026_11_findings.md``),
write-up ``docs/known_issues/insider_feed_stamp_on_failed_fetch_2026_11.md``.

Before the fix, ``pipeline/production_steps.py::_apply_fmp_insider`` called
``HistoricalStore.mark_insider_fetched`` whenever ``fetch_insider_stats``
returned ``[]``, and that fetcher returned ``[]`` on every failure too (an
outage, a 429, a rejected key). One failed request therefore suppressed the
symbol's retries for ``FMP_INSIDER_REFRESH_DAYS``. Now the step asks for
``strict=True`` (``None`` on failure) and stamps only an answered-empty fetch.

Offline: every FMP response is a mocked ``requests.get``; the store is a
temp-file ``HistoricalStore``.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from data.fmp_feeds_market import fetch_insider_stats
from pipeline.production_steps import _apply_fmp_insider
from settings import settings


def _resp(status: int = 200, *, payload=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    resp.json.return_value = payload if payload is not None else []
    return resp


@pytest.fixture
def fmp_on(monkeypatch):
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key-abc123")
    monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "FMP_INSIDER_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_INSIDER_REFRESH_DAYS", 7)
    return settings


@pytest.fixture
def real_store(tmp_path, monkeypatch):
    from data.historical_store import HistoricalStore as _HS

    store = _HS(db_path=str(tmp_path / "insider_failure_stamp_test.db"))
    monkeypatch.setattr("data.historical_store.HistoricalStore", lambda *a, **k: store)
    return store


class TestInsiderFeedStampsOnlyARealAnswer:
    def test_failed_fetch_is_not_stamped_and_is_retried_next_cycle(self, fmp_on, real_store):
        df = pd.DataFrame({"Symbol": ["AAPL"]})
        with patch("data.fmp_client.requests.get", side_effect=ConnectionError("outage")):
            _apply_fmp_insider(df)

        # The bug: a "fetched" stamp here suppressed retries for 7 days.
        assert real_store.latest_insider_fetched_at("AAPL") is None
        assert df["Insider_Buy_Sell_Ratio"].isna().all()

        # Next cycle the symbol is still due, so it is fetched again.
        payload = [{"symbol": "AAPL", "year": 2020, "quarter": 1, "acquiredDisposedRatio": 0.6}]
        df2 = pd.DataFrame({"Symbol": ["AAPL"]})
        with patch("data.fmp_client.requests.get", return_value=_resp(200, payload=payload)) as get:
            _apply_fmp_insider(df2)
        assert get.call_count == 1
        assert df2["Insider_Buy_Sell_Ratio"].iloc[0] == pytest.approx(0.6)

    def test_answered_empty_is_stamped_and_not_refetched(self, fmp_on, real_store):
        df = pd.DataFrame({"Symbol": ["NOINS"]})
        with patch("data.fmp_client.requests.get", return_value=_resp(200, payload=[])):
            _apply_fmp_insider(df)
        assert real_store.latest_insider_fetched_at("NOINS") is not None

        # A genuinely empty symbol is NOT re-fetched every cycle.
        with patch("data.fmp_client.requests.get") as get:
            _apply_fmp_insider(pd.DataFrame({"Symbol": ["NOINS"]}))
        get.assert_not_called()


class TestFetchInsiderStatsStrict:
    def test_failure_is_none_in_strict_mode_and_empty_list_by_default(self, fmp_on):
        with patch("data.fmp_client.requests.get", side_effect=ConnectionError("boom")):
            assert fetch_insider_stats("AAPL", strict=True) is None
        with patch("data.fmp_client.requests.get", side_effect=ConnectionError("boom")):
            assert fetch_insider_stats("AAPL") == []

    def test_http_429_is_none_in_strict_mode(self, fmp_on):
        with patch("data.fmp_client.requests.get", return_value=_resp(429)):
            assert fetch_insider_stats("AAPL", strict=True) is None

    def test_answered_empty_is_an_empty_list_in_strict_mode(self, fmp_on):
        with patch("data.fmp_client.requests.get", return_value=_resp(200, payload=[])):
            assert fetch_insider_stats("AAPL", strict=True) == []

    def test_items_with_no_usable_row_are_a_failure_in_strict_mode(self, fmp_on):
        payload = [{"symbol": "AAPL", "quarter": 2}]  # no year
        with patch("data.fmp_client.requests.get", return_value=_resp(200, payload=payload)):
            assert fetch_insider_stats("AAPL", strict=True) is None
        with patch("data.fmp_client.requests.get", return_value=_resp(200, payload=payload)):
            assert fetch_insider_stats("AAPL") == []

    def test_no_api_key_is_none_in_strict_mode(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_API_KEY", None)
        with patch("data.fmp_client.requests.get") as get:
            assert fetch_insider_stats("AAPL", strict=True) is None
        get.assert_not_called()
