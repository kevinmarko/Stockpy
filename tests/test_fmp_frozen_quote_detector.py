"""Tests for data/frozen_quote_detector.py (fully offline).

The detector records which symbols FMP's /quote has stopped updating
(docs/known_issues/fmp_quote_frozen_paper_close_rejected_2026_11_16.md). It is
measurement only: no FMP call, no price change.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from data import frozen_quote_detector as fqd
from data.market_data import Quote

# Friday 2026-11-20 22:00 UTC: the 11-20 session (closed 16:00 ET) is the last completed one.
NOW = datetime(2026, 11, 20, 22, 0, tzinfo=timezone.utc)
CUTOFF = datetime(2026, 11, 20, 14, 30, tzinfo=timezone.utc) - timedelta(seconds=900)


def _q(sym, ts, source="fmp", price=10.0):
    return Quote(symbol=sym, price=price, bid=None, ask=None, timestamp=ts, source=source, is_stale=False)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    from settings import settings as live_settings

    monkeypatch.setattr(live_settings, "OUTPUT_DIR", str(tmp_path))
    fqd.reset_for_tests()
    yield
    fqd.reset_for_tests()


def _report(tmp_path):
    return json.loads((tmp_path / fqd.REPORT_FILENAME).read_text())


class TestClassify:
    def test_old_timestamp_is_frozen(self):
        status, ts = fqd.classify_quote(_q("ET", datetime(2026, 10, 16, 19, 35, tzinfo=timezone.utc)), CUTOFF)
        assert status == "frozen" and ts is not None

    def test_recent_timestamp_is_fresh(self):
        assert fqd.classify_quote(_q("AAPL", NOW), CUTOFF)[0] == "fresh"

    def test_missing_timestamp_is_unknown_never_fresh(self):
        assert fqd.classify_quote(_q("ET", None), CUTOFF)[0] == "unknown"

    def test_non_fmp_quote_is_not_classified(self):
        assert fqd.classify_quote(_q("ET", None, source="yfinance"), CUTOFF) == (None, None)

    def test_check_off_when_cutoff_none(self):
        assert fqd.classify_quote(_q("ET", None), None) == (None, None)

    def test_naive_timestamp_read_as_utc(self):
        naive = datetime(2026, 10, 16, 19, 35)
        assert fqd.classify_quote(_q("ET", naive), CUTOFF)[0] == "frozen"


class TestObserve:
    def test_frozen_symbol_written_with_quote_date(self, tmp_path):
        old = datetime(2026, 10, 16, 19, 35, tzinfo=timezone.utc)
        out = fqd.observe_quotes({"ET": _q("ET", old, price=20.245), "AAPL": _q("AAPL", NOW)}, CUTOFF, now=NOW)
        assert out == {"ET": "frozen", "AAPL": "fresh"}
        rep = _report(tmp_path)
        assert list(rep["symbols"]) == ["ET"]
        assert rep["symbols"]["ET"]["quote_date"] == "2026-10-16"
        assert rep["symbols"]["ET"]["quote_price"] == 20.245
        assert rep["frozen_count"] == 1 and rep["unknown_count"] == 0
        assert list(tmp_path.glob("*.tmp")) == []  # atomic write left no temp file

    def test_unknown_recorded_separately(self, tmp_path):
        fqd.observe_quotes({"XYZ": _q("XYZ", None)}, CUTOFF, now=NOW)
        rep = _report(tmp_path)
        assert rep["symbols"]["XYZ"]["status"] == "unknown"
        assert rep["symbols"]["XYZ"]["quote_date"] is None
        assert rep["unknown_count"] == 1

    def test_warning_once_per_symbol_per_day(self, caplog):
        old = datetime(2026, 10, 16, 19, 35, tzinfo=timezone.utc)
        with caplog.at_level(logging.WARNING, logger=fqd.logger.name):
            fqd.observe_quotes({"ET": _q("ET", old)}, CUTOFF, now=NOW)
            fqd.observe_quotes({"ET": _q("ET", old)}, CUTOFF, now=NOW + timedelta(minutes=5))
            assert sum("FMP quote frozen: ET" in r.getMessage() for r in caplog.records) == 1
            fqd.observe_quotes({"ET": _q("ET", old)}, CUTOFF, now=NOW + timedelta(days=1))
            assert sum("FMP quote frozen: ET" in r.getMessage() for r in caplog.records) == 2

    def test_warning_dedup_survives_restart(self, caplog):
        old = datetime(2026, 10, 16, 19, 35, tzinfo=timezone.utc)
        fqd.observe_quotes({"ET": _q("ET", old)}, CUTOFF, now=NOW)
        fqd.reset_for_tests()  # simulated daemon restart: state reloads from the file
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=fqd.logger.name):
            fqd.observe_quotes({"ET": _q("ET", old)}, CUTOFF, now=NOW + timedelta(minutes=5))
        assert not any("FMP quote frozen" in r.getMessage() for r in caplog.records)

    def test_symbol_leaves_report_once_fresh(self, tmp_path):
        old = datetime(2026, 10, 16, 19, 35, tzinfo=timezone.utc)
        fqd.observe_quotes({"ET": _q("ET", old)}, CUTOFF, now=NOW)
        fqd.observe_quotes({"ET": _q("ET", NOW)}, CUTOFF, now=NOW + timedelta(hours=1))
        assert _report(tmp_path)["symbols"] == {}

    def test_partial_batch_keeps_other_frozen_symbols(self, tmp_path):
        old = datetime(2026, 10, 16, 19, 35, tzinfo=timezone.utc)
        fqd.observe_quotes({"ET": _q("ET", old)}, CUTOFF, now=NOW)
        fqd.observe_quotes({"AAPL": _q("AAPL", NOW)}, CUTOFF, now=NOW + timedelta(minutes=1))
        assert "ET" in _report(tmp_path)["symbols"]

    def test_persist_false_writes_nothing(self, tmp_path):
        old = datetime(2026, 10, 16, 19, 35, tzinfo=timezone.utc)
        out = fqd.observe_quotes({"ET": _q("ET", old)}, CUTOFF, now=NOW, persist=False)
        assert out == {"ET": "frozen"}
        assert not (tmp_path / fqd.REPORT_FILENAME).exists()

    def test_never_raises_on_garbage(self):
        assert fqd.observe_quotes({"ET": object()}, CUTOFF, now=NOW) == {}  # no FMP source: not classified
        assert fqd.observe_quotes(None, CUTOFF) == {}

    def test_write_failure_is_logged_not_raised(self, caplog):
        old = datetime(2026, 10, 16, 19, 35, tzinfo=timezone.utc)
        with patch.object(fqd, "_write_report", side_effect=OSError("disk full")):
            with caplog.at_level(logging.WARNING, logger=fqd.logger.name):
                out = fqd.observe_quotes({"ET": _q("ET", old)}, CUTOFF, now=NOW)
        assert out == {"ET": "frozen"}
        assert any("could not write" in r.getMessage() for r in caplog.records)


class TestWiredIntoPriceProvider:
    @patch("data.market_data.get_provider")
    def test_get_latest_prices_records_frozen_symbol(self, mock_get_provider, tmp_path):
        from settings import settings as live_settings

        now = datetime.now(timezone.utc)
        mock_get_provider.return_value.get_quotes_batch.return_value = {
            "ET": _q("ET", now - timedelta(days=30), price=20.245),
            "AAPL": _q("AAPL", now, price=220.5),
        }
        with patch.object(live_settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0), \
                patch.object(live_settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", False):
            from pilots.price_provider import get_latest_prices

            prices = get_latest_prices(["ET", "AAPL"])
        assert "ET" not in prices and prices["AAPL"] == 220.5  # behavior unchanged
        assert list(_report(tmp_path)["symbols"]) == ["ET"]


class TestPreflightCheck:
    def test_no_report_passes_without_warning(self):
        from scripts.preflight_check import check_fmp_frozen_quotes

        r = check_fmp_frozen_quotes()
        assert r.passed and not r.warning

    def test_frozen_report_warns_not_fails(self):
        from scripts.preflight_check import check_fmp_frozen_quotes

        fqd.observe_quotes({"ET": _q("ET", datetime(2026, 10, 16, 19, 35, tzinfo=timezone.utc))}, CUTOFF, now=NOW)
        r = check_fmp_frozen_quotes()
        assert r.passed and r.warning
        assert "ET" in r.reason and "2026-10-16" in r.reason
