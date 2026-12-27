"""tests/test_fmp_paper_broker_fmp_outage_yahoo_fallback.py

FMP outage -> Yahoo fallback for regular-hours PAPER fills (2026-12-01,
branch fmp-outage-yahoo-fills; docs/known_issues/fmp_data_usage_limit_2026_11.md).

On 2026-11-30 FMP's data-usage limit was hit and every regular-hours paper
order was rejected ("FMP quote failed"), and every sleeve sized nothing
(get_live_quote_price is FMP-only). With
PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED (default on) a regular-hours
order whose FMP /quote CALL fails with an outage is priced at Yahoo's latest
1-minute trade under the same freshness rule as FMP. Covered here:

* data/fmp_client.py: ``FMPUnavailable.kind`` / ``is_outage`` and the
  "limit reach" body (quota, never a dead-endpoint latch).
* which FMP failures qualify (outage) and which never do (setup problems);
* every freshness / session / settings condition, failing closed;
* extended hours stay FMP-only;
* get_live_quote_price uses the same fallback, and sizing + fill share one
  memoised Yahoo quote; the per-cycle fetch cap;
* the split guard for held symbols;
* fail-closed tagging (quote_source on every regular fill);
* a guard that the fallback is reachable only from the paper broker.

No network: Yahoo (YFinanceProvider.get_latest_trade), FMP (fmp_client.quote),
the session clock and the liquidity lookup are all patched.
"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from data import fmp_client
from data.fmp_client import (
    FMPNotFound,
    FMPRequestSkipped,
    FMPUnavailable,
    _fmp_get,
    is_endpoint_out_of_plan,
    is_outage,
    reset_fmp_rate_limiter,
)
from execution import fmp_paper_broker as fpb
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.fmp_paper_broker import FMPPaperBroker
from settings import settings

_LATEST_TRADE = "data.market_data.YFinanceProvider.get_latest_trade"
# Tuesday 2026-12-01, 11:00 ET (regular session); the open is 14:30 UTC.
NOW = datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)
OPEN = datetime(2026, 12, 1, 14, 30, tzinfo=timezone.utc)
PRE_START = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def _db_url() -> str:
    return "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="fmp_outage_"), "paper.db")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    """Regular session at NOW, fallback on, FMP fallback chain on, no
    liquidity network."""
    monkeypatch.setattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0, raising=False)
    monkeypatch.setattr(settings, "PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE", 400, raising=False)
    monkeypatch.setattr(settings, "FMP_FALLBACK_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", False, raising=False)
    monkeypatch.setattr(fpb, "_wall_clock_utc", lambda: NOW)
    _set_session(monkeypatch, "regular")
    monkeypatch.setattr("execution.paper_liquidity.get_liquidity", lambda *a, **k: None)
    fpb._YAHOO_OUTAGE_MEMO.clear()
    fpb._YAHOO_OUTAGE_FETCHES.clear()
    yield
    fpb._YAHOO_OUTAGE_MEMO.clear()
    fpb._YAHOO_OUTAGE_FETCHES.clear()


def _set_session(monkeypatch, session, pre_window=True):
    monkeypatch.setattr("shared.market_hours.paper_session", lambda now, **k: session)
    monkeypatch.setattr(
        "shared.market_hours.paper_session_window",
        lambda now, s: ((PRE_START, OPEN) if (s == "pre" and pre_window) else None),
    )


def _intent(coid, *, symbol="AAPL", side=OrderSide.BUY, qty=10.0, session="regular",
            order_type=OrderType.MARKET, limit_price=None, strategy_id="main_pipeline"):
    return OrderIntent(
        strategy_id=strategy_id, symbol=symbol, side=side, qty=qty, order_type=order_type,
        limit_price=limit_price, client_order_id=coid, session=session,
    )


def _trade(age_s=30.0, price=101.25):
    return price, NOW - timedelta(seconds=age_s)


def _outage():
    return FMPUnavailable("FMP returned HTTP 429 for 'quote'.", kind="http_429")


def _submit(broker, intent, fmp_effect, trade=None, trade_effect=None):
    kw = {"side_effect": trade_effect} if trade_effect is not None else {"return_value": trade}
    q = {"side_effect": fmp_effect} if isinstance(fmp_effect, BaseException) else {"return_value": fmp_effect}
    with patch("data.fmp_client.quote", **q), patch(_LATEST_TRADE, **kw) as latest:
        result = asyncio.run(broker.submit_order(intent))
    return result, latest


def _stored_fill_context(broker, coid):
    from data.paper_account_store import PaperOrder
    from db_config import session_scope

    with session_scope(broker.store.Session) as session:
        row = session.query(PaperOrder).filter_by(client_order_id=coid).first()
        raw = row.fill_context_json if row is not None else None
    return json.loads(raw) if raw else None


def _qty(broker, symbol="AAPL", strategy_id="main_pipeline"):
    from data.paper_account_store import PaperPosition
    from db_config import session_scope

    with session_scope(broker.store.Session) as session:
        row = session.query(PaperPosition.qty).filter_by(symbol=symbol, strategy_id=strategy_id).first()
    return float(row[0]) if row else 0.0


# ---------------------------------------------------------------------------
# data/fmp_client.py: kinds, is_outage, "limit reach"
# ---------------------------------------------------------------------------

class TestIsOutage:
    @pytest.mark.parametrize("exc", [
        FMPUnavailable("x", kind="http_429"),
        FMPUnavailable("x", kind="http_quota"),
        FMPUnavailable("x", kind="http_5xx"),
        FMPUnavailable("x", kind="transport"),
        FMPUnavailable("x", kind="http_402_quota"),
        FMPUnavailable("x", kind="retries_exhausted"),
        FMPRequestSkipped("x", "cooldown"),
        FMPRequestSkipped("x", "byte_budget"),
    ])
    def test_outage(self, exc):
        assert is_outage(exc) is True

    @pytest.mark.parametrize("exc", [
        FMPUnavailable("x", kind="auth_401"),
        FMPUnavailable("x", kind="entitlement"),
        FMPUnavailable("x", kind="param_value_refused"),
        FMPUnavailable("x", kind="unparseable"),
        FMPUnavailable("x"),  # no kind: unknown cause, fail closed
        FMPNotFound("x"),
        FMPRequestSkipped("x", "no_api_key"),
        FMPRequestSkipped("x", "dead_endpoint"),
        FMPRequestSkipped("x", "dead_param_value"),
        RuntimeError("boom"),
        ValueError("bad"),
    ])
    def test_not_outage(self, exc):
        assert is_outage(exc) is False


def _resp(status=200, *, text=None, payload=None):
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    if text is not None:
        resp.text = text
        resp.content = text.encode()
    resp.json.return_value = payload if payload is not None else [{"symbol": "AAPL"}]
    return resp


@pytest.fixture
def fmp_live(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key-abc123")
    monkeypatch.setattr(settings, "FMP_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 2)
    monkeypatch.setattr(settings, "FMP_RETRY_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 5)
    monkeypatch.setattr(settings, "FMP_COOLDOWN_SECONDS", 300.0)
    monkeypatch.setattr(fmp_client, "_fmp_throttle_state_path_override", tmp_path / "fmp.state")
    monkeypatch.setattr(fmp_client.time, "sleep", lambda s: None)
    reset_fmp_rate_limiter()
    yield
    reset_fmp_rate_limiter()


_LIMIT_BODY = json.dumps({
    "Error Message": "Limit Reach . Please upgrade your plan or visit our documentation for more details",
})


class TestLimitReachIsQuota:
    @pytest.mark.parametrize("status", [200, 402, 403])
    def test_limit_reach_body_is_quota_and_never_latches(self, fmp_live, status):
        resp = _resp(status, text=_LIMIT_BODY, payload=json.loads(_LIMIT_BODY))
        with patch("data.fmp_client.requests.get", return_value=resp):
            with pytest.raises(FMPUnavailable) as ei:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert ei.value.kind == "http_quota"
        assert is_outage(ei.value)
        assert not is_endpoint_out_of_plan("quote")
        # The next call goes out (not skipped as a dead endpoint).
        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 1

    def test_limit_reach_counts_toward_the_cooldown(self, fmp_live, monkeypatch):
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 2)
        resp = _resp(200, text=_LIMIT_BODY, payload=json.loads(_LIMIT_BODY))
        with patch("data.fmp_client.requests.get", return_value=resp):
            for _ in range(2):
                with pytest.raises(FMPUnavailable):
                    _fmp_get("quote", {"symbol": "AAPL"})
        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            with pytest.raises(FMPRequestSkipped) as ei:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 0
        assert ei.value.cause == "cooldown" and is_outage(ei.value)

    def test_a_429_with_the_limit_body_is_http_quota(self, fmp_live, monkeypatch):
        monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 0)
        with patch("data.fmp_client.requests.get", return_value=_resp(429, text=_LIMIT_BODY)):
            with pytest.raises(FMPUnavailable) as ei:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert ei.value.kind == "http_quota"

    def test_retry_exhaustion_keeps_an_outage_kind(self, fmp_live):
        with patch("data.fmp_client.requests.get", return_value=_resp(503)):
            with pytest.raises(FMPUnavailable) as ei:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert ei.value.kind == "http_5xx" and is_outage(ei.value)

    def test_a_429_is_http_429(self, fmp_live, monkeypatch):
        monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 0)
        with patch("data.fmp_client.requests.get", return_value=_resp(429, text="Too Many Requests")):
            with pytest.raises(FMPUnavailable) as ei:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert ei.value.kind == "http_429"

    def test_transport_error_is_transport(self, fmp_live):
        import requests

        with patch("data.fmp_client.requests.get", side_effect=requests.ConnectionError("reset")):
            with pytest.raises(FMPUnavailable) as ei:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert ei.value.kind == "transport"

    def test_a_real_entitlement_body_still_latches(self, fmp_live):
        body = {"Error Message": "Exclusive Endpoint : This endpoint is not available under your current subscription"}
        with patch("data.fmp_client.requests.get",
                   return_value=_resp(200, text=json.dumps(body), payload=body)):
            with pytest.raises(FMPUnavailable) as ei:
                _fmp_get("insider-trading", {"symbol": "AAPL"})
        assert ei.value.kind == "entitlement" and not is_outage(ei.value)
        assert is_endpoint_out_of_plan("insider-trading")

    def test_data_mentioning_a_limit_reached_is_data(self, fmp_live):
        """A real (list) response whose text happens to say "limit reached"
        is returned as data, never read as a quota refusal."""
        payload = [{"title": "Congress: debt limit reached", "text": "..."}]
        with patch("data.fmp_client.requests.get",
                   return_value=_resp(200, text=json.dumps(payload), payload=payload)):
            assert _fmp_get("news/stock", {"symbols": "AAPL"}) == payload

    def test_401_and_404_kinds(self, fmp_live):
        with patch("data.fmp_client.requests.get", return_value=_resp(401, text="no")):
            with pytest.raises(FMPUnavailable) as ei:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert ei.value.kind == "auth_401" and not is_outage(ei.value)
        with patch("data.fmp_client.requests.get", return_value=_resp(404, text="no")):
            with pytest.raises(FMPNotFound) as ei2:
                _fmp_get("quote", {"symbol": "ZZZZ"})
        assert not is_outage(ei2.value)


# ---------------------------------------------------------------------------
# submit_order
# ---------------------------------------------------------------------------

_OUTAGES = [
    FMPUnavailable("429", kind="http_429"),
    FMPUnavailable("limit", kind="http_quota"),
    FMPUnavailable("503", kind="http_5xx"),
    FMPUnavailable("reset", kind="transport"),
    FMPUnavailable("402", kind="http_402_quota"),
    FMPRequestSkipped("cooldown open", "cooldown"),
    FMPRequestSkipped("budget", "byte_budget"),
]
_NOT_OUTAGES = [
    FMPUnavailable("401", kind="auth_401"),
    FMPUnavailable("403", kind="entitlement"),
    FMPUnavailable("bad body", kind="unparseable"),
    FMPUnavailable("unknown"),
    FMPNotFound("404"),
    FMPRequestSkipped("no key", "no_api_key"),
    FMPRequestSkipped("dead", "dead_endpoint"),
    RuntimeError("boom"),
]


class TestSubmitOrderFallback:
    @pytest.mark.parametrize("exc", _OUTAGES, ids=lambda e: fmp_client.outage_kind(e))
    def test_each_outage_fills_at_yahoo_and_is_tagged(self, exc):
        broker = FMPPaperBroker(db_url=_db_url())
        result, latest = _submit(broker, _intent("o1"), exc, trade=_trade(30, 101.25))
        assert result.status == OrderStatus.FILLED, result.error_message
        assert result.filled_avg_price == pytest.approx(101.25)
        latest.assert_called_once()
        assert result.fill_context["quote_source"] == "yahoo_fmp_unavailable"
        assert result.quote_context["price_source"] == "yahoo_fmp_unavailable"
        assert result.quote_context["fmp_error_kind"] == fmp_client.outage_kind(exc)
        stored = _stored_fill_context(broker, "o1")
        assert stored["quote_source"] == "yahoo_fmp_unavailable"
        assert stored["fmp_outage_fallback"]["fmp_error_kind"] == fmp_client.outage_kind(exc)
        assert stored["fmp_outage_fallback"]["quote_age_s"] == pytest.approx(30.0)
        assert _qty(broker) == pytest.approx(10.0)

    @pytest.mark.parametrize("exc", _NOT_OUTAGES, ids=lambda e: type(e).__name__ + str(getattr(e, "kind", "")))
    def test_non_outage_rejects_and_never_calls_yahoo(self, exc):
        broker = FMPPaperBroker(db_url=_db_url())
        result, latest = _submit(broker, _intent("n1"), exc, trade=_trade())
        assert result.status in (OrderStatus.ERROR, OrderStatus.REJECTED)
        assert result.error_message.startswith("FMP quote failed")
        latest.assert_not_called()
        assert _qty(broker) == 0.0

    def test_empty_quote_rejects_and_never_calls_yahoo(self):
        broker = FMPPaperBroker(db_url=_db_url())
        result, latest = _submit(broker, _intent("e1"), [], trade=_trade())
        assert result.status == OrderStatus.ERROR
        latest.assert_not_called()

    def test_exits_fill_too(self):
        broker = FMPPaperBroker(db_url=_db_url())
        assert broker.store.apply_fill(client_order_id="seed", symbol="AAPL", side="buy", qty=10,
                                       fill_price=100.0, strategy_id="main_pipeline")
        result, _ = _submit(broker, _intent("x1", side=OrderSide.SELL), _outage(), trade=_trade(10, 99.0))
        assert result.status == OrderStatus.FILLED
        assert _qty(broker) == 0.0

    @pytest.mark.parametrize("trade,why", [
        (None, "no 1-minute trade today"),
        ((101.0, NOW - timedelta(seconds=901)), "old"),
        ((101.0, OPEN - timedelta(minutes=1)), "before today's open"),
        ((101.0, NOW.replace(tzinfo=None)), "no usable timestamp"),
        ((101.0, NOW + timedelta(seconds=300)), "future"),
        ((float("nan"), NOW), "not a positive number"),
        ((0.0, NOW), "not a positive number"),
    ])
    def test_bad_yahoo_quote_rejects(self, trade, why):
        broker = FMPPaperBroker(db_url=_db_url())
        result, latest = _submit(broker, _intent("b1"), _outage(), trade=trade)
        assert result.status == OrderStatus.ERROR
        assert why in result.error_message
        latest.assert_called_once()
        assert _qty(broker) == 0.0

    def test_yahoo_raising_rejects(self):
        broker = FMPPaperBroker(db_url=_db_url())
        result, _ = _submit(broker, _intent("r1"), _outage(), trade_effect=RuntimeError("yf down"))
        assert result.status == OrderStatus.ERROR
        assert "Yahoo" in result.error_message

    def test_setting_off_rejects_without_yahoo(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED", False)
        broker = FMPPaperBroker(db_url=_db_url())
        result, latest = _submit(broker, _intent("s1"), _outage(), trade=_trade())
        assert result.status == OrderStatus.ERROR
        latest.assert_not_called()

    def test_fmp_fallback_chain_off_rejects_without_yahoo(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_FALLBACK_ENABLED", False)
        broker = FMPPaperBroker(db_url=_db_url())
        result, latest = _submit(broker, _intent("s2"), _outage(), trade=_trade())
        assert result.status == OrderStatus.ERROR
        latest.assert_not_called()

    @pytest.mark.parametrize("session", ["pre", "post", None])
    def test_wall_clock_not_regular_rejects_without_yahoo(self, monkeypatch, session):
        _set_session(monkeypatch, session)
        broker = FMPPaperBroker(db_url=_db_url())
        result, latest = _submit(broker, _intent("w1", session=None), _outage(), trade=_trade())
        assert result.status == OrderStatus.ERROR
        latest.assert_not_called()

    def test_unknown_open_rejects_without_yahoo(self, monkeypatch):
        _set_session(monkeypatch, "regular", pre_window=False)
        broker = FMPPaperBroker(db_url=_db_url())
        result, latest = _submit(broker, _intent("w2"), _outage(), trade=_trade())
        assert result.status == OrderStatus.ERROR
        latest.assert_not_called()

    def test_an_untagged_session_intent_still_qualifies(self):
        """Manual / MCP orders (session None) in regular hours get the fallback."""
        broker = FMPPaperBroker(db_url=_db_url())
        result, _ = _submit(broker, _intent("m1", session=None), _outage(), trade=_trade())
        assert result.status == OrderStatus.FILLED

    def test_unmarketable_limit_still_rejects(self):
        broker = FMPPaperBroker(db_url=_db_url())
        result, _ = _submit(broker, _intent("l1", order_type=OrderType.LIMIT, limit_price=100.0),
                            _outage(), trade=_trade(price=101.25))
        assert result.status == OrderStatus.REJECTED
        assert "not marketable" in result.error_message

    def test_extended_hours_order_never_uses_yahoo(self, monkeypatch):
        """A pre-market order reads the shared quote book only; with FMP down
        it rejects, and Yahoo is never asked."""
        _set_session(monkeypatch, "pre")
        book = MagicMock()
        book.get.return_value = (None, "fetch_failed")
        broker = FMPPaperBroker(db_url=_db_url(), quote_book=book)
        intent = _intent("p1", session="pre", order_type=OrderType.LIMIT, limit_price=105.0)
        result, latest = _submit(broker, intent, _outage(), trade=_trade())
        assert result.status == OrderStatus.REJECTED
        latest.assert_not_called()

    def test_regular_intent_in_pre_market_wall_clock_never_uses_yahoo(self, monkeypatch):
        _set_session(monkeypatch, "pre")
        broker = FMPPaperBroker(db_url=_db_url())
        result, latest = _submit(broker, _intent("p2", session="regular"), _outage(), trade=_trade())
        assert result.status == OrderStatus.ERROR
        latest.assert_not_called()


class TestQuoteSourceTag:
    def test_normal_fmp_fill_is_tagged_fmp_quote(self):
        broker = FMPPaperBroker(db_url=_db_url())
        rows = [{"symbol": "AAPL", "price": 100.0, "marketCap": 3e12, "timestamp": time.time() - 5}]
        result, latest = _submit(broker, _intent("f1"), rows, trade=_trade())
        assert result.status == OrderStatus.FILLED
        latest.assert_not_called()
        assert result.fill_context["quote_source"] == "fmp_quote"
        assert _stored_fill_context(broker, "f1")["quote_source"] == "fmp_quote"

    def test_stale_yfinance_fallback_is_tagged(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", True)
        broker = FMPPaperBroker(db_url=_db_url())
        assert broker.store.apply_fill(client_order_id="seed", symbol="AAPL", side="buy", qty=10,
                                       fill_price=100.0, strategy_id="main_pipeline")
        rows = [{"symbol": "AAPL", "price": 100.0, "marketCap": 3e12, "timestamp": time.time() - 4000}]
        fresh = (99.5, datetime.now(timezone.utc) - timedelta(seconds=20))
        result, _ = _submit(broker, _intent("f2", side=OrderSide.SELL), rows, trade=fresh)
        assert result.status == OrderStatus.FILLED
        assert result.fill_context["quote_source"] == "yfinance_stale_fallback"

    def test_yahoo_fill_not_booked_when_its_tag_cannot_be_stored(self, monkeypatch):
        monkeypatch.setattr(fpb, "_fill_context_json", lambda fc: None)
        broker = FMPPaperBroker(db_url=_db_url())
        result, _ = _submit(broker, _intent("t1"), _outage(), trade=_trade())
        assert result.status == OrderStatus.REJECTED
        assert "not booked" in result.error_message
        assert _qty(broker) == 0.0

    def test_fmp_fill_still_books_when_its_tag_cannot_be_stored(self, monkeypatch):
        monkeypatch.setattr(fpb, "_fill_context_json", lambda fc: None)
        broker = FMPPaperBroker(db_url=_db_url())
        rows = [{"symbol": "AAPL", "price": 100.0, "marketCap": 3e12, "timestamp": time.time() - 5}]
        result, _ = _submit(broker, _intent("t2"), rows, trade=_trade())
        assert result.status == OrderStatus.FILLED

    def test_yahoo_fill_not_booked_when_the_source_tag_raises(self, monkeypatch):
        def boom(*a, **k):
            if k.get("strict"):
                raise ValueError("cannot serialize")
            return a[0]

        monkeypatch.setattr(fpb, "_with_fill_source", boom)
        broker = FMPPaperBroker(db_url=_db_url())
        result, _ = _submit(broker, _intent("t3"), _outage(), trade=_trade())
        assert result.status == OrderStatus.REJECTED
        assert _qty(broker) == 0.0

    def test_with_fill_source_strict_raises_and_lenient_does_not(self):
        bad = {"price_source": "x"}
        ctx = {"kind": "entry"}
        with patch.object(fpb, "_merge_json", side_effect=TypeError("bad")):
            assert fpb._with_fill_source({"a": 1}, bad, ctx) == {"a": 1}
            with pytest.raises(TypeError):
                fpb._with_fill_source({"a": 1}, bad, ctx, strict=True)

    def test_entry_snapshot_records_the_yahoo_source(self):
        out = fpb._with_fill_source(
            {}, {"price_source": "yahoo_fmp_unavailable", "fmp_error_kind": "http_429"},
            {"kind": "entry"}, strict=True,
        )
        ki = json.loads(out["key_indicators_json"])
        assert ki["fill_price_source"] == "yahoo_fmp_unavailable"
        assert ki["fallback_quote"]["fmp_error_kind"] == "http_429"


# ---------------------------------------------------------------------------
# get_live_quote_price, the shared memo and the per-cycle cap
# ---------------------------------------------------------------------------

class TestLiveQuoteAndMemo:
    def test_live_quote_falls_back_on_outage(self):
        broker = FMPPaperBroker(db_url=_db_url())
        with patch("data.fmp_client.quote", side_effect=_outage()), \
                patch(_LATEST_TRADE, return_value=_trade(price=55.5)):
            assert asyncio.run(broker.get_live_quote_price("AAPL")) == pytest.approx(55.5)

    @pytest.mark.parametrize("exc", _NOT_OUTAGES[:4])
    def test_live_quote_none_on_non_outage(self, exc):
        broker = FMPPaperBroker(db_url=_db_url())
        with patch("data.fmp_client.quote", side_effect=exc), patch(_LATEST_TRADE) as latest:
            assert asyncio.run(broker.get_live_quote_price("AAPL")) is None
        latest.assert_not_called()

    def test_live_quote_none_outside_regular(self, monkeypatch):
        _set_session(monkeypatch, "post")
        broker = FMPPaperBroker(db_url=_db_url())
        with patch("data.fmp_client.quote", side_effect=_outage()), patch(_LATEST_TRADE) as latest:
            assert asyncio.run(broker.get_live_quote_price("AAPL")) is None
        latest.assert_not_called()

    def test_live_quote_none_on_stale_yahoo(self):
        broker = FMPPaperBroker(db_url=_db_url())
        with patch("data.fmp_client.quote", side_effect=_outage()), \
                patch(_LATEST_TRADE, return_value=_trade(age_s=1200)):
            assert asyncio.run(broker.get_live_quote_price("AAPL")) is None

    def test_sizing_and_fill_share_one_yahoo_quote(self):
        broker = FMPPaperBroker(db_url=_db_url())
        with patch("data.fmp_client.quote", side_effect=_outage()), \
                patch(_LATEST_TRADE, return_value=_trade(price=77.0)) as latest:
            sized = asyncio.run(broker.get_live_quote_price("AAPL"))
            result = asyncio.run(broker.submit_order(_intent("mm1")))
        assert latest.call_count == 1
        assert sized == pytest.approx(77.0)
        assert result.filled_avg_price == pytest.approx(77.0)
        assert result.quote_context["memo_hit"] is True

    def test_memo_expires(self, monkeypatch):
        broker = FMPPaperBroker(db_url=_db_url())
        fpb._YAHOO_OUTAGE_MEMO["AAPL"] = (77.0, NOW - timedelta(seconds=10), time.monotonic() - 61)
        with patch("data.fmp_client.quote", side_effect=_outage()), \
                patch(_LATEST_TRADE, return_value=_trade(price=78.0)) as latest:
            assert asyncio.run(broker.get_live_quote_price("AAPL")) == pytest.approx(78.0)
        assert latest.call_count == 1

    def test_memo_age_is_rechecked_at_use(self):
        """A memoised trade keeps its ORIGINAL bar time: once that is older
        than the max age it is refused even inside the 60 s memo TTL."""
        broker = FMPPaperBroker(db_url=_db_url())
        fpb._YAHOO_OUTAGE_MEMO["AAPL"] = (77.0, NOW - timedelta(seconds=950), time.monotonic())
        with patch("data.fmp_client.quote", side_effect=_outage()), patch(_LATEST_TRADE) as latest:
            assert asyncio.run(broker.get_live_quote_price("AAPL")) is None
        latest.assert_not_called()

    def test_per_cycle_cap(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE", 2)

        class Book:  # the cycle's shared quote book (identity only here)
            pass

        book = Book()
        b1 = FMPPaperBroker(db_url=_db_url(), quote_book=book)
        b2 = FMPPaperBroker(db_url=_db_url(), quote_book=book)
        with patch("data.fmp_client.quote", side_effect=_outage()), \
                patch(_LATEST_TRADE, return_value=_trade()) as latest:
            assert asyncio.run(b1.get_live_quote_price("AAA")) is not None
            assert asyncio.run(b2.get_live_quote_price("BBB")) is not None
            # Third distinct symbol in the same cycle (same book): over the cap.
            assert asyncio.run(b2.get_live_quote_price("CCC")) is None
            # A memoised symbol still serves without a fetch.
            assert asyncio.run(b1.get_live_quote_price("AAA")) is not None
            # A new cycle (new book) has a fresh budget.
            b3 = FMPPaperBroker(db_url=_db_url(), quote_book=Book())
            assert asyncio.run(b3.get_live_quote_price("CCC")) is not None
        assert latest.call_count == 3

    def test_cap_zero_means_no_fetch(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE", 0)
        broker = FMPPaperBroker(db_url=_db_url())
        result, latest = _submit(broker, _intent("c0"), _outage(), trade=_trade())
        assert result.status == OrderStatus.ERROR
        assert "cap" in result.error_message
        latest.assert_not_called()

    def test_cycle_budget_entry_is_dropped_with_its_owner(self):
        import gc

        class Book:
            pass

        book = Book()
        assert fpb._yahoo_fetch_allowed(book)
        key = id(book)
        assert key in fpb._YAHOO_OUTAGE_FETCHES
        del book
        gc.collect()
        assert key not in fpb._YAHOO_OUTAGE_FETCHES


# ---------------------------------------------------------------------------
# Split guard
# ---------------------------------------------------------------------------

class TestSplitGuard:
    def _held(self, avg=100.0, strategy_id="module/x"):
        broker = FMPPaperBroker(db_url=_db_url())
        assert broker.store.apply_fill(client_order_id="seed", symbol="AAPL", side="buy", qty=4,
                                       fill_price=avg, strategy_id=strategy_id)
        return broker

    def test_far_price_on_unchecked_held_symbol_rejects(self):
        broker = self._held(100.0)
        result, _ = _submit(broker, _intent("g1"), _outage(), trade=_trade(price=25.0))
        assert result.status == OrderStatus.REJECTED
        assert "split" in result.error_message
        assert _qty(broker) == 0.0

    def test_far_price_after_a_successful_split_check_fills(self):
        broker = self._held(100.0)
        from execution.paper_corporate_actions import et_session_date

        broker.store.mark_corporate_action_checked(["AAPL"], et_session_date(NOW), "split")
        result, _ = _submit(broker, _intent("g2"), _outage(), trade=_trade(price=25.0))
        assert result.status == OrderStatus.FILLED

    def test_near_price_on_unchecked_held_symbol_fills(self):
        broker = self._held(100.0)
        result, _ = _submit(broker, _intent("g3"), _outage(), trade=_trade(price=80.0))
        assert result.status == OrderStatus.FILLED

    def test_not_held_is_not_guarded(self):
        broker = FMPPaperBroker(db_url=_db_url())
        result, _ = _submit(broker, _intent("g4"), _outage(), trade=_trade(price=25.0))
        assert result.status == OrderStatus.FILLED

    def test_unreadable_ledger_rejects(self, monkeypatch):
        broker = self._held(100.0)
        monkeypatch.setattr(broker.store, "corporate_action_checked_symbols",
                            MagicMock(side_effect=RuntimeError("database is locked")))
        assert "could not read" in broker._yahoo_split_guard("AAPL", 99.0)


# ---------------------------------------------------------------------------
# Settings and reachability guard
# ---------------------------------------------------------------------------

class TestSettingsAndGuard:
    def test_defaults(self):
        from settings import Settings

        assert Settings.model_fields["PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED"].default is True
        assert Settings.model_fields["PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE"].default == 400

    def test_registered_as_gui_writable_and_documented(self):
        from settings_keysets import DANGEROUS_KEYS
        from shared.env_io import ALLOWED_KEYS

        for key in ("PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED",
                    "PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE"):
            assert key in ALLOWED_KEYS
            assert key not in DANGEROUS_KEYS
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, ".env.example"), encoding="utf-8") as fh:
            text = fh.read()
        assert "PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED=true" in text

    @pytest.mark.repo_guard
    def test_fallback_is_reachable_only_from_the_paper_broker(self):
        """The FMP-outage Yahoo fallback (its setting, its method, its source
        tag, and fmp_client.is_outage) is referenced only by the paper broker,
        the data layer and the settings registries -- never by Robinhood, the
        execution queue or any other runtime module."""
        from tests._repo_walk import REPO_ROOT, iter_repo_files

        names = {
            "PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED",
            "PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE",
            "_yahoo_outage_quote",
            "YAHOO_FMP_UNAVAILABLE_SOURCE",
            "is_outage",
        }
        allowed = {"execution/fmp_paper_broker.py", "settings.py", "shared/env_io.py"}
        # The lab's edge read reports which past fills carry the source tag (lab_README, 2026-12-01: every read says so).
        # It reads the tag only; the setting, the fallback method and is_outage stay forbidden there.
        reads_the_tag = {("scripts/paper_study_reads.py", "YAHOO_FMP_UNAVAILABLE_SOURCE")}
        offenders = []
        for path in iter_repo_files("*.py"):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel.startswith(("tests/", "legacy/")) or rel in allowed:
                continue
            if rel.startswith("data/") and "robinhood" not in rel:
                continue  # the data layer (fmp_client defines is_outage)
            if "/" in rel and rel.split("/")[0].startswith("."):
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                ident = None
                if isinstance(node, ast.Name):
                    ident = node.id
                elif isinstance(node, ast.Attribute):
                    ident = node.attr
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    ident = node.value
                if ident in names and (rel, ident) not in reads_the_tag:
                    offenders.append(f"{rel}: {ident}")
        assert offenders == []
