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
* ``TestDividendsOnHeldShares`` / ``TestHeldShareDividendsInTheSnapshot``: only
  income earned by the shares still held counts (2026-12-30); dividends on shares
  already sold used to be credited to the ones that were left.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import pytest
import requests

import data.robinhood_portfolio as rp
from data.robinhood_orders import OrderFill
from data.robinhood_portfolio import (
    _fetch_dividend_records,
    _fetch_live_snapshot,
    account_snapshot_to_robinhood_positions,
)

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


def _fill(symbol, side, qty, day, price=10.0):
    ts = datetime.fromisoformat(f"{day}T15:00:00").replace(tzinfo=timezone.utc)
    return OrderFill(symbol=symbol, side=side, quantity=qty, price=price, timestamp=ts,
                     order_id=f"{symbol}-{side}-{day}")


_BUYS_ONLY = {"AAPL": [_fill("AAPL", "buy", 10, "2025-01-02")],
              "KO": [_fill("KO", "buy", 5, "2025-01-02")]}


def _patch(monkeypatch, records, fills=_BUYS_ONLY):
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
    monkeypatch.setattr("data.robinhood_portfolio._load_fills_by_symbol", lambda: fills)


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


def _div(amount, day=None, key="record_date"):
    return (amount, {key: day} if day else {})


class TestDividendsOnHeldShares:
    """``dividends_on_held_shares``: pro-rata income of the shares still held."""

    def test_no_sale_keeps_the_plain_sum_even_without_dates(self):
        fills = [_fill("T", "buy", 10, "2025-01-02"), _fill("T", "buy", 90, "2025-06-02")]
        assert rp.dividends_on_held_shares([_div(6.0), _div(4.0)], fills, 100) == pytest.approx(10.0)

    def test_shares_gone_without_a_stored_sale_are_unknown(self):
        """The snapshot is taken before that login's fills are stored, so the
        first one after a sale of 90 sees only the buy of 100."""
        fills = [_fill("T", "buy", 100, "2025-01-02")]
        assert rp.dividends_on_held_shares([_div(50.0, "2025-03-03")], fills, 10) is None
        # Fewer bought than held (older buys not stored, shares moved in): the sum stands.
        assert rp.dividends_on_held_shares([_div(50.0, "2025-03-03")], fills, 120) == 50.0

    def test_partial_sale_takes_its_share_of_the_income(self):
        fills = [_fill("T", "buy", 100, "2025-01-02"), _fill("T", "sell", 90, "2025-06-02")]
        assert rp.dividends_on_held_shares([_div(50.0, "2025-03-03")], fills, 10) == pytest.approx(5.0)

    def test_income_after_the_sale_is_kept_whole(self):
        fills = [_fill("T", "buy", 100, "2025-01-02"), _fill("T", "sell", 90, "2025-06-02")]
        divs = [_div(50.0, "2025-03-03"), _div(5.0, "2025-09-03")]
        assert rp.dividends_on_held_shares(divs, fills, 10) == pytest.approx(10.0)

    def test_selling_out_and_buying_back_starts_at_zero(self):
        fills = [_fill("T", "buy", 100, "2025-01-02"), _fill("T", "sell", 100, "2025-06-02"),
                 _fill("T", "buy", 100, "2025-07-02")]
        assert rp.dividends_on_held_shares([_div(300.0, "2025-03-03")], fills, 100) == 0.0

    def test_record_date_decides_not_the_payment_date(self):
        """Earned before the sale, paid after it: 90% of it belongs to the sold shares."""
        fills = [_fill("T", "buy", 100, "2025-01-02"), _fill("T", "sell", 90, "2025-06-02")]
        record = {"record_date": "2025-05-20", "payable_date": "2025-06-10",
                  "paid_at": "2025-06-11T02:00:00Z"}
        assert rp.dividends_on_held_shares([(50.0, record)], fills, 10) == pytest.approx(5.0)

    def test_a_sale_on_the_record_date_still_earned_the_dividend(self):
        fills = [_fill("T", "buy", 100, "2025-01-02"), _fill("T", "sell", 90, "2025-06-02")]
        assert rp.dividends_on_held_shares([_div(50.0, "2025-06-02")], fills, 10) == pytest.approx(5.0)

    @pytest.mark.parametrize("key", ["payable_date", "paid_at"])
    def test_payment_date_is_used_when_no_sale_falls_just_before_it(self, key):
        fills = [_fill("T", "buy", 100, "2025-01-02"), _fill("T", "sell", 90, "2025-06-02")]
        assert rp.dividends_on_held_shares([_div(50.0, "2025-03-03", key)], fills, 10) == pytest.approx(5.0)
        # Paid 9 days after the sale: who earned it cannot be told.
        assert rp.dividends_on_held_shares([_div(50.0, "2025-06-11", key)], fills, 10) is None

    @pytest.mark.parametrize("record", [{}, {"record_date": None}, {"record_date": "soon"}])
    def test_no_readable_date_is_unknown_once_there_is_a_sale(self, record):
        fills = [_fill("T", "buy", 100, "2025-01-02"), _fill("T", "sell", 90, "2025-06-02")]
        assert rp.dividends_on_held_shares([(50.0, record)], fills, 10) is None

    @pytest.mark.parametrize("quantity", [20.0, 5.0])
    def test_share_count_mismatch_is_unknown(self, quantity):
        """A split, transferred-in shares, or a sale not stored yet."""
        fills = [_fill("T", "buy", 100, "2025-01-02"), _fill("T", "sell", 90, "2025-06-02")]
        assert rp.dividends_on_held_shares([_div(50.0, "2025-03-03")], fills, quantity) is None

    def test_selling_more_than_was_bought_is_unknown(self):
        fills = [_fill("T", "sell", 90, "2025-06-02"), _fill("T", "buy", 10, "2025-07-02")]
        assert rp.dividends_on_held_shares([_div(50.0, "2025-03-03")], fills, 10) is None

    def test_unreadable_fills_are_unknown_but_no_dividends_is_a_real_zero(self):
        assert rp.dividends_on_held_shares([_div(50.0, "2025-03-03")], None, 10) is None
        assert rp.dividends_on_held_shares([], None, 10) == 0.0


class TestLoadFillsBySymbol:
    def _store(self, monkeypatch, all_fills):
        class _Store:
            def __init__(self, *a, readonly=False, **k):
                assert readonly is True

            def all_fills(self):
                return all_fills()

        monkeypatch.setattr("data.broker_fills_store.BrokerFillsStore", _Store)

    def test_groups_by_symbol(self, monkeypatch):
        a, k = _fill("AAPL", "buy", 1, "2025-01-02"), _fill("KO", "buy", 2, "2025-01-02")
        self._store(monkeypatch, lambda: [a, k])
        assert rp._load_fills_by_symbol() == {"AAPL": [a], "KO": [k]}

    def test_empty_store_is_unknown_not_no_sales(self, monkeypatch):
        """``all_fills()`` answers [] for a failed read as well."""
        self._store(monkeypatch, lambda: [])
        assert rp._load_fills_by_symbol() is None

    def test_a_raising_store_is_unknown(self, monkeypatch):
        def _boom():
            raise RuntimeError("db locked")

        self._store(monkeypatch, _boom)
        assert rp._load_fills_by_symbol() is None


class TestHeldShareDividendsInTheSnapshot:
    """End to end: Robinhood records -> position -> break-even price."""

    def _rec(self, amount, day):
        return {**_rec(amount), "record_date": day}

    def test_sold_shares_income_leaves_the_position_not_the_account_total(self, monkeypatch):
        fills = {"AAPL": [_fill("AAPL", "buy", 100, "2025-01-02"),
                          _fill("AAPL", "sell", 90, "2025-06-02")]}
        _patch(monkeypatch, [self._rec("50.00", "2025-03-03")], fills)
        snap = _fetch_live_snapshot()
        assert snap.positions["AAPL"].dividends_received == pytest.approx(5.0)
        assert snap.total_dividends == pytest.approx(50.0)
        dto = account_snapshot_to_robinhood_positions(snap)["AAPL"]
        assert dto.true_break_even == pytest.approx(149.5)  # $150 - $5 / 10 shares; was $145

    def test_unknown_fill_history_makes_only_payers_unknown(self, monkeypatch):
        _patch(monkeypatch, [self._rec("50.00", "2025-03-03")], None)
        snap = _fetch_live_snapshot()
        assert snap.positions["AAPL"].dividends_received is None
        assert snap.positions["KO"].dividends_received == 0.0
        assert snap.total_dividends == pytest.approx(50.0)
