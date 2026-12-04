"""EDGAR must not starve the other sentiment sources of the per-cycle budget.

2026-12-04 09:09 ET live cycle: ``EdgarSource.fetch`` re-downloaded ~65 SEC
submissions files (4 h cache TTL expired) through the serialized EDGAR throttle,
spent the whole 60 s ``SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE`` on them and
every later symbol lost ALL sources. Fixed: no cache-miss download starts past
the cycle deadline or past ``SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE`` of it
(cache hits and the other sources keep running) and one INFO summary line is
logged per cycle. Doc: docs/known_issues/edgar_sentiment_budget_starvation_2026_12.md

No network, no real sleeps: ``requests.get`` and the EDGAR throttle are patched
and the module's ``time`` is a fake clock. Every patch is applied from a
fixture or a ``with`` block.
"""
from __future__ import annotations

import logging
import time as real_time
from datetime import datetime, timezone
from typing import List
from unittest.mock import MagicMock, patch

import pytest

from data import edgar_disk_cache as disk
from data.sentiment_sources import (
    CompositeSentimentSource,
    EdgarSource,
    SentimentDocument,
    SentimentSource,
)
from settings import settings

SINCE = datetime(2023, 11, 1, tzinfo=timezone.utc)
SYMBOLS = ["AAA", "BBB", "CCC", "DDD", "EEE"]
CIKS = {"AAA": "1", "BBB": "2", "CCC": "3", "DDD": "4", "EEE": "5", "HIT": "6"}


def _submissions() -> dict:
    return {"cik": "1", "filings": {"recent": {
        "form": ["8-K"], "filingDate": ["2023-11-02"],
        "acceptanceDateTime": ["2023-11-02T13:00:00.000Z"],
        "primaryDocDescription": ["Material event"],
        "accessionNumber": ["0001-0"], "size": [1],
    }}}


class FakeClock:
    """Delegates everything but ``monotonic``/``sleep`` to the real ``time``."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def __getattr__(self, name):
        return getattr(real_time, name)


class _Fmp(SentimentSource):
    name = "fmp_news"

    def __init__(self) -> None:
        self.symbols: List[str] = []

    def fetch(self, symbol, since):
        self.symbols.append(symbol)
        return [SentimentDocument(
            as_of=datetime(2023, 11, 2, 15, tzinfo=timezone.utc), symbol=symbol,
            source_name="fmp_news", text_content=f"{symbol} headline", raw_sentiment_score=0.1,
        )]


@pytest.fixture
def env(monkeypatch, tmp_path):
    clock = FakeClock()
    monkeypatch.setattr(disk, "_cache_root_override", tmp_path / "edgar_cache", raising=False)
    monkeypatch.setattr("data.sentiment_sources.time", clock)
    monkeypatch.setattr(settings, "EDGAR_USER_AGENT", "Test test@example.com")
    monkeypatch.setattr(settings, "EDGAR_FULLTEXT_ENABLED", False)
    monkeypatch.setattr(settings, "SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE", 100.0)
    monkeypatch.setattr(settings, "SENTIMENT_MAX_DOCUMENTS_PER_CYCLE", 10_000)
    monkeypatch.setattr(settings, "SENTIMENT_DESENTENCIZE_ENABLED", False)
    disk.write_cik_map(CIKS)
    return clock


class _Sec:
    """Counting fake for the SEC submissions download; each one costs 20 s."""

    def __init__(self, clock: FakeClock, fail_for=()) -> None:
        self.clock = clock
        self.downloads = 0
        self.throttles = 0
        self.fail_for = set(fail_for)

    def throttle(self) -> None:
        self.throttles += 1
        self.clock.now += 20.0

    def get(self, url, *a, **k):
        self.downloads += 1
        if any(f"CIK{int(CIKS[s]):010d}" in url for s in self.fail_for):
            raise RuntimeError("503 from SEC")
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json.return_value = _submissions()
        return resp

    def patched(self):
        class _Ctx:
            def __enter__(s2):
                s2.a = patch("data.edgar_fundamentals._throttle", side_effect=self.throttle)
                s2.b = patch("data.sentiment_sources.requests.get", side_effect=self.get)
                s2.a.start(), s2.b.start()

            def __exit__(s2, *exc):
                s2.b.stop(), s2.a.stop()
        return _Ctx()


def _seed_cache(symbol: str) -> None:
    disk.get_submissions(CIKS[symbol], lambda _c: _submissions(), 3600.0)


def _composite(fmp=None):
    fmp = fmp or _Fmp()
    comp = CompositeSentimentSource(sources={"fmp_news": fmp, "edgar": EdgarSource()})
    comp.reset_cycle()
    return comp, fmp


class TestEdgarSourceDeadline:
    def test_no_download_past_deadline_but_cache_hit_still_served(self, env):
        _seed_cache("HIT")
        sec = _Sec(env)
        src = EdgarSource()
        src.deadline = env.now - 1.0  # already past
        with sec.patched():
            hit = src.fetch("HIT", SINCE)
            cold = src.fetch("AAA", SINCE)
        assert [d.text_content for d in hit] == ["Material event"]
        assert cold == []
        assert sec.throttles == 0 and sec.downloads == 0

    def test_skipped_download_fabricates_nothing_and_caches_nothing(self, env):
        sec = _Sec(env)
        src = EdgarSource()
        src.deadline = env.now - 1.0
        with sec.patched():
            assert src.fetch("AAA", SINCE) == []
        assert disk.get_submissions(CIKS["AAA"], lambda _c: None, 3600.0) is None
        assert src.cycle_stats() == {"hits": 0, "misses": 1, "downloads": 0, "skipped": 1, "errors": 0}

    def test_download_before_deadline_still_happens(self, env):
        sec = _Sec(env)
        src = EdgarSource()
        src.deadline = env.now + 50.0
        with sec.patched():
            docs = src.fetch("AAA", SINCE)
        assert [d.text_content for d in docs] == ["Material event"]
        assert sec.downloads == 1


class TestEdgarShareOfBudget:
    def test_other_sources_keep_running_after_the_edgar_share_is_spent(self, env, monkeypatch):
        monkeypatch.setattr(settings, "SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE", 0.5)
        _seed_cache("HIT")
        sec = _Sec(env)
        comp, fmp = _composite()
        order = SYMBOLS + ["HIT"]
        with sec.patched():
            results = {s: comp.fetch_all(s, SINCE) for s in order}
        # 20 s per throttle wait, cut-off at 50 s of a 100 s budget: AAA and BBB
        # download. CCC passes the check at 40 s but its wait ends at 60 s, past
        # the cut, so the re-check after the wait skips it (batch review 23
        # br004; it downloaded late before).
        assert sec.downloads == 2
        # fmp_news ran for EVERY symbol, including those after the cut.
        assert fmp.symbols == order
        for s in order:
            assert any(d.source_name == "fmp_news" for d in results[s])
        # Cold symbols after the cut: no EDGAR docs; the cache hit still got them.
        assert not any(
            d.source_name == "edgar" for d in results["CCC"] + results["DDD"] + results["EEE"]
        )
        assert any(d.source_name == "edgar" for d in results["HIT"])
        st = comp._sources["edgar"].cycle_stats()
        assert st == {"hits": 1, "misses": 5, "downloads": 2, "skipped": 3, "errors": 0}

    def test_share_one_lets_edgar_use_the_whole_budget(self, env, monkeypatch):
        monkeypatch.setattr(settings, "SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE", 1.0)
        sec = _Sec(env)
        comp, _fmp = _composite()
        with sec.patched():
            for s in SYMBOLS:
                comp.fetch_all(s, SINCE)
        # cycle deadline at +100 s, 20 s per throttle wait: AAA..DDD download;
        # EEE's wait ends AT the deadline, so the re-check after it (br004)
        # skips the download instead of starting it late.
        assert sec.downloads == 4

    def test_share_setting_is_validated(self):
        from pydantic import ValidationError
        field = type(settings).__pydantic_validator__
        for bad in (0.0, -0.1, 1.5):
            with pytest.raises(ValidationError):
                field.validate_assignment(settings.model_copy(), "SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE", bad)
        assert settings.SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE == 0.5


class TestCycleSummary:
    def test_one_summary_line_with_counts(self, env, monkeypatch, caplog):
        monkeypatch.setattr(settings, "SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE", 0.5)
        _seed_cache("HIT")
        sec = _Sec(env)
        comp, _fmp = _composite()
        with sec.patched(), caplog.at_level(logging.INFO, logger="data.sentiment_sources"):
            for s in SYMBOLS + ["HIT"]:
                comp.fetch_all(s, SINCE)
            env.now += 1000.0  # past the hard deadline
            comp.fetch_all("ZZZ", SINCE)  # skipped by the cycle deadline
            comp.log_cycle_summary()
            comp.log_cycle_summary()  # once per cycle
        lines = [r.getMessage() for r in caplog.records if "cycle summary" in r.getMessage()]
        assert len(lines) == 1
        line = lines[0]
        assert "fmp_news=6 symbols attempted/6 docs" in line
        assert "edgar=6 symbols attempted/3 docs" in line
        assert "hits=1 misses=5 downloaded=2 skipped=3 (deadline/share) errors=0" in line
        assert "symbols skipped by deadline=1" in line
        assert "elapsed=" in line

    def test_news_catalyst_logs_the_summary_once_after_ingestion(self, monkeypatch):
        from signals.news_catalyst import NewsCatalystSignal
        fake = MagicMock()
        monkeypatch.setattr(settings, "SENTIMENT_INGESTION_ENABLED", True)
        monkeypatch.setattr(settings, "SENTIMENT_AUDIT_ENABLED", True)
        monkeypatch.setattr("data.sentiment_sources.get_sentiment_source", lambda: fake)
        NewsCatalystSignal()._run_multi_source_ingestion(["AAA", "BBB", "CCC"])
        assert fake.fetch_and_archive.call_count == 3
        assert fake.log_cycle_summary.call_count == 1


class TestEdgarFailuresNeverAbort:
    def test_exception_inside_edgar_does_not_abort_the_loop(self, env, monkeypatch):
        monkeypatch.setattr(settings, "SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE", 1.0)
        sec = _Sec(env, fail_for=("AAA",))
        comp, fmp = _composite()
        with sec.patched():
            results = {s: comp.fetch_all(s, SINCE) for s in ("AAA", "BBB", "CCC")}
        assert fmp.symbols == ["AAA", "BBB", "CCC"]
        assert any(d.source_name == "fmp_news" for d in results["AAA"])
        assert not any(d.source_name == "edgar" for d in results["AAA"])
        assert any(d.source_name == "edgar" for d in results["BBB"])
        # The failed download is counted as an error (br005), so
        # misses = downloads + skipped + errors.
        assert comp._sources["edgar"].cycle_stats() == {
            "hits": 0, "misses": 3, "downloads": 2, "skipped": 0, "errors": 1,
        }
