"""FMP PR 6 part B: one earnings download per symbol per cycle, and no full history.

* The news catalyst's network fallback (``run_pre_compute``) and the pipeline's
  earnings feed (``_apply_fmp_earnings``) both fetched a symbol that has no stored
  rows yet, seconds apart in the same cycle: two identical downloads (measured
  2026-12-01: 20 symbols x exactly 2). They now share one memoised payload.
* Every daemon-side caller sends ``limit=settings.FMP_EARNINGS_FETCH_LIMIT``
  (default 12); live probe 2026-12-01 (AAPL, ``limit=12``): exactly 12 rows,
  newest first, the next scheduled date first.
* An oldest-first payload under ``limit`` (never observed) is refetched in full.
"""
from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, List, Optional
from unittest.mock import patch

import pandas as pd
import pytest

import data.fmp_feeds_company as feeds
import signals.news_catalyst as nc
from data import catalyst_calendar as cc
from data.fmp_client import FMPUnavailable
from data.historical_store import HistoricalStore
from pipeline.production_steps import _apply_fmp_earnings
from settings import Settings, settings

TODAY = datetime.now(timezone.utc).date()


def _payload(n_total: int = 20, future: int = 2) -> List[dict]:
    """FMP-shaped rows, newest first: ``future`` scheduled dates, then quarters."""
    rows = []
    for i in range(n_total):
        offset = (future - i) * 91 - 40 if i < future else -(i - future) * 91 - 5
        d = TODAY + timedelta(days=offset)
        reported = i >= future
        rows.append({
            "symbol": "AAPL", "date": d.isoformat(),
            "epsActual": 1.0 + i * 0.01 if reported else None, "epsEstimated": 1.0,
            "revenueActual": 100.0 if reported else None, "revenueEstimated": 99.0,
            "lastUpdated": "2026-11-01",
        })
    return rows


class FakeFmp:
    """Stands in for ``fmp_client.earnings``; records every request."""

    def __init__(self, rows: Optional[List[dict]] = None, *, honours_limit: bool = True,
                 ascending: bool = False, delay: float = 0.0):
        self.rows = rows if rows is not None else _payload()
        self.honours_limit = honours_limit
        self.ascending = ascending
        self.delay = delay
        self.calls: List[tuple] = []
        self._lock = threading.Lock()

    def __call__(self, symbol: str, limit: Optional[int] = None) -> Any:
        with self._lock:
            self.calls.append((symbol, limit))
        if self.delay:
            time.sleep(self.delay)
        rows = list(reversed(self.rows)) if self.ascending else list(self.rows)
        if limit is not None and self.honours_limit:
            rows = rows[:limit]
        return rows


@pytest.fixture
def fake(monkeypatch):
    f = FakeFmp()
    monkeypatch.setattr(feeds.fmp_client, "earnings", f)
    return f


@pytest.fixture
def pipeline(tmp_path, monkeypatch, fake):
    real = HistoricalStore(db_path=str(tmp_path / "e.db"))
    monkeypatch.setattr("data.historical_store.HistoricalStore", lambda *a, **kw: real)
    monkeypatch.setattr(settings, "FMP_EARNINGS_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_NEWS_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
    monkeypatch.setattr(settings, "FMP_MAX_SECONDS_PER_CYCLE", 120.0)
    nc.reset_earnings_rows_cache()
    yield real
    nc.reset_earnings_rows_cache()


def _feed(symbol: str = "AAPL") -> None:
    df = pd.DataFrame([{"Symbol": symbol, "Price": 100.0, "Earnings_Date": ""}])
    _apply_fmp_earnings(df)


# ---------------------------------------------------------------------------
# 1. the double pull
# ---------------------------------------------------------------------------

class TestOneDownloadPerCycle:
    def test_catalyst_fallback_then_feed_is_one_request(self, pipeline, fake):
        assert nc.fetch_next_earnings_any("AAPL") is not None  # no stored rows: network fallback
        _feed("AAPL")                                          # the feed's DB still has nothing
        assert len(fake.calls) == 1
        assert pipeline.next_earnings_by_symbol(["AAPL"], TODAY.isoformat())["AAPL"]["next_date"]

    def test_feed_then_catalyst_is_one_request(self, pipeline, fake):
        _feed("AAPL")
        assert nc.fetch_next_earnings_any("AAPL") is not None  # reads the stored rows
        assert len(fake.calls) == 1

    def test_another_symbol_is_its_own_request(self, pipeline, fake):
        nc.fetch_next_earnings_any("AAPL")
        _feed("MSFT")
        assert sorted(s for s, _ in fake.calls) == ["AAPL", "MSFT"]


class TestMemo:
    def test_two_calls_inside_the_ttl_make_one_request(self, fake):
        a = feeds.fetch_earnings_rows("AAPL", limit=12)
        b = feeds.fetch_earnings_rows("aapl", limit=12, strict=True)
        assert len(fake.calls) == 1 and a == b and len(a) == 12

    def test_returned_rows_are_independent_copies(self, fake):
        a = feeds.fetch_earnings_rows("AAPL", limit=12)
        a[0]["eps_actual"] = 999.0
        a.clear()
        assert len(feeds.fetch_earnings_rows("AAPL", limit=12)) == 12
        assert feeds.fetch_earnings_rows("AAPL", limit=12)[0]["eps_actual"] != 999.0

    def test_different_symbol_or_limit_is_a_new_request(self, fake):
        feeds.fetch_earnings_rows("AAPL", limit=12)
        feeds.fetch_earnings_rows("MSFT", limit=12)
        feeds.fetch_earnings_rows("AAPL", limit=None)
        assert len(fake.calls) == 3

    def test_past_the_ttl_refetches(self, fake, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(feeds.time, "monotonic", lambda: clock[0])
        feeds.fetch_earnings_rows("AAPL", limit=12)
        clock[0] += feeds._EARNINGS_MEMO_SECONDS - 1
        feeds.fetch_earnings_rows("AAPL", limit=12)
        assert len(fake.calls) == 1
        clock[0] += 2
        feeds.fetch_earnings_rows("AAPL", limit=12)
        assert len(fake.calls) == 2

    def test_a_failure_is_not_memoised_but_an_empty_answer_is(self, monkeypatch):
        state = {"n": 0}

        def flaky(symbol, limit=None):
            state["n"] += 1
            if state["n"] == 1:
                raise FMPUnavailable("down")
            return []

        monkeypatch.setattr(feeds.fmp_client, "earnings", flaky)
        assert feeds.fetch_earnings_rows("AAPL", strict=True, limit=12) is None
        assert feeds.fetch_earnings_rows("AAPL", strict=True, limit=12) == []   # retried, honest empty
        assert feeds.fetch_earnings_rows("AAPL", strict=True, limit=12) == []   # memoised
        assert state["n"] == 2

    def test_four_threads_on_one_symbol_make_one_request(self, monkeypatch):
        f = FakeFmp(delay=0.15)
        monkeypatch.setattr(feeds.fmp_client, "earnings", f)
        out: list = []
        threads = [threading.Thread(target=lambda: out.append(feeds.fetch_earnings_rows("AAPL", limit=12)))
                   for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(f.calls) == 1 and len(out) == 4 and all(len(r) == 12 for r in out)


# ---------------------------------------------------------------------------
# 2. the limit
# ---------------------------------------------------------------------------

class TestLimit:
    def test_setting_default_range_and_registration(self):
        field = Settings.model_fields["FMP_EARNINGS_FETCH_LIMIT"]
        assert field.default == 12
        for bad in (-1, 501):
            with pytest.raises(ValueError):
                Settings(FMP_EARNINGS_FETCH_LIMIT=bad)
        from pilots.settings_domains import KEY_DOMAIN
        from shared.env_io import ALLOWED_KEYS

        for key in ("FMP_EARNINGS_FETCH_LIMIT", "FMP_DIVIDENDS_RECENT_LIMIT_ENABLED"):
            assert key in ALLOWED_KEYS and KEY_DOMAIN[key] == "Market Data/DB"

    def test_feed_sends_the_configured_limit(self, pipeline, fake, monkeypatch):
        monkeypatch.setattr(settings, "FMP_EARNINGS_FETCH_LIMIT", 12)
        _feed("AAPL")
        assert fake.calls == [("AAPL", 12)]

    def test_catalyst_fallback_sends_the_configured_limit(self, pipeline, fake, monkeypatch):
        monkeypatch.setattr(settings, "FMP_EARNINGS_FETCH_LIMIT", 7)
        nc.fetch_next_earnings_any("AAPL")
        assert fake.calls == [("AAPL", 7)]

    def test_catalyst_calendar_sends_the_limit_and_still_finds_the_next_date(self, fake, monkeypatch):
        monkeypatch.setattr(settings, "FMP_EARNINGS_FETCH_LIMIT", 12)
        monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
        leg = cc.earnings_leg("AAPL", TODAY, TODAY + timedelta(days=200))
        assert fake.calls == [("AAPL", 12)]
        assert leg["status"] in ("scheduled", "outside_window") and leg["date"] is not None
        full = [r for r in _payload() if date.fromisoformat(r["date"]) >= TODAY]
        assert leg["date"] == min(r["date"] for r in full)

    def test_zero_means_no_limit_everywhere(self, pipeline, fake, monkeypatch):
        monkeypatch.setattr(settings, "FMP_EARNINGS_FETCH_LIMIT", 0)
        _feed("AAPL")
        nc.reset_earnings_rows_cache()
        feeds.reset_earnings_fetch_memo()
        nc.fetch_next_earnings_any("MSFT")
        cc.earnings_leg("NVDA", TODAY, TODAY + timedelta(days=10))
        assert {lim for _, lim in fake.calls} == {None}

    def test_scripts_default_sends_none(self, fake):
        feeds.fetch_earnings_rows("AAPL")
        feeds.fetch_earnings_rows("AAPL", strict=True)
        assert fake.calls == [("AAPL", None)]


# ---------------------------------------------------------------------------
# 3. the order guard
# ---------------------------------------------------------------------------

class TestOrderGuard:
    def test_descending_and_honoured_is_one_call(self, fake):
        rows = feeds.fetch_earnings_rows("AAPL", limit=12)
        assert fake.calls == [("AAPL", 12)] and len(rows) == 12
        assert rows[0]["event_date"] > rows[-1]["event_date"]

    def test_short_payload_is_complete_and_one_call(self, monkeypatch):
        f = FakeFmp(rows=_payload(n_total=5))
        monkeypatch.setattr(feeds.fmp_client, "earnings", f)
        assert len(feeds.fetch_earnings_rows("AAPL", limit=12)) == 5
        assert len(f.calls) == 1

    def test_ascending_payload_under_limit_is_refetched_in_full(self, monkeypatch, caplog):
        f = FakeFmp(ascending=True)
        monkeypatch.setattr(feeds.fmp_client, "earnings", f)
        with caplog.at_level("WARNING", logger=feeds.logger.name):
            rows = feeds.fetch_earnings_rows("AAPL", limit=12)
        assert f.calls == [("AAPL", 12), ("AAPL", None)]
        assert len(rows) == 20  # the whole history, so the future dates are present
        assert any(r["event_date"] >= TODAY.isoformat() for r in rows)
        assert any("FMP_EARNINGS_FETCH_LIMIT=0" in m for m in caplog.messages)

    def test_the_refetched_payload_is_memoised(self, monkeypatch):
        f = FakeFmp(ascending=True)
        monkeypatch.setattr(feeds.fmp_client, "earnings", f)
        feeds.fetch_earnings_rows("AAPL", limit=12)
        feeds.fetch_earnings_rows("AAPL", limit=12)
        assert len(f.calls) == 2

    def test_newest_first_helper(self):
        from data.fmp_recent_rows import newest_first

        d = [{"date": "2027-02-04"}, {"date": "2026-10-30"}]
        assert newest_first(d) is True and newest_first(list(reversed(d))) is False
        assert newest_first(d[:1]) is None and newest_first([]) is None
        assert newest_first([{"date": "2026-10-30"}, {"date": "2026-10-30"}]) is None
        assert newest_first([{"date": None}, "x", {"date": "bad"}]) is None


# ---------------------------------------------------------------------------
# 4. what the consumers read is the same with the trimmed payload
# ---------------------------------------------------------------------------

def _store_from(tmp_path, name, payload_rows):
    store = HistoricalStore(db_path=str(tmp_path / f"{name}.db"))
    rows = [{
        "symbol": "PGR", "event_date": r["date"], "eps_actual": r["epsActual"],
        "eps_estimated": r["epsEstimated"], "revenue_actual": r["revenueActual"],
        "revenue_estimated": r["revenueEstimated"], "last_updated": r["lastUpdated"], "source": "fmp",
    } for r in payload_rows]
    store.upsert_earnings_events(rows)
    return store


class TestConsumerEquivalence:
    def test_the_newest_twelve_rows_answer_every_read_like_the_full_history(self, tmp_path):
        full = _payload(n_total=166)
        full_store = _store_from(tmp_path, "full", full)
        lim_store = _store_from(tmp_path, "lim", full[:12])
        as_of = TODAY.isoformat()
        assert full_store.next_earnings_by_symbol(["PGR"], as_of)["PGR"]["next_date"] == \
            lim_store.next_earnings_by_symbol(["PGR"], as_of)["PGR"]["next_date"]
        for kw in ({"after": as_of}, {"on_or_before": as_of, "actuals_only": True, "limit": 1}):
            assert [r["event_date"] for r in full_store.get_earnings_events("PGR", **kw)] == \
                [r["event_date"] for r in lim_store.get_earnings_events("PGR", **kw)]
        on_or_after = (TODAY - timedelta(days=3)).isoformat()
        assert full_store.latest_fetch_earnings_dates("PGR", on_or_after)["dates"] == \
            lim_store.latest_fetch_earnings_dates("PGR", on_or_after)["dates"]
        past_full = full_store.get_earnings_events("PGR", on_or_before=as_of, actuals_only=True, limit=1)[0]
        past_lim = lim_store.get_earnings_events("PGR", on_or_before=as_of, actuals_only=True, limit=1)[0]
        assert (past_full["eps_actual"], past_full["eps_estimated"]) == (past_lim["eps_actual"], past_lim["eps_estimated"])
