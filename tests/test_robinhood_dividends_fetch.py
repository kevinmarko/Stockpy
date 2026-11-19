"""tests/test_robinhood_dividends_fetch.py

A failed Robinhood dividends read is "unknown" (``None``), never $0 and never a
silently truncated total (CONSTRAINT #4).

robin_stocks' ``get_dividends()`` cannot tell a failure from "no dividends":
``request_get(url, 'pagination')`` returns ``[None]`` on an HTTP error or a
reply without ``results``, and ``filter_data([None])`` returns ``[]``; when a
later page fails it prints a message and returns the pages it had.
``data.robinhood_portfolio._fetch_dividend_records`` walks the pages itself.

* ``TestFetchDividendRecords`` drives it with a fake session (no network).
* ``TestLiveSnapshotDividends`` runs the real ``_fetch_live_snapshot``
  aggregation with every robin_stocks call stubbed (the
  ``tests/test_account_snapshot_null_fields.py`` pattern).
"""
from __future__ import annotations

import logging

import pytest
import requests

import data.robinhood_portfolio as rp
from data.robinhood_portfolio import _fetch_dividend_records, _fetch_live_snapshot

_URL = "https://api.robinhood.com/dividends/"


class _Resp:
    def __init__(self, payload=None, status=200, json_exc=None):
        self._payload = payload
        self.status_code = status
        self._json_exc = json_exc

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"{self.status_code} error")

    def json(self):
        if self._json_exc is not None:
            raise self._json_exc
        return self._payload


class _Session:
    """Serves one response per URL; records every call's kwargs."""

    def __init__(self, pages: dict):
        self.pages = pages
        self.calls: list = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.pages[url]


def _rec(amount, inst="aapl-uuid", state="paid"):
    return {"state": state, "amount": amount,
            "instrument": f"https://api.robinhood.com/instruments/{inst}/"}


class TestFetchDividendRecords:
    def test_single_page(self):
        s = _Session({_URL: _Resp({"results": [_rec("1.00")], "next": None})})
        assert _fetch_dividend_records(s) == [_rec("1.00")]

    def test_pages_are_joined(self):
        p2 = _URL + "?cursor=2"
        s = _Session({
            _URL: _Resp({"results": [_rec("1.00")], "next": p2}),
            p2: _Resp({"results": [_rec("2.00")], "next": None}),
        })
        assert _fetch_dividend_records(s) == [_rec("1.00"), _rec("2.00")]

    def test_real_empty_account_is_empty_list_not_none(self):
        s = _Session({_URL: _Resp({"results": [], "next": None})})
        assert _fetch_dividend_records(s) == []

    def test_http_error_is_none(self, caplog):
        s = _Session({_URL: _Resp(status=503)})
        with caplog.at_level(logging.WARNING, logger="data.robinhood_portfolio"):
            assert _fetch_dividend_records(s) is None
        assert "unknown, not $0" in caplog.text

    def test_failed_later_page_is_none_not_truncated(self):
        """robin_stocks returns page 1 alone here; that undercounts."""
        p2 = _URL + "?cursor=2"
        s = _Session({
            _URL: _Resp({"results": [_rec("1.00")], "next": p2}),
            p2: _Resp(status=500),
        })
        assert _fetch_dividend_records(s) is None

    @pytest.mark.parametrize("payload", [{"detail": "x"}, {"results": None}, {"results": "x"}, ["x"]])
    def test_missing_or_non_list_results_is_none(self, payload):
        s = _Session({_URL: _Resp(payload)})
        assert _fetch_dividend_records(s) is None

    def test_unparseable_json_is_none(self):
        s = _Session({_URL: _Resp(json_exc=ValueError("not json"))})
        assert _fetch_dividend_records(s) is None

    def test_transport_error_is_none(self):
        class _Boom:
            def get(self, url, **kwargs):
                raise requests.exceptions.ConnectionError("down")
        assert _fetch_dividend_records(_Boom()) is None

    def test_runaway_next_chain_is_none(self, monkeypatch):
        monkeypatch.setattr(rp, "_DIVIDEND_MAX_PAGES", 3)
        s = _Session({_URL: _Resp({"results": [_rec("1.00")], "next": _URL})})
        assert _fetch_dividend_records(s) is None
        assert len(s.calls) == 3

    def test_every_page_call_has_a_timeout(self):
        p2 = _URL + "?cursor=2"
        s = _Session({
            _URL: _Resp({"results": [], "next": p2}),
            p2: _Resp({"results": [], "next": None}),
        })
        _fetch_dividend_records(s)
        assert [kw.get("timeout") for _, kw in s.calls] == [rp._DIVIDEND_PAGE_TIMEOUT_SECONDS] * 2


_HOLDINGS = {
    "AAPL": {"quantity": "10", "average_buy_price": "150", "price": "180",
             "equity": "1800", "id": "aapl-uuid", "name": "Apple"},
    "KO": {"quantity": "5", "average_buy_price": "60", "price": "62",
           "equity": "310", "id": "ko-uuid", "name": "Coca-Cola"},
}


def _patch(monkeypatch, records):
    monkeypatch.setenv("RH_LOGIN_WORKER", "1")
    monkeypatch.setattr("data.robinhood_portfolio._settings.RH_USERNAME", "user@example.com")
    monkeypatch.setattr("data.robinhood_portfolio._settings.RH_PASSWORD", "pw")
    monkeypatch.setattr("data.robinhood_portfolio.r.login",
                        lambda username, password, **kwargs: {"access_token": "t"})
    monkeypatch.setattr("data.robinhood_session.ensure_session_pickle", lambda: None)
    monkeypatch.setattr("data.robinhood_session.backup_session_pickle", lambda: None)
    monkeypatch.setattr("data.robinhood_portfolio.r.build_holdings", lambda: _HOLDINGS)
    monkeypatch.setattr("data.robinhood_portfolio._fetch_dividend_records", lambda: records)
    monkeypatch.setattr("data.robinhood_portfolio.r.load_portfolio_profile",
                        lambda: {"equity": "2110.00"})
    monkeypatch.setattr("data.robinhood_portfolio.r.load_account_profile",
                        lambda: {"buying_power": "500.00"})


class TestLiveSnapshotDividends:
    def test_failed_read_is_unknown_everywhere(self, monkeypatch):
        _patch(monkeypatch, None)
        snap = _fetch_live_snapshot()
        assert snap.total_dividends is None
        assert all(p.dividends_received is None for p in snap.positions.values())
        # The rest of the snapshot is unaffected.
        assert snap.total_equity == pytest.approx(2110.0)
        assert snap.positions["AAPL"].quantity == pytest.approx(10.0)

    def test_real_records_sum_as_before(self, monkeypatch):
        _patch(monkeypatch, [_rec("1.50"), _rec("0.50", state="reinvested"),
                             _rec("2.00", inst="ko-uuid"), _rec("9.00", state="pending")])
        snap = _fetch_live_snapshot()
        assert snap.positions["AAPL"].dividends_received == pytest.approx(2.0)
        assert snap.positions["KO"].dividends_received == pytest.approx(2.0)
        assert snap.total_dividends == pytest.approx(4.0)

    def test_no_dividends_is_a_measured_zero(self, monkeypatch):
        _patch(monkeypatch, [])
        snap = _fetch_live_snapshot()
        assert snap.total_dividends == 0.0
        assert all(p.dividends_received == 0.0 for p in snap.positions.values())

    @pytest.mark.parametrize("amount", [None, "", "abc", "nan"])
    def test_unparseable_paid_amount_makes_that_symbol_and_total_unknown(self, monkeypatch, amount):
        """Used to be skipped (or read as 0 via ``or 0.0``), undercounting."""
        _patch(monkeypatch, [_rec(amount), _rec("2.00", inst="ko-uuid")])
        snap = _fetch_live_snapshot()
        assert snap.positions["AAPL"].dividends_received is None
        assert snap.positions["KO"].dividends_received == pytest.approx(2.0)
        assert snap.total_dividends is None

    def test_unparseable_amount_on_non_paid_record_is_ignored(self, monkeypatch):
        _patch(monkeypatch, [_rec("abc", state="pending"), _rec("1.00")])
        snap = _fetch_live_snapshot()
        assert snap.total_dividends == pytest.approx(1.0)

    def test_record_without_instrument_makes_only_total_unknown(self, monkeypatch):
        _patch(monkeypatch, [{"state": "paid", "amount": "3.00"}, _rec("1.00")])
        snap = _fetch_live_snapshot()
        assert snap.total_dividends is None
        assert snap.positions["AAPL"].dividends_received == pytest.approx(1.0)

    def test_sold_symbol_counts_toward_total_only(self, monkeypatch):
        _patch(monkeypatch, [_rec("5.00", inst="sold-uuid"), _rec("1.00")])
        snap = _fetch_live_snapshot()
        assert snap.total_dividends == pytest.approx(6.0)
        assert snap.positions["AAPL"].dividends_received == pytest.approx(1.0)

    def test_unknown_dividends_round_trip_through_the_db(self, monkeypatch, tmp_path):
        from data.historical_store import HistoricalStore
        _patch(monkeypatch, None)
        snap = _fetch_live_snapshot()
        store = HistoricalStore(db_path=str(tmp_path / "h.db"))
        store.save_account_snapshot(snap)
        back = store.latest_account_snapshot()
        assert back.total_dividends is None
        assert all(p.dividends_received is None for p in back.positions.values())
