"""EDGAR no-refetch caching (2026-12-01): once history is stored, download only what changes.

Companyfacts change only when a company files, so the SNEQR companyfacts cache
(``data/sneqr_live_quality_facts.py``), the validation/backfill reader
(``data/sneqr_quality_facts.py::fetch_sneqr_quality_facts``) and the weekly EDGAR
backfill (``scripts/backfill_edgar_fundamentals.py``) now key their downloads on the
company's newest filing, read from the per-CIK ``submissions`` index that is shared
with the 8-K sentiment source (``data/sentiment_sources.py::EdgarSource``) through
``data/edgar_disk_cache.py``; the SEC ticker->CIK map is downloaded once a day for
the whole platform. No network: every download is a counting fake.

Pins: second run = zero companyfacts downloads when nothing new was filed, one when
something was; the safety maximum; marker unavailable / absent fallbacks; the same
cached payload gives bit-identical ratios; one submissions download per interval
shared between ``EdgarSource`` and the filing check; the CIK map downloaded once;
the backfill skip and its escape hatches.
"""

from __future__ import annotations

import copy
import json
import struct
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from data import edgar_disk_cache as disk
from data import edgar_fundamentals as ef
from data import sneqr_live_quality_facts as live
from data import sneqr_quality_facts as sq
from data.sentiment_sources import EdgarSource
from scripts import backfill_edgar_fundamentals as backfill

AS_OF = date(2023, 11, 1)
T0 = 1_700_000_000.0
DAY = 24 * 3600.0


def _pt(start, end, val, filed, form="10-Q"):
    p = {"end": end, "val": val, "filed": filed, "form": form}
    if start is not None:
        p["start"] = start
    return p


def _payload(scale: float = 1.0) -> dict:
    """Small hand-worked companyfacts (same numbers as test_sneqr_live_quality_facts:
    accrual -1/60, gross profitability 460/1200 as of 2023-11-01) plus tags SNEQR
    never reads, so a trimmed payload is genuinely smaller than the full one."""
    s = scale
    ni = [_pt("2022-01-01", "2022-03-31", 20 * s, "2022-04-25"),
          _pt("2022-04-01", "2022-06-30", 25 * s, "2022-07-25"),
          _pt("2022-07-01", "2022-09-30", 25 * s, "2022-10-25"),
          _pt("2022-01-01", "2022-12-31", 100 * s, "2023-02-15", "10-K"),
          _pt("2023-01-01", "2023-03-31", 30 * s, "2023-04-25"),
          _pt("2023-04-01", "2023-06-30", 30 * s, "2023-07-25"),
          _pt("2023-07-01", "2023-09-30", 30 * s, "2023-10-25"),
          _pt("2023-01-01", "2023-12-31", 150 * s, "2024-02-20", "10-K")]
    cfo = [_pt("2022-01-01", "2022-12-31", 80 * s, "2023-02-15", "10-K"),
           _pt("2023-01-01", "2023-12-31", 95 * s, "2024-02-20", "10-K")]
    gp = [_pt("2022-01-01", "2022-03-31", 90 * s, "2022-04-25"),
          _pt("2022-04-01", "2022-06-30", 100 * s, "2022-07-25"),
          _pt("2022-07-01", "2022-09-30", 100 * s, "2022-10-25"),
          _pt("2022-01-01", "2022-12-31", 400 * s, "2023-02-15", "10-K"),
          _pt("2023-01-01", "2023-03-31", 110 * s, "2023-04-25"),
          _pt("2023-04-01", "2023-06-30", 120 * s, "2023-07-25"),
          _pt("2023-07-01", "2023-09-30", 120 * s, "2023-10-25")]
    assets = [_pt(None, "2022-12-31", 1000.0, "2023-02-15", "10-K"),
              _pt(None, "2023-09-30", 1200.0, "2023-10-25")]
    return {"cik": 1, "entityName": "Test Co", "facts": {
        "us-gaap": {
            "NetIncomeLoss": {"units": {"USD": ni}},
            "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": cfo}},
            "GrossProfit": {"units": {"USD": gp}},
            "Assets": {"units": {"USD": assets}},
            "Liabilities": {"units": {"USD": [_pt(None, "2023-09-30", 7.0, "2023-10-25")]}},
        },
        "dei": {"EntityCommonStockSharesOutstanding": {
            "units": {"shares": [_pt(None, "2023-10-20", 10.0, "2023-10-25")]}}},
    }}


def _bits(x: float) -> bytes:
    return struct.pack("<d", float(x))


class _Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _submissions(*filings):
    """A raw SEC submissions payload from ``(form, filingDate, acceptance, description)``."""
    cols = list(zip(*filings)) if filings else [(), (), (), ()]
    return {"cik": "1", "name": "Test Co", "addresses": {"x": 1}, "filings": {
        "recent": {
            "form": list(cols[0]), "filingDate": list(cols[1]),
            "acceptanceDateTime": list(cols[2]), "primaryDocDescription": list(cols[3]),
            "accessionNumber": [f"0001-{i}" for i in range(len(filings))],
            "size": [1] * len(filings),
        },
        "files": [{"name": "CIK0000000001-submissions-001.json"}],
    }}


Q3 = ("10-Q", "2023-10-25", "2023-10-25T16:01:00.000Z", "Quarterly report")
K = ("10-K", "2024-02-20", "2024-02-20T21:05:00.000Z", "Annual report")
EIGHT_K = ("8-K", "2023-11-02", "2023-11-02T13:00:00.000Z", "Material event")
FORM4 = ("4", "2023-11-03", "2023-11-03T13:00:00.000Z", "Statement of changes")


class _Net:
    """Counting fake for every EDGAR download the cache layers make."""

    def __init__(self):
        self.payload = _payload()
        self.filings = [Q3]
        self.calls = {"cik": 0, "facts": 0, "submissions": 0}
        self.submissions_ok = True
        self.facts_ok = True

    def get_cik(self, ticker):
        self.calls["cik"] += 1
        return "0000000001"

    def fetch_companyfacts(self, cik):
        self.calls["facts"] += 1
        return (copy.deepcopy(self.payload) if self.facts_ok else {}), False

    def fetch_submissions(self, cik):
        self.calls["submissions"] += 1
        return _submissions(*self.filings) if self.submissions_ok else {}


@pytest.fixture
def net(monkeypatch):
    n = _Net()
    monkeypatch.setattr(ef, "get_cik", n.get_cik)
    # the backfill reads the CIK and the map status in one call (batch review 28 br011)
    monkeypatch.setattr(ef, "get_cik_status", lambda sym: (lambda c: (c, True))(n.get_cik(sym)))
    monkeypatch.setattr(ef, "fetch_companyfacts_status", n.fetch_companyfacts)
    monkeypatch.setattr(ef, "fetch_submissions", n.fetch_submissions)
    return n


# ---------------------------------------------------------------------------
# B1: companyfacts kept until a newer filing exists
# ---------------------------------------------------------------------------

class TestCompanyfactsKeyedOnFilings:
    def test_second_run_downloads_no_companyfacts_when_nothing_new_was_filed(self, net):
        clock = _Clock()
        _, src1 = live.load_companyfacts("AAA", now_fn=clock)
        assert src1 == "edgar" and net.calls == {"cik": 1, "facts": 1, "submissions": 1}
        clock.t += 3 * DAY  # well past the old 24 h TTL
        _, src2 = live.load_companyfacts("AAA", now_fn=clock)
        assert src2 == "cache"
        assert net.calls["facts"] == 1  # no companyfacts download
        assert net.calls["cik"] == 1  # not even a CIK lookup: the entry stores it
        assert net.calls["submissions"] == 2  # one cheap daily check, not the multi-MB payload

    def test_a_newer_filing_triggers_exactly_one_download_then_quiet_again(self, net):
        clock = _Clock()
        live.load_companyfacts("AAA", now_fn=clock)
        clock.t += 2 * DAY
        net.filings = [Q3, K]  # the company filed its 10-K
        _, src = live.load_companyfacts("AAA", now_fn=clock)
        assert src == "edgar" and net.calls["facts"] == 2
        entry = json.loads(live._cache_path("AAA").read_text())
        assert entry["filing_marker"].startswith("2024-02-20|")
        clock.t += 2 * DAY
        _, src = live.load_companyfacts("AAA", now_fn=clock)
        assert src == "cache" and net.calls["facts"] == 2

    def test_unrelated_filings_do_not_trigger_a_download(self, net):
        clock = _Clock()
        live.load_companyfacts("AAA", now_fn=clock)
        clock.t += 2 * DAY
        net.filings = [Q3, FORM4]  # Form 4 is not a form any consumer reads
        _, src = live.load_companyfacts("AAA", now_fn=clock)
        assert src == "cache" and net.calls["facts"] == 1

    def test_the_filing_check_itself_is_cached_for_a_day(self, net):
        clock = _Clock()
        live.load_companyfacts("AAA", now_fn=clock)
        clock.t += 0.5 * DAY
        live.load_companyfacts("AAA", now_fn=clock)
        live.load_companyfacts("AAA", now_fn=clock)
        assert net.calls["submissions"] == 1  # still inside the 24 h check window

    def test_entry_older_than_the_safety_maximum_is_refetched_even_with_no_new_filing(self, net):
        clock = _Clock()
        live.load_companyfacts("AAA", now_fn=clock)
        clock.t += live.CACHE_MAX_AGE_SECONDS - 60
        _, src = live.load_companyfacts("AAA", now_fn=clock)
        assert src == "cache"
        clock.t += 120
        _, src = live.load_companyfacts("AAA", now_fn=clock)
        assert src == "edgar" and net.calls["facts"] == 2

    def test_unreadable_marker_keeps_the_entry_and_does_not_hammer_edgar(self, net):
        clock = _Clock()
        live.load_companyfacts("AAA", now_fn=clock)
        net.submissions_ok = False
        clock.t += 3 * DAY
        _, src = live.load_companyfacts("AAA", now_fn=clock)
        assert src == "cache" and net.calls["facts"] == 1

    def test_entry_stored_without_a_marker_follows_the_old_24h_rule(self, net):
        net.submissions_ok = False
        clock = _Clock()
        live.load_companyfacts("AAA", now_fn=clock)
        assert json.loads(live._cache_path("AAA").read_text())["filing_marker"] is None
        clock.t += live.CACHE_TTL_SECONDS - 1
        assert live.load_companyfacts("AAA", now_fn=clock)[1] == "cache"
        clock.t += 2
        net.submissions_ok = True
        _, src = live.load_companyfacts("AAA", now_fn=clock)
        assert src == "edgar" and net.calls["facts"] == 2
        assert json.loads(live._cache_path("AAA").read_text())["filing_marker"]

    def test_a_company_with_no_relevant_filing_is_cached_not_refetched(self, net):
        net.filings = [FORM4]
        clock = _Clock()
        live.load_companyfacts("AAA", now_fn=clock)
        clock.t += 3 * DAY
        _, src = live.load_companyfacts("AAA", now_fn=clock)
        assert src == "cache" and net.calls["facts"] == 1

    def test_failed_refresh_serves_the_older_entry_instead_of_nan(self, net):
        clock = _Clock()
        first, _ = live.load_companyfacts("AAA", now_fn=clock)
        clock.t += 2 * DAY
        net.filings = [Q3, K]
        net.facts_ok = False
        again, src = live.load_companyfacts("AAA", now_fn=clock)
        assert src.startswith("cache") and again == first

    def test_spent_network_budget_serves_the_entry_without_any_check(self, net):
        clock = _Clock()
        live.load_companyfacts("AAA", now_fn=clock)
        calls = dict(net.calls)
        clock.t += 5 * DAY
        _, src = live.load_companyfacts("AAA", allow_network=False, now_fn=clock)
        assert src == "cache" and net.calls == calls

    def test_marker_is_read_before_the_download(self, net, monkeypatch):
        """A filing landing between the two requests must leave the entry looking
        STALE (so the next check refreshes), never current."""
        order = []
        real_sub, real_facts = net.fetch_submissions, net.fetch_companyfacts
        monkeypatch.setattr(ef, "fetch_submissions", lambda c: (order.append("sub"), real_sub(c))[1])
        monkeypatch.setattr(ef, "fetch_companyfacts_status", lambda c: (order.append("facts"), real_facts(c))[1])
        live.load_companyfacts("AAA", now_fn=_Clock())
        assert order == ["sub", "facts"]

    def test_same_cached_payload_gives_identical_ratios_to_a_fresh_download(self, net):
        clock = _Clock()
        fresh = live.live_sneqr_quality_inputs(["AAA"], AS_OF, now_fn=clock)
        clock.t += 3 * DAY
        cached = live.live_sneqr_quality_inputs(["AAA"], AS_OF, now_fn=clock)
        assert net.calls["facts"] == 1
        for k in ("accrual_ratio", "gross_profitability"):
            assert _bits(fresh["AAA"][k]) == _bits(cached["AAA"][k])
        assert fresh["AAA"]["accrual_ratio"] == pytest.approx(-(100 - 80) / 1200)
        assert fresh["AAA"]["gross_profitability"] == pytest.approx(460 / 1200)

    def test_a_per_ticker_failure_in_the_check_never_aborts_the_others(self, net, monkeypatch):
        def _boom(cik):
            raise RuntimeError("submissions exploded")

        clock = _Clock()
        live.load_companyfacts("AAA", now_fn=clock)
        clock.t += 2 * DAY
        monkeypatch.setattr(ef, "fetch_submissions", _boom)
        out = live.live_sneqr_quality_inputs(["AAA", "BBB"], AS_OF, now_fn=clock)
        assert out["AAA"]["accrual_ratio"] == pytest.approx(-(100 - 80) / 1200)
        assert out["BBB"]["accrual_ratio"] == pytest.approx(-(100 - 80) / 1200)


# ---------------------------------------------------------------------------
# B4: validation harness / Forecast Backfill read the same cache
# ---------------------------------------------------------------------------

class TestValidationReaderUsesTheSharedCache:
    def test_second_call_and_the_live_path_make_no_companyfacts_download(self, net):
        sq.fetch_sneqr_quality_facts("AAA", since="2022-01-01")
        assert net.calls["facts"] == 1
        sq.fetch_sneqr_quality_facts("AAA", since="2022-01-01")
        live.live_sneqr_quality_inputs(["AAA"], AS_OF)
        assert net.calls["facts"] == 1

    def test_output_is_identical_to_the_math_on_the_full_untrimmed_payload(self, net):
        full = _payload()
        frame = sq.fetch_sneqr_quality_facts("AAA", since="2022-01-01")
        assert not frame.empty
        sneqr_tags = set(sq.SNEQR_US_GAAP_CONCEPTS)
        filed = sorted({p["filed"] for t, f in full["facts"]["us-gaap"].items() if t in sneqr_tags
                        for pts in f["units"].values() for p in pts if p["filed"] >= "2022-01-01"})
        assert [d.strftime("%Y-%m-%d") for d in frame.index] == filed
        for d in filed:
            want = sq.sneqr_quality_ratios_asof(full, date.fromisoformat(d))
            got = frame.loc[pd.Timestamp(d)]
            for k in ("accrual_ratio", "gross_profitability"):
                assert _bits(got[k]) == _bits(want[k]), (d, k)

    def test_unavailable_companyfacts_give_the_same_empty_frame_as_before(self, net):
        net.facts_ok = False
        frame = sq.fetch_sneqr_quality_facts("AAA")
        assert frame.empty and list(frame.columns) == ["accrual_ratio", "gross_profitability"]


# ---------------------------------------------------------------------------
# B3: one CIK map, one submissions download per interval
# ---------------------------------------------------------------------------

_TICKERS = {"0": {"ticker": "AAPL", "cik_str": 320193}, "1": {"ticker": "MSFT", "cik_str": 789019}}


def _sec_get(counter, submissions=None):
    def _get(url, *args, **kwargs):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        if url == EdgarSource._TICKERS_URL:
            counter["tickers"] += 1
            resp.json.return_value = _TICKERS
        else:
            counter["submissions"] += 1
            resp.json.return_value = submissions or _submissions(EIGHT_K)
        return resp
    return _get


def _edgar_fetch(src, symbol="AAPL"):
    with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"), \
            patch("settings.settings.EDGAR_FULLTEXT_ENABLED", False), \
            patch("data.edgar_fundamentals._throttle"):
        return src.fetch(symbol, datetime(2023, 11, 1, tzinfo=timezone.utc))


@pytest.fixture
def fresh_cik_state(monkeypatch):
    monkeypatch.setattr(ef, "_cik_cache", {})
    ef.reset_edgar_rate_limiter()


class TestSharedCikMap:
    def test_get_cik_and_edgar_source_download_the_ticker_map_once(self, fresh_cik_state, monkeypatch):
        downloads = []

        def _http(url):
            downloads.append(url)
            return json.dumps(_TICKERS).encode()

        monkeypatch.setattr(ef, "_http_get", _http)
        assert ef.get_cik("AAPL") == "0000320193"
        counter = {"tickers": 0, "submissions": 0}
        with patch("data.sentiment_sources.requests.get", side_effect=_sec_get(counter)):
            docs = _edgar_fetch(EdgarSource())
        assert len(downloads) == 1 and counter["tickers"] == 0
        assert [d.text_content for d in docs] == ["Material event"]

    def test_edgar_source_first_then_get_cik(self, fresh_cik_state, monkeypatch):
        counter = {"tickers": 0, "submissions": 0}
        with patch("data.sentiment_sources.requests.get", side_effect=_sec_get(counter)):
            _edgar_fetch(EdgarSource())
        monkeypatch.setattr(ef, "_http_get", lambda url: pytest.fail("get_cik must use the disk map"))
        assert ef.get_cik("MSFT") == "0000789019"
        assert counter["tickers"] == 1

    def test_new_process_state_reads_the_disk_map_without_downloading(self, fresh_cik_state, monkeypatch):
        disk.write_cik_map({"AAPL": "0000320193"})
        monkeypatch.setattr(ef, "_http_get", lambda url: pytest.fail("no download expected"))
        assert ef.get_cik("AAPL") == "0000320193"
        counter = {"tickers": 0, "submissions": 0}
        with patch("data.sentiment_sources.requests.get", side_effect=_sec_get(counter)):
            _edgar_fetch(EdgarSource())
        assert counter["tickers"] == 0

    def test_map_older_than_a_day_is_downloaded_again(self, fresh_cik_state, monkeypatch):
        disk.write_cik_map({"AAPL": "0000320193"}, now=T0 - 2 * DAY)
        with patch("data.edgar_disk_cache.time.time", return_value=T0):
            assert disk.read_cik_map() is None
            assert disk.read_cik_map(allow_stale=True) == {"AAPL": "0000320193"}

    def test_stale_copy_serves_when_sec_is_down(self, fresh_cik_state, monkeypatch):
        disk.write_cik_map({"AAPL": "0000320193"}, now=1.0)  # long stale

        def _down(url):
            raise OSError("sec.gov unreachable")

        monkeypatch.setattr(ef, "_http_get", _down)
        assert ef.get_cik("AAPL") == "0000320193"

    def test_no_copy_and_sec_down_still_fails_closed(self, fresh_cik_state, monkeypatch):
        def _down(url):
            raise OSError("sec.gov unreachable")

        monkeypatch.setattr(ef, "_http_get", _down)
        assert ef.get_cik("AAPL") is None

    def test_concurrent_edgar_source_workers_still_download_it_once(self, fresh_cik_state):
        counter = {"tickers": 0, "submissions": 0}
        src = EdgarSource()
        barrier = threading.Barrier(2)

        def _w(sym):
            barrier.wait()
            _edgar_fetch(src, sym)

        with patch("data.sentiment_sources.requests.get", side_effect=_sec_get(counter)):
            ts = [threading.Thread(target=_w, args=(s,)) for s in ("AAPL", "MSFT")]
            for t in ts:
                t.start()
            for t in ts:
                t.join(timeout=10)
        assert counter["tickers"] == 1


class TestSharedSubmissions:
    def test_edgar_source_downloads_a_symbols_submissions_once_per_interval(self, fresh_cik_state):
        counter = {"tickers": 0, "submissions": 0}
        src = EdgarSource()
        with patch("data.sentiment_sources.requests.get", side_effect=_sec_get(counter)):
            for _ in range(4):  # four hourly cycles
                _edgar_fetch(src)
            assert counter["submissions"] == 1
            real = disk.time.time
            with patch("data.edgar_disk_cache.time.time",
                       side_effect=lambda: real() + disk.SUBMISSIONS_SENTIMENT_TTL_SECONDS + 60):
                _edgar_fetch(src)
        assert counter["submissions"] == 2

    def test_filing_check_reuses_the_submissions_edgar_source_just_fetched(self, fresh_cik_state, net):
        counter = {"tickers": 0, "submissions": 0}
        disk.write_cik_map({"AAPL": "0000320193"})
        with patch("data.sentiment_sources.requests.get", side_effect=_sec_get(counter, _submissions(Q3, EIGHT_K))):
            _edgar_fetch(EdgarSource())
        assert counter["submissions"] == 1
        marker = ef.current_filing_marker("0000320193", disk.SUBMISSIONS_FILING_CHECK_TTL_SECONDS)
        assert net.calls["submissions"] == 0  # served from the shared file
        assert marker.startswith("2023-11-02|")  # the 8-K is the newest relevant filing

    def test_edgar_source_reuses_the_submissions_the_filing_check_just_fetched(self, fresh_cik_state, net):
        net.filings = [Q3, EIGHT_K]
        disk.write_cik_map({"AAPL": "0000320193"})
        ef.current_filing_marker("0000320193", disk.SUBMISSIONS_FILING_CHECK_TTL_SECONDS)
        assert net.calls["submissions"] == 1
        counter = {"tickers": 0, "submissions": 0}
        with patch("data.sentiment_sources.requests.get", side_effect=_sec_get(counter)):
            docs = _edgar_fetch(EdgarSource())
        assert counter["submissions"] == 0
        assert [d.text_content for d in docs] == ["Material event"]

    def test_failed_submissions_download_is_not_cached(self, fresh_cik_state):
        disk.write_cik_map({"AAPL": "0000320193"})
        counter = {"tickers": 0, "submissions": 0}

        def _get(url, *a, **k):
            counter["submissions"] += 1
            raise RuntimeError("503")

        src = EdgarSource()
        with patch("data.sentiment_sources.requests.get", side_effect=_get):
            assert _edgar_fetch(src) == []
            assert _edgar_fetch(src) == []
        assert counter["submissions"] == 2  # retried, nothing cached

    def test_trimmed_cache_keeps_only_read_forms_and_the_original_shape(self):
        trimmed = disk.trim_submissions(_submissions(Q3, FORM4, EIGHT_K))
        recent = trimmed["filings"]["recent"]
        assert recent["form"] == ["10-Q", "8-K"]
        assert recent["filingDate"] == ["2023-10-25", "2023-11-02"]
        assert recent["primaryDocDescription"] == ["Quarterly report", "Material event"]
        assert "addresses" not in trimmed and "files" not in trimmed["filings"]

    def test_marker_picks_the_newest_relevant_filing(self):
        sub = disk.trim_submissions(_submissions(Q3, K, FORM4, EIGHT_K))
        assert disk.latest_filing_marker(sub) == "2024-02-20|2024-02-20T21:05:00.000Z"
        assert disk.latest_filing_marker(disk.trim_submissions(_submissions(FORM4))) == ""

    def test_corrupt_submissions_file_is_a_miss(self, net):
        disk.get_submissions("1", net.fetch_submissions, 100.0, now=T0)
        path = disk._submissions_path("0000000001")
        path.write_text("{not json")
        assert disk.get_submissions("1", net.fetch_submissions, 100.0, now=T0) is not None
        assert net.calls["submissions"] == 2

    def test_future_dated_submissions_file_is_not_trusted(self, net):
        disk.get_submissions("1", net.fetch_submissions, 100.0, now=T0)
        disk.get_submissions("1", net.fetch_submissions, 100.0, now=T0 - 3600)
        assert net.calls["submissions"] == 2

    def test_cache_root_is_redirected_in_tests_and_defaults_under_local_data_root(self, monkeypatch):
        from settings import settings
        assert "isolated_edgar_cache" in str(disk.cache_root())
        monkeypatch.setattr(disk, "_cache_root_override", None)
        assert disk.cache_root() == Path(settings.LOCAL_DATA_ROOT) / "edgar_cache"


# ---------------------------------------------------------------------------
# B2: the weekly backfill skips the companyfacts download when nothing new was filed
# ---------------------------------------------------------------------------

def _store():
    store = MagicMock()
    store.get_pit_report_dates.return_value = set()
    return store


PRICES = {"AAA": backfill.TradedCloses(
    "2014-12-22", "2030-01-01", pd.Series([10.0], index=pd.to_datetime(["2020-01-10"])))}


def _facts():
    return {"facts": {"us-gaap": {
        "EarningsPerShareBasic": {"units": {"USD/shares": [
            {"val": 5.0, "start": "2019-01-01", "end": "2019-12-31", "filed": "2020-01-15"}]}},
        "StockholdersEquity": {"units": {"USD": [
            {"val": 100000.0, "end": "2019-12-31", "filed": "2020-01-15"}]}},
    }}}


class TestBackfillSkipsUnchangedCompanies:
    def test_second_run_skips_the_download_when_no_newer_filing(self, net):
        net.payload = _facts()
        store = _store()
        first = backfill._process_one("AAA", store, "2015-01-01", prices=PRICES)
        assert first[3] is None and net.calls["facts"] == 1
        assert store.upsert_fundamentals_pit.call_count == 1
        second = backfill._process_one("AAA", store, "2015-01-01", prices=PRICES)
        assert second == ("AAA", 0, 0, None)
        assert net.calls["facts"] == 1
        assert store.upsert_fundamentals_pit.call_count == 1

    def test_a_newer_filing_downloads_again(self, net):
        net.payload = _facts()
        store = _store()
        backfill._process_one("AAA", store, "2015-01-01", prices=PRICES)
        net.filings = [Q3, K]
        with patch("data.edgar_disk_cache.time.time", return_value=disk.time.time() + 2 * DAY):
            backfill._process_one("AAA", store, "2015-01-01", prices=PRICES)
        assert net.calls["facts"] == 2

    def test_widened_since_still_processes(self, net):
        net.payload = _facts()
        store = _store()
        backfill._process_one("AAA", store, "2018-01-01", prices=PRICES)
        backfill._process_one("AAA", store, "2015-01-01", prices=PRICES)
        assert net.calls["facts"] == 2
        backfill._process_one("AAA", store, "2020-01-01", prices=PRICES)  # narrower: covered by the wider run
        assert net.calls["facts"] == 2

    def test_recompute_never_skips(self, net):
        net.payload = _facts()
        store = _store()
        backfill._process_one("AAA", store, "2015-01-01", prices=PRICES)
        backfill._process_one("AAA", store, "2015-01-01", recompute=True, prices=PRICES)
        assert net.calls["facts"] == 2

    def test_unreadable_marker_downloads_and_records_nothing(self, net):
        net.payload = _facts()
        net.submissions_ok = False
        store = _store()
        backfill._process_one("AAA", store, "2015-01-01", prices=PRICES)
        backfill._process_one("AAA", store, "2015-01-01", prices=PRICES)
        assert net.calls["facts"] == 2
        assert disk.read_backfill_state("AAA") is None

    def test_failed_run_does_not_record_state(self, net):
        net.facts_ok = False
        store = _store()
        # A failed fetch (not SEC's 404) is an error, not "no SEC data" (batch review 27 br001).
        assert backfill._process_one("AAA", store, "2015-01-01", prices=PRICES)[3] == "facts_fetch_failed"
        assert disk.read_backfill_state("AAA") is None
        net.facts_ok = True
        net.payload = _facts()
        backfill._process_one("AAA", store, "2015-01-01", prices=PRICES)
        assert net.calls["facts"] == 2

    def test_skip_never_changes_what_a_run_writes(self, net):
        """The rows a run with the skip state writes are exactly what an uncached run
        writes (the as-of computation is untouched)."""
        net.payload = _facts()
        store = _store()
        backfill._process_one("AAA", store, "2015-01-01", prices=PRICES)
        rows_cached_world = [c.args[1] for c in store.upsert_fundamentals_pit.call_args_list]
        ref_store = _store()
        # The first run saved its state, so the reference run must not see it, or it
        # skips and writes nothing to compare against.
        with patch.object(disk, "read_backfill_state", return_value=None):
            backfill._process_one("AAA", ref_store, "2015-01-01", prices=PRICES)
        rows_ref = [c.args[1] for c in ref_store.upsert_fundamentals_pit.call_args_list]
        assert rows_ref and len(rows_cached_world) == len(rows_ref)
        assert rows_ref[0]["pe_ratio"] == 2.0  # close 10.0 / EPS 5.0, worked by hand
        for a, b in zip(rows_cached_world, rows_ref):
            assert {k: _bits(v) for k, v in a.items()} == {k: _bits(v) for k, v in b.items()}

    def test_a_filing_still_waiting_for_its_price_is_not_marked_done(self, net):
        """The marker stays off until every filed date has a price, also on a later
        run that writes nothing new (that date is already stored, blank)."""
        net.payload = _facts()
        store = _store()
        behind = {"AAA": backfill.TradedCloses("2014-12-22", "2020-01-14", PRICES["AAA"].closes)}
        backfill._process_one("AAA", store, "2015-01-01", prices=behind)
        assert disk.read_backfill_state("AAA") is None
        store.get_pit_report_dates.side_effect = (
            lambda sym, priced_only=False, **kw: set() if priced_only else {"2020-01-15"})
        assert backfill._process_one("AAA", store, "2015-01-01", prices=behind)[1] == 0
        assert disk.read_backfill_state("AAA") is None
        assert backfill._process_one("AAA", store, "2015-01-01", prices=PRICES)[1] == 1
        assert disk.read_backfill_state("AAA") is not None
