"""
tests/test_data_api.py
======================
Fully-offline tests for the standalone ``api/data_api.py`` FastAPI service
(port 8603). Every network/data call is monkeypatched on the ``api.data_api``
module namespace (it imports its dependencies by name), so no live Yahoo/FRED/
Robinhood access ever happens.

Proves each endpoint returns the frozen contract shape and honours the honesty
rule (NaN/missing → ``null``, never a fabricated ``0.0``).
"""
from __future__ import annotations

import math
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from api import data_api
from data.market_data import MarketDataError
from settings import settings

# Starlette's TestClient defaults request.client.host to the literal
# string "testclient" -- NOT loopback -- which would trip
# api.auth.require_read_token's new fail-closed-when-non-loopback branch
# on every one of this file's existing zero-config-behavior assertions.
# An explicit loopback host here is what these tests have always meant.
client = TestClient(data_api.app, client=("127.0.0.1", 54123))


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def _make_bars(n: int = 5) -> pd.DataFrame:
    idx = pd.date_range("2026-01-01", periods=n, freq="D")
    return pd.DataFrame(
        {
            "Open": np.linspace(100, 104, n),
            "High": np.linspace(101, 105, n),
            "Low": np.linspace(99, 103, n),
            "Close": np.linspace(100.5, 104.5, n),
            "Volume": [1_000_000] * n,
        },
        index=idx,
    )


class _FakeStore:
    def __init__(self, bars=None, fund_history=None, macro_series=None, sentiment_series=None):
        self._bars = bars
        self._fund_history = fund_history
        # {series_id: pd.Series} / {symbol: pd.Series} -- None means "raise",
        # matching the real HistoricalStore methods' own dead-letter contract
        # (an empty Series, not an exception, is the honest "no history" case).
        self._macro_series = macro_series or {}
        self._sentiment_series = sentiment_series or {}

    def get_bars(self, symbol, lookback_days=252, provider=None):
        if self._bars is None:
            return pd.DataFrame()
        return self._bars

    def get_fundamentals_history(self, symbol, since=None):
        if self._fund_history is None:
            return pd.DataFrame()
        return self._fund_history

    def get_macro(self, series_id, lookback_days=None, data_engine=None):
        return self._macro_series.get(series_id, pd.Series(dtype=float, name=series_id))

    def get_news_sentiment_history(self, symbol, lookback_days=None):
        return self._sentiment_series.get(symbol.upper(), pd.Series(dtype=float, name=symbol))


class _FakeProvider:
    def __init__(self, fundamentals=None, quotes=None):
        self._fundamentals = fundamentals if fundamentals is not None else {}
        self._quotes = quotes or {}

    def get_fundamentals(self, symbol):
        return self._fundamentals

    def get_latest_quote(self, symbol):
        q = self._quotes.get(symbol)
        if q is None:
            raise MarketDataError(f"no quote for {symbol}")
        return q

    def get_quotes_batch(self, symbols):
        """Mirrors MarketDataProvider's real ABC default (a per-symbol
        get_latest_quote loop, dead-lettering a failure) -- this fake is not
        a real subclass of the ABC, so it doesn't inherit that default and
        needs its own copy to stay a faithful stand-in."""
        out = {}
        for sym in symbols:
            try:
                out[sym] = self.get_latest_quote(sym)
            except Exception:
                continue
        return out


def _quote(symbol="AAPL", price=190.0, bid=189.9, ask=190.1, stale=True):
    return SimpleNamespace(
        symbol=symbol,
        price=price,
        bid=bid,
        ask=ask,
        timestamp=datetime(2026, 1, 5, 16, 0, tzinfo=timezone.utc),
        is_stale=stale,
        source="yfinance",
    )


# ---------------------------------------------------------------------------
# /health
# ---------------------------------------------------------------------------


def test_health_open_no_auth():
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "data_api"}


def test_health_open_even_when_token_set():
    with mock.patch.object(settings, "STATE_API_TOKEN", "tok"):
        resp = client.get("/health")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Auth (fail-open)
# ---------------------------------------------------------------------------


def test_fail_open_when_token_unset(monkeypatch):
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=_make_bars()))
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider())
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/bars/AAPL")
    assert resp.status_code == 200


def test_401_with_wrong_token(monkeypatch):
    with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
        resp = client.get("/data/bars/AAPL", headers={"Authorization": "Bearer nope"})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# GET /data/bars/{symbol}
# ---------------------------------------------------------------------------


def test_bars_shape(monkeypatch):
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=_make_bars(3)))
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider())
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/bars/AAPL?lookback_days=30")
    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body, list) and len(body) == 3
    first = body[0]
    for key in ("date", "Open", "High", "Low", "Close", "Volume"):
        assert key in first
    # ISO date string, not a raw timestamp object.
    assert isinstance(first["date"], str) and first["date"].startswith("2026-01-01")


def test_bars_empty_returns_empty_list(monkeypatch):
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=None))
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider())
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/bars/ZZZZ")
    assert resp.status_code == 200
    assert resp.json() == []


def test_bars_lookback_days_is_bounded(monkeypatch):
    """``lookback_days`` must be rejected (422) outside [1, 3650] — matching
    the ``/data/macro/{series_id}`` and ``/data/sentiment/history/{symbol}``
    siblings' existing ``Query(..., ge=1, le=3650)`` bound. An unbounded
    value here would eventually reach a multi-decade FMP fetch, silently
    truncated by the undocumented ~5,000-row-per-request cap (see
    ``docs/FMP_INTEGRATION.md``'s Known Risks section) rather than erroring —
    this bound closes that gap defensively before it ever reaches the fetch
    layer."""
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=_make_bars(3)))
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider())
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        too_large = client.get("/data/bars/AAPL?lookback_days=7300")
        too_small = client.get("/data/bars/AAPL?lookback_days=0")
        in_bounds = client.get("/data/bars/AAPL?lookback_days=3650")
    assert too_large.status_code == 422
    assert too_small.status_code == 422
    assert in_bounds.status_code == 200


# ---------------------------------------------------------------------------
# POST /data/backfill/{symbol}
# ---------------------------------------------------------------------------


def test_backfill_requires_write_token_even_when_unset(monkeypatch):
    """Unlike GET /data/bars/{symbol}, this WRITES to local storage (a
    write-mode HistoricalStore, no readonly=True) -- require_write_token,
    fail CLOSED when STATE_API_TOKEN is unset, matching PUT /data/universe's
    posture rather than the fail-open GET siblings."""
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=_make_bars(3)))
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider())
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.post("/data/backfill/AAPL")
    assert resp.status_code == 403


def test_backfill_happy_path(monkeypatch):
    captured = {}

    class _WriteModeStore(_FakeStore):
        def get_bars(self, symbol, lookback_days=252, provider=None):
            captured["symbol"] = symbol
            captured["lookback_days"] = lookback_days
            return super().get_bars(symbol, lookback_days=lookback_days, provider=provider)

    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _WriteModeStore(bars=_make_bars(5)))
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider())
    with mock.patch.object(settings, "STATE_API_TOKEN", "secret"), \
         mock.patch.object(settings, "BARS_BACKFILL_DAYS", 504):
        resp = client.post("/data/backfill/aapl", headers={"Authorization": "Bearer secret"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbol"] == "AAPL"
    assert body["rows_persisted"] == 5
    assert body["status"] == "ok"
    assert body["last_bar_date"] == "2026-01-05"
    assert captured["symbol"] == "AAPL"
    assert captured["lookback_days"] == 504


def test_backfill_unknown_symbol_returns_no_data_not_500(monkeypatch):
    """CONSTRAINT #4/#6: an unfetchable symbol is an honest 200/no_data, never
    a fabricated success and never a 500."""
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=None))
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider())
    with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
        resp = client.post("/data/backfill/ZZZZ", headers={"Authorization": "Bearer secret"})
    assert resp.status_code == 200
    assert resp.json() == {
        "symbol": "ZZZZ", "rows_persisted": 0, "last_bar_date": None, "status": "no_data",
    }


def test_backfill_store_exception_dead_letters_to_no_data(monkeypatch):
    class _BoomStore:
        def get_bars(self, symbol, lookback_days=252, provider=None):
            raise RuntimeError("DB unavailable")

    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _BoomStore())
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider())
    with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
        resp = client.post("/data/backfill/AAPL", headers={"Authorization": "Bearer secret"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "no_data"


# ---------------------------------------------------------------------------
# GET /data/fundamentals/{symbol}
# ---------------------------------------------------------------------------


def test_fundamentals_plain_dict_no_to_dict(monkeypatch):
    fund = {"trailingPE": 28.5, "returnOnEquity": 0.31, "debtToEquity": 150.0}
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider(fundamentals=fund))
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/fundamentals/AAPL")
    assert resp.status_code == 200
    assert resp.json()["trailingPE"] == 28.5


def test_fundamentals_nan_becomes_null(monkeypatch):
    fund = {"trailingPE": float("nan"), "returnOnEquity": 0.31}
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider(fundamentals=fund))
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/fundamentals/AAPL")
    assert resp.status_code == 200
    assert resp.json()["trailingPE"] is None


def test_fundamentals_empty_is_404(monkeypatch):
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider(fundamentals={}))
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/fundamentals/ZZZZ")
    assert resp.status_code == 404


def test_fundamentals_strips_internal_dividends_series(monkeypatch):
    """Regression: ``FMPProvider.get_fundamentals`` (via
    ``data.fmp_fundamentals.map_fundamentals``) stows a real ``pandas.Series``
    under the internal-plumbing key ``"_dividends_series"`` whenever the
    symbol has dividend history (e.g. AAPL) -- not part of this endpoint's
    yfinance-mirroring JSON contract. Returning it as-is previously crashed
    pydantic's response serializer (``PydanticSerializationError: Unable to
    serialize unknown type: <class 'pandas.core.series.Series'>``) with a
    500 that carries no CORS headers -- a browser fetch reports that as an
    opaque "network error", indistinguishable from the service being down.
    The response must be genuinely JSON-serializable and omit the key
    entirely, while every ordinary metric (including the sibling "_source"
    internal-but-JSON-safe string key) still comes through untouched."""
    series = pd.Series([0.24, 0.25], index=pd.to_datetime(["2026-05-01", "2026-08-01"]))
    fund = {
        "trailingPE": 28.5,
        "_source": "fmp",
        "_dividends_series": series,
    }
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider(fundamentals=fund))
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/fundamentals/AAPL")
    assert resp.status_code == 200
    body = resp.json()
    assert "_dividends_series" not in body
    assert body["trailingPE"] == 28.5
    assert body["_source"] == "fmp"
    # The cached provider dict itself must never be mutated in place.
    assert "_dividends_series" in fund


# ---------------------------------------------------------------------------
# GET /data/fundamentals/{symbol}/history
# ---------------------------------------------------------------------------


def test_fundamentals_history_dataframe_to_index_dict(monkeypatch):
    hist = pd.DataFrame(
        {
            "as_of": ["2026-01-01", "2026-02-01"],
            "pe_ratio": [25.0, float("nan")],
            "market_cap": [3.0e12, 3.1e12],
            "raw_json": ["{}", "{}"],  # opaque blob must be dropped
        }
    )
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(fund_history=hist))
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/fundamentals/AAPL/history")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {"2026-01-01", "2026-02-01"}
    assert body["2026-01-01"]["pe_ratio"] == 25.0
    assert body["2026-02-01"]["pe_ratio"] is None  # NaN → null
    assert "raw_json" not in body["2026-01-01"]


def test_fundamentals_history_empty(monkeypatch):
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(fund_history=None))
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/fundamentals/ZZZZ/history")
    assert resp.status_code == 200
    assert resp.json() == {}


# ---------------------------------------------------------------------------
# GET /data/macro
# ---------------------------------------------------------------------------


def test_macro_raw(monkeypatch):
    monkeypatch.setattr(
        data_api, "DataEngine",
        lambda key: SimpleNamespace(fetch_macro_raw=lambda: {"vix": 18.0, "sahm": float("nan")}),
    )
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/macro")
    assert resp.status_code == 200
    body = resp.json()
    assert body["vix"] == 18.0
    assert body["sahm"] is None  # NaN → null


# ---------------------------------------------------------------------------
# GET /data/macro/history
# ---------------------------------------------------------------------------


def test_macro_history_shape_and_default_series(monkeypatch):
    idx = pd.DatetimeIndex(["2026-06-01", "2026-06-02", "2026-06-03"])
    series = pd.Series([16.5, 17.2, float("nan")], index=idx, name="VIXCLS")
    monkeypatch.setattr(
        data_api, "HistoricalStore",
        lambda **k: _FakeStore(macro_series={"VIXCLS": series}),
    )
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/macro/history")  # no ?series= -> defaults to VIXCLS
    assert resp.status_code == 200
    body = resp.json()
    assert body["series_id"] == "VIXCLS"
    assert body["reason"] is None
    assert len(body["points"]) == 3
    assert body["points"][0] == {"date": "2026-06-01", "value": 16.5}
    # A real gap day (FRED didn't publish) is null, never a carried-forward value.
    assert body["points"][2]["value"] is None


def test_macro_history_series_param_selects_series(monkeypatch):
    idx = pd.DatetimeIndex(["2026-06-01"])
    monkeypatch.setattr(
        data_api, "HistoricalStore",
        lambda **k: _FakeStore(macro_series={
            "VIXCLS": pd.Series([16.0], index=idx, name="VIXCLS"),
            "T10Y2Y": pd.Series([0.4], index=idx, name="T10Y2Y"),
        }),
    )
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/macro/history?series=t10y2y")  # lowercase input
    assert resp.status_code == 200
    body = resp.json()
    assert body["series_id"] == "T10Y2Y"  # normalized uppercase
    assert body["points"][0]["value"] == 0.4


def test_macro_history_empty_returns_honest_reason(monkeypatch):
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore())
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/macro/history?series=VIXCLS")
    assert resp.status_code == 200
    body = resp.json()
    assert body["points"] == []
    assert body["reason"] is not None


def test_macro_history_store_error_degrades_to_empty_not_500(monkeypatch):
    class _BoomStore:
        def get_macro(self, *a, **k):
            raise RuntimeError("db unavailable")

    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _BoomStore())
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/macro/history")
    assert resp.status_code == 200  # dead-letter, never a 500
    assert resp.json()["points"] == []


# ---------------------------------------------------------------------------
# GET /data/sentiment/{symbol}/history
# ---------------------------------------------------------------------------


def test_sentiment_history_shape(monkeypatch):
    idx = pd.DatetimeIndex(["2026-07-01", "2026-07-02"])
    series = pd.Series([0.3, float("nan")], index=idx, name="AAPL")
    monkeypatch.setattr(
        data_api, "HistoricalStore",
        lambda **k: _FakeStore(sentiment_series={"AAPL": series}),
    )
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/sentiment/aapl/history")
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbol"] == "AAPL"
    assert body["reason"] is None
    assert body["points"][0] == {"date": "2026-07-01", "score": 0.3}
    # A fetch-failure/no-headlines day is null, never a fabricated 0.0.
    assert body["points"][1]["score"] is None


def test_sentiment_history_empty_returns_honest_reason(monkeypatch):
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore())
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/sentiment/ZZZZ/history")
    assert resp.status_code == 200
    body = resp.json()
    assert body["points"] == []
    assert "ZZZZ" in body["reason"]


def test_sentiment_history_store_error_degrades_to_empty_not_500(monkeypatch):
    class _BoomStore:
        def get_news_sentiment_history(self, *a, **k):
            raise RuntimeError("db unavailable")

    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _BoomStore())
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/sentiment/AAPL/history")
    assert resp.status_code == 200
    assert resp.json()["points"] == []


# ---------------------------------------------------------------------------
# GET / PUT /data/universe
# ---------------------------------------------------------------------------


def test_get_universe_reads_default_tickers():
    with mock.patch.object(settings, "STATE_API_TOKEN", None), \
         mock.patch.object(settings, "DEFAULT_TICKERS", ["AAPL", "MSFT"]), \
         mock.patch("data.portfolio_sync.load_env_watchlist", return_value=[]), \
         mock.patch("pilots.discovery.discovery", return_value={"candidates": []}):
        resp = client.get("/data/universe")
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbols"] == ["AAPL", "MSFT"]
    assert body["count"] == 2


# ---------------------------------------------------------------------------
# GET /data/universe -- the DEFAULT_TICKERS-vs-effective-universe reporting
# fix (docs/known_issues/universe_count_reporting_mismatch.md). Before this
# fix, `count` was the ONLY number this endpoint reported, and it was
# `len(settings.DEFAULT_TICKERS)` regardless of whether DEFAULT_TICKERS was
# actually driving the daemon's per-cycle universe (it is a fallback,
# consulted only when `data.portfolio_sync.compute_tracked_universe()`'s
# held ∪ watchlist ∪ discovered union is completely empty) -- an operator
# with a wide DEFAULT_TICKERS list and a narrow watchlist.txt saw this
# endpoint report the wide count while the daemon evaluated only the narrow
# one, with nothing anywhere surfacing the mismatch.
# ---------------------------------------------------------------------------


def test_get_universe_reports_default_tickers_as_fallback_when_no_watchlist_or_discovery():
    """No watchlist/discovery configured -> DEFAULT_TICKERS genuinely is the
    (very likely) effective per-cycle universe -- matches
    ``compute_tracked_universe()``'s own fallback-only semantics exactly."""
    with mock.patch.object(settings, "STATE_API_TOKEN", None), \
         mock.patch.object(settings, "DEFAULT_TICKERS", ["AAPL", "MSFT", "IBM"]), \
         mock.patch("data.portfolio_sync.load_env_watchlist", return_value=[]), \
         mock.patch("pilots.discovery.discovery", return_value={"candidates": []}), \
         mock.patch("api.data_api.fetch_account_snapshot", side_effect=RuntimeError("no cache")):
        resp = client.get("/data/universe")
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbols"] == ["AAPL", "MSFT", "IBM"]
    assert body["count"] == 3
    assert body["default_tickers_is_fallback"] is True
    assert sorted(body["effective_symbols"]) == ["AAPL", "IBM", "MSFT"]
    assert body["effective_count"] == 3
    assert "effective per-cycle universe" in body["note"]


def test_get_universe_reports_default_tickers_not_effective_when_watchlist_present():
    """A real 'wide DEFAULT_TICKERS, narrow watchlist' scenario -- the exact
    shape of the original operator-reported symptom -- must be surfaced
    honestly: DEFAULT_TICKERS's count is still returned (unchanged), but
    ``default_tickers_is_fallback`` is False and ``effective_count`` reports
    the SMALL number the daemon is really evaluating."""
    wide_default = [f"SYM{i}" for i in range(430)]
    narrow_watchlist = [f"WL{i}" for i in range(26)]
    with mock.patch.object(settings, "STATE_API_TOKEN", None), \
         mock.patch.object(settings, "DEFAULT_TICKERS", wide_default), \
         mock.patch("data.portfolio_sync.load_env_watchlist", return_value=narrow_watchlist), \
         mock.patch("pilots.discovery.discovery", return_value={"candidates": []}), \
         mock.patch("api.data_api.fetch_account_snapshot", side_effect=RuntimeError("no cache")):
        resp = client.get("/data/universe")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 430
    assert body["default_tickers_is_fallback"] is False
    assert body["effective_count"] == 26
    assert sorted(body["effective_symbols"]) == sorted(narrow_watchlist)
    assert "NOT the effective per-cycle universe" in body["note"]


def test_get_universe_held_positions_suppress_the_fallback():
    """Held positions alone (no watchlist/discovery) must ALSO suppress the
    DEFAULT_TICKERS fallback, matching compute_tracked_universe()'s real
    held ∪ watchlist ∪ discovered semantics -- an operator with open
    positions and a wide DEFAULT_TICKERS list must not be told
    DEFAULT_TICKERS is the effective universe when it isn't."""
    from data.robinhood_portfolio import AccountSnapshot
    from datetime import datetime, timezone

    snapshot = AccountSnapshot(
        positions={"AAPL": mock.Mock(), "MSFT": mock.Mock()},
        buying_power=0.0, total_equity=0.0, total_dividends=0.0,
        fetched_at=datetime.now(timezone.utc),
    )
    wide_default = [f"SYM{i}" for i in range(50)]
    with mock.patch.object(settings, "STATE_API_TOKEN", None), \
         mock.patch.object(settings, "DEFAULT_TICKERS", wide_default), \
         mock.patch("data.portfolio_sync.load_env_watchlist", return_value=[]), \
         mock.patch("pilots.discovery.discovery", return_value={"candidates": []}), \
         mock.patch("api.data_api.fetch_account_snapshot", return_value=snapshot):
        resp = client.get("/data/universe")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 50
    assert body["default_tickers_is_fallback"] is False
    assert sorted(body["effective_symbols"]) == ["AAPL", "MSFT"]
    assert "NOT the effective per-cycle universe" in body["note"]


def test_get_universe_effective_universe_includes_discovery_candidates():
    with mock.patch.object(settings, "STATE_API_TOKEN", None), \
         mock.patch.object(settings, "DEFAULT_TICKERS", ["SPY"]), \
         mock.patch("data.portfolio_sync.load_env_watchlist", return_value=[]), \
         mock.patch(
             "pilots.discovery.discovery",
             return_value={"candidates": [{"symbol": "nvda"}, {"symbol": "tsla"}]},
         ), \
         mock.patch("api.data_api.fetch_account_snapshot", side_effect=RuntimeError("no cache")):
        resp = client.get("/data/universe")
    assert resp.status_code == 200
    body = resp.json()
    assert body["default_tickers_is_fallback"] is False
    assert sorted(body["effective_symbols"]) == ["NVDA", "TSLA"]


def test_get_universe_diagnostic_reads_never_500_on_failure():
    """A watchlist-read, discovery-read, or held-positions-read failure must
    degrade the new diagnostic fields, never crash the whole endpoint
    (CONSTRAINT #6)."""
    with mock.patch.object(settings, "STATE_API_TOKEN", None), \
         mock.patch.object(settings, "DEFAULT_TICKERS", ["AAPL"]), \
         mock.patch("data.portfolio_sync.load_env_watchlist", side_effect=RuntimeError("boom")), \
         mock.patch("pilots.discovery.discovery", side_effect=RuntimeError("boom")), \
         mock.patch("api.data_api.fetch_account_snapshot", side_effect=RuntimeError("boom")):
        resp = client.get("/data/universe")
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbols"] == ["AAPL"]
    assert body["count"] == 1
    # Both cheap reads failed -> treated as empty, so DEFAULT_TICKERS still
    # degrades to being reported as the (best-guess) fallback.
    assert body["default_tickers_is_fallback"] is True


def test_put_universe_requires_token_even_when_unset(monkeypatch):
    """PUT /data/universe actually mutates .env (DEFAULT_TICKERS), unlike the
    GET endpoints on this API — it uses require_write_token, which fails
    CLOSED when STATE_API_TOKEN is unset (the opposite of every read
    endpoint's fail-open default)."""
    monkeypatch.setattr("shared.env_io.write_setting", lambda key, value: ".env")
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.put("/data/universe", json=["aapl", " nvda ", ""])
    assert resp.status_code == 403


def test_put_universe_writes_default_tickers(monkeypatch):
    written = {}

    def _fake_write(key, value):
        written["key"] = key
        written["value"] = value
        return ".env"

    monkeypatch.setattr("shared.env_io.write_setting", _fake_write)
    with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
        resp = client.put(
            "/data/universe",
            json=["aapl", " nvda ", ""],
            headers={"Authorization": "Bearer secret"},
        )
    assert resp.status_code == 200
    assert resp.json() == {"status": "updated", "symbols": ["AAPL", "NVDA"]}
    assert written["key"] == "DEFAULT_TICKERS"
    assert written["value"] == ["AAPL", "NVDA"]


def test_put_universe_updates_a_stored_runtime_flags_override(monkeypatch):
    """A stored DEFAULT_TICKERS override (store > .env) used to keep winning
    after PUT /data/universe rewrote .env; the endpoint now rewrites it too."""
    import runtime_flags
    import runtime_flags_writer

    monkeypatch.setattr(settings, "DEFAULT_TICKERS", ["OLD"])
    assert runtime_flags_writer.write_override("DEFAULT_TICKERS", ["OLD"], actor="test").ok
    monkeypatch.setattr("shared.env_io.write_setting", lambda key, value: ".env")
    with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
        resp = client.put(
            "/data/universe", json=["aapl"], headers={"Authorization": "Bearer secret"},
        )
    assert resp.status_code == 200
    flags, _error = runtime_flags.load_store()
    assert flags.get("DEFAULT_TICKERS") == ["AAPL"]
    assert list(settings.DEFAULT_TICKERS) == ["AAPL"]


# ---------------------------------------------------------------------------
# GET /data/quotes
# ---------------------------------------------------------------------------


def test_quotes_batch_dead_letters_bad_symbol(monkeypatch):
    provider = _FakeProvider(quotes={"AAPL": _quote("AAPL", price=190.0)})
    monkeypatch.setattr(data_api, "get_provider", lambda: provider)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/quotes?symbols=AAPL,BADSYM")
    assert resp.status_code == 200
    body = resp.json()
    assert "AAPL" in body and "BADSYM" not in body  # bad symbol dropped, not fatal
    assert body["AAPL"]["price"] == 190.0
    assert body["AAPL"]["is_stale"] is True
    assert body["AAPL"]["source"] == "yfinance"


def test_quotes_empty_symbols(monkeypatch):
    monkeypatch.setattr(data_api, "get_provider", lambda: _FakeProvider())
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/quotes?symbols=")
    assert resp.status_code == 200
    assert resp.json() == {}


def test_quotes_batch_provider_outage_degrades_to_empty_not_500(monkeypatch):
    """Before F6 (docs/module_efficiency_redundancy_audit.md), this endpoint
    looped per symbol with its own try/except, so a total provider outage
    could never surface past this endpoint as a 500 -- every symbol was
    simply dropped one at a time. Migrating to a single
    get_quotes_batch(sym_list) call collapsed that per-symbol try/except
    into one call site; without an equivalent wrapper around it, a raising
    provider now propagates straight through FastAPI as a 500 instead of
    degrading to {} like every other failure mode this endpoint handles.
    Regression guard for that gap."""

    class _RaisingBatchProvider:
        def get_quotes_batch(self, symbols):
            raise MarketDataError("provider unreachable")

    monkeypatch.setattr(data_api, "get_provider", lambda: _RaisingBatchProvider())
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/quotes?symbols=AAPL,NVDA")
    assert resp.status_code == 200
    assert resp.json() == {}


# ---------------------------------------------------------------------------
# GET /data/sync-report
# ---------------------------------------------------------------------------


def test_sync_report(monkeypatch):
    monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: object())
    monkeypatch.setattr(
        data_api, "build_sync_report",
        lambda snap, **kwargs: SimpleNamespace(to_dict=lambda: {"symbols": [], "generated_at": "x"}),
    )
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/sync-report")
    assert resp.status_code == 200
    assert resp.json() == {"symbols": [], "generated_at": "x"}


def test_sync_report_and_explain_never_start_a_robinhood_login(monkeypatch):
    """Both read endpoints must ask for the cached snapshot only: a live fetch
    with ROBINHOOD_AUTO_REFRESH_ENABLED pushed a device-approval prompt and
    blocked the request for up to RH_LOGIN_DEADLINE_SECONDS."""
    calls = []

    def _fetch(*args, **kwargs):
        calls.append(kwargs)
        return None

    monkeypatch.setattr(data_api, "fetch_account_snapshot", _fetch)
    monkeypatch.setattr(
        data_api, "build_sync_report",
        lambda snap, **kwargs: SimpleNamespace(to_dict=lambda: {"symbols": {}}, symbols={}),
    )
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        client.get("/data/sync-report")
        client.get("/data/explain/AAPL")
    assert len(calls) >= 2
    assert all(c.get("allow_live_fetch") is False for c in calls), calls


def test_sync_report_is_cached_and_failures_are_not(monkeypatch):
    builds = {"n": 0, "fail": True}

    def _build(snap, **kwargs):
        builds["n"] += 1
        if builds["fail"]:
            raise RuntimeError("provider down")
        return SimpleNamespace(to_dict=lambda: {"symbols": {}, "n": builds["n"]})

    monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: None)
    monkeypatch.setattr(data_api, "build_sync_report", _build)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        assert client.get("/data/sync-report").status_code == 503
        builds["fail"] = False
        first = client.get("/data/sync-report")  # the 503 was not cached
        second = client.get("/data/sync-report")  # served from the cache
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == {"symbols": {}, "n": 2}
    assert builds["n"] == 2

    monkeypatch.setattr(data_api, "_SYNC_REPORT_TTL_SECONDS", 0.0)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        assert client.get("/data/sync-report").json()["n"] == 3  # expired -> rebuilt


def test_sync_report_reads_fundamentals_from_store_not_live(monkeypatch):
    """The read endpoint must ask for stored fundamentals, never live FMP calls."""
    seen = {}

    def _build(snap, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(to_dict=lambda: {"symbols": {}})

    monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: None)
    monkeypatch.setattr(data_api, "build_sync_report", _build)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        assert client.get("/data/sync-report").status_code == 200
    assert seen.get("fundamentals_from_store") is True
    assert seen.get("prices_from_store") is True


def test_sync_report_tolerates_missing_snapshot(monkeypatch):
    called = {}

    def _fetch(**kw):
        raise RuntimeError("no robinhood creds")

    def _build(snap, **kwargs):
        called["snap"] = snap
        return SimpleNamespace(to_dict=lambda: {"symbols": []})

    monkeypatch.setattr(data_api, "fetch_account_snapshot", _fetch)
    monkeypatch.setattr(data_api, "build_sync_report", _build)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/sync-report")
    assert resp.status_code == 200
    assert called["snap"] is None  # degraded to None, still built a report


def test_sync_report_forecast_available_reflects_real_forecast_tracker(monkeypatch, tmp_path):
    """End-to-end regression test: real ForecastTracker (temp SQLite DB) +
    real (unmocked) build_sync_report, only the account snapshot and the
    market-data provider are faked. A held symbol with a real, recent
    forecast row must come back forecast_available=True in the actual HTTP
    response; a held symbol with none must come back False.

    This is the regression test for the 2026-08 bug where
    ForecastTracker.get_covered_symbols() queried a nonexistent 'forecasts'
    table and referenced a nonexistent self.readonly attribute in its
    finally block -- both errors were silently swallowed by
    get_sync_report()'s bare except Exception, so forecast_symbols was
    ALWAYS [] and forecast_available was ALWAYS False for every symbol
    regardless of real forecast coverage. A test that only mocks
    build_sync_report (like test_sync_report above) cannot catch this --
    the bug lives entirely in the ForecastTracker call this test does NOT
    mock.
    """
    import forecasting.forecast_tracker as ft_mod
    from forecasting.forecast_tracker import MODEL_ARIMA

    db_path = str(tmp_path / "forecast_test.db")
    seed_tracker = ft_mod.ForecastTracker(db_path=db_path)
    seed_tracker.record_forecasts("AAPL", 30, {MODEL_ARIMA: 150.0}, datetime.now(timezone.utc))
    # MSFT deliberately gets no forecast rows at all.

    class _TempDbTracker(ft_mod.ForecastTracker):
        """Stands in for the real ForecastTracker but always resolves to this
        test's isolated temp DB -- get_sync_report() constructs it with no
        arguments (`ForecastTracker()`), so the default db_path must be
        overridden here rather than passed at the call site."""

        def __init__(self, *args, **kwargs):
            kwargs.setdefault("db_path", db_path)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(ft_mod, "ForecastTracker", _TempDbTracker)

    held = {
        "AAPL": SimpleNamespace(
            symbol="AAPL", quantity=10.0, average_cost=150.0,
            current_price=175.0, market_value=1_750.0, unrealized_pl=250.0,
        ),
        "MSFT": SimpleNamespace(
            symbol="MSFT", quantity=5.0, average_cost=300.0,
            current_price=320.0, market_value=1_600.0, unrealized_pl=100.0,
        ),
    }
    fake_snapshot = SimpleNamespace(positions=held)
    monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: fake_snapshot)

    # Skip the market-data probe entirely (irrelevant to this test) by making
    # get_provider() fail -- build_sync_report degrades that to
    # CoverageStatus.UNKNOWN for every symbol rather than raising.
    import data.market_data as md
    monkeypatch.setattr(
        md, "get_provider",
        lambda: (_ for _ in ()).throw(RuntimeError("no market-data provider in test")),
    )

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/sync-report")

    assert resp.status_code == 200
    body = resp.json()["symbols"]
    assert body["AAPL"]["forecast_available"] is True
    assert body["MSFT"]["forecast_available"] is False


# ---------------------------------------------------------------------------
# GET /data/sync-report -- symbol-rating enrichment (rating_consecutive_bad_cycles /
# rating_excluded, sourced from rating.symbol_rating_store.SymbolRatingStore)
# ---------------------------------------------------------------------------


class _FakeRatingStore:
    """Stand-in for rating.symbol_rating_store.SymbolRatingStore -- records
    the readonly flag it was constructed with and returns a scripted
    consecutive-bad-cycle count per symbol."""

    def __init__(self, *args, readonly: bool = False, **kwargs):
        self.readonly = readonly

    _CYCLES = {"AAPL": 0, "XOM": 7, "T": 2}
    calls = {"bulk": 0, "excluded": 0, "per_symbol": 0}

    def get_consecutive_bad_cycles(self, symbol: str) -> int:
        type(self).calls["per_symbol"] += 1
        return self._CYCLES.get(symbol.upper(), 0)

    def get_consecutive_bad_cycles_bulk(self, symbols):
        type(self).calls["bulk"] += 1
        return {str(s).upper(): self._CYCLES[str(s).upper()]
                for s in symbols if str(s).upper() in self._CYCLES}

    def get_excluded_symbols(self, *, threshold_cycles, known_symbols=None):
        # The store's rule: AAPL is held (never excluded); XOM / T measured not held.
        type(self).calls["excluded"] += 1
        return {s for s in (str(k).upper() for k in known_symbols)
                if s != "AAPL" and self._CYCLES.get(s, 0) >= threshold_cycles}


def test_sync_report_includes_rating_fields(monkeypatch):
    symbols = {
        "AAPL": {"symbol": "AAPL", "held": True, "coverage": "full"},
        # Not held, streak (7) >= default threshold (5) -> excluded.
        "XOM": {"symbol": "XOM", "held": False, "coverage": "uncovered"},
        # Not held, streak (2) < threshold -> not excluded.
        "T": {"symbol": "T", "held": False, "coverage": "uncovered"},
    }
    monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: object())
    monkeypatch.setattr(
        data_api, "build_sync_report",
        lambda snap, **kwargs: SimpleNamespace(to_dict=lambda: {"symbols": symbols, "generated_at": "x"}),
    )
    monkeypatch.setattr(
        "rating.symbol_rating_store.SymbolRatingStore", _FakeRatingStore,
    )
    _FakeRatingStore.calls = {"bulk": 0, "excluded": 0, "per_symbol": 0}
    with mock.patch.object(settings, "STATE_API_TOKEN", None), \
         mock.patch.object(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5):
        resp = client.get("/data/sync-report")
    assert resp.status_code == 200
    body = resp.json()["symbols"]
    # One batched read each, never one query per symbol.
    assert _FakeRatingStore.calls == {"bulk": 1, "excluded": 1, "per_symbol": 0}

    # Held symbol: never excluded regardless of streak.
    assert body["AAPL"]["rating_consecutive_bad_cycles"] == 0
    assert body["AAPL"]["rating_excluded"] is False

    # Not held, streak >= threshold -> excluded.
    assert body["XOM"]["rating_consecutive_bad_cycles"] == 7
    assert body["XOM"]["rating_excluded"] is True

    # Not held, streak < threshold -> not excluded.
    assert body["T"]["rating_consecutive_bad_cycles"] == 2
    assert body["T"]["rating_excluded"] is False


def test_sync_report_rating_enrichment_degrades_gracefully(monkeypatch):
    """A SymbolRatingStore failure (import error, DB outage, etc.) must never
    500 the whole endpoint (CONSTRAINT #6) -- the base sync-report payload
    still returns, just without the two rating keys on each symbol."""
    symbols = {"AAPL": {"symbol": "AAPL", "held": True, "coverage": "full"}}
    monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: object())
    monkeypatch.setattr(
        data_api, "build_sync_report",
        lambda snap, **kwargs: SimpleNamespace(to_dict=lambda: {"symbols": symbols, "generated_at": "x"}),
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr("rating.symbol_rating_store.SymbolRatingStore", _boom)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/sync-report")
    assert resp.status_code == 200
    body = resp.json()["symbols"]
    assert body["AAPL"]["symbol"] == "AAPL"
    assert "rating_consecutive_bad_cycles" not in body["AAPL"]
    assert "rating_excluded" not in body["AAPL"]


# ---------------------------------------------------------------------------
# GET /data/account
# ---------------------------------------------------------------------------


def test_account_snapshot(monkeypatch):
    snap = SimpleNamespace(to_dict=lambda: {"total_equity": 12345.0, "positions": {}})
    monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: snap)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/account")
    assert resp.status_code == 200
    assert resp.json()["total_equity"] == 12345.0


def test_account_never_starts_a_robinhood_login(monkeypatch):
    """GET /data/account is a read: it must ask for the cached snapshot only.
    With ROBINHOOD_AUTO_REFRESH_ENABLED and a snapshot older than 20 h, the
    default live path would push a device-approval prompt to the operator's
    phone and block the request (same bug the sync-report/explain test pins)."""
    calls = []

    def _fetch(*args, **kwargs):
        calls.append(kwargs)
        return None

    monkeypatch.setattr(data_api, "fetch_account_snapshot", _fetch)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        client.get("/data/account")
    assert calls and all(c.get("allow_live_fetch") is False for c in calls), calls


def test_account_read_failure_is_503_not_cold_state_404(monkeypatch):
    def _boom(**kw):
        raise RuntimeError("cache corrupt")

    monkeypatch.setattr(data_api, "fetch_account_snapshot", _boom)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/account")
    assert resp.status_code == 503
    assert "read failed" in resp.json()["detail"]


def test_account_404_on_cold_state(monkeypatch):
    """The handler's None branch (defensive: the real function never returns None)."""
    monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: None)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/account")
    assert resp.status_code == 404


def _real_fetch_with_empty_stores(monkeypatch, tmp_path, *, db=None, cache_text=None):
    """Run the REAL fetch_account_snapshot (not a mock of it) over an empty or
    broken DB tier and a JSON cache path under tmp_path."""
    import data.historical_store as hs
    import data.robinhood_portfolio as rp

    def _latest(self, *, raise_on_error=False):
        # Mirrors the real method: an error is re-raised only when asked,
        # otherwise swallowed into None.
        if isinstance(db, Exception):
            if raise_on_error:
                raise db
            return None
        return db

    monkeypatch.setattr(hs.HistoricalStore, "latest_account_snapshot", _latest)
    cache = tmp_path / "robinhood_account_cache.json"
    if cache_text is not None:
        cache.write_text(cache_text, encoding="utf-8")
    monkeypatch.setattr(rp, "_CACHE_PATH", cache)
    monkeypatch.setattr(data_api, "fetch_account_snapshot", rp.fetch_account_snapshot)


def test_account_cold_state_through_the_real_reader_is_404(monkeypatch, tmp_path):
    """Regression: fetch_account_snapshot(allow_live_fetch=False) RAISES on a cold
    store (it never returns None), so the 404 branch was unreachable and a
    never-stored snapshot showed as a 503 read failure."""
    _real_fetch_with_empty_stores(monkeypatch, tmp_path, db=None)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/account")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "No account snapshot available"


def test_account_unreadable_db_through_the_real_reader_is_503_not_404(monkeypatch, tmp_path):
    """A DB tier that cannot be READ is a failure, never 'no snapshot yet'."""
    _real_fetch_with_empty_stores(monkeypatch, tmp_path, db=OSError("disk I/O error"))
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/account")
    assert resp.status_code == 503
    assert "read failed" in resp.json()["detail"]


def test_account_corrupt_json_cache_through_the_real_reader_is_503_not_404(monkeypatch, tmp_path):
    _real_fetch_with_empty_stores(monkeypatch, tmp_path, db=None, cache_text="{not json")
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/account")
    assert resp.status_code == 503


# TestCORSLanTailscale (the LAN/Tailscale-origin reflection contract) lives
# in tests/test_cors_lan_tailscale_contract.py, shared byte-for-byte with
# control_api/metrics_api/pilots_api/state_api's identical versions of this test.


# ===========================================================================
# POST /data/sync + GET /data/provider-status (webapp parity gaps G8/G9).
# Appended at the end of the file per this repo's multi-agent collision
# protocol (other agents append their own new test classes elsewhere in this
# same file concurrently on separate branches).
# ===========================================================================


class TestDataSyncWrite:
    """POST /data/sync — fail-closed require_write_token STACKED with the
    dedicated UNIVERSE_SYNC_ENABLED master flag."""

    async def _fake_async_sync_now(self, snapshot, **kwargs):
        return SimpleNamespace(
            symbols={"AAPL": object(), "NVDA": object()},
            to_dict=lambda: {"symbols": ["AAPL", "NVDA"], "generated_at": "x"},
        )

    def test_fails_closed_when_universe_sync_disabled(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
            with mock.patch.object(settings, "UNIVERSE_SYNC_ENABLED", False):
                resp = client.post(
                    "/data/sync", headers={"Authorization": "Bearer secret"}
                )
        assert resp.status_code == 403

    def test_fails_closed_when_state_api_token_unset(self):
        """Unlike a fail-open GET, POST /data/sync uses require_write_token,
        which fails CLOSED when STATE_API_TOKEN is unset -- mirrors
        PUT /data/universe's existing posture."""
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "UNIVERSE_SYNC_ENABLED", True):
                resp = client.post(
                    "/data/sync", headers={"Authorization": "Bearer anything"}
                )
        assert resp.status_code == 403

    def test_401_on_wrong_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
            with mock.patch.object(settings, "UNIVERSE_SYNC_ENABLED", True):
                resp = client.post(
                    "/data/sync", headers={"Authorization": "Bearer WRONG"}
                )
        assert resp.status_code == 401

    def test_happy_path_calls_async_sync_now_and_echoes(self, monkeypatch):
        monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: object())
        monkeypatch.setattr(data_api, "load_snapshot", lambda: {"signals": []})
        monkeypatch.setattr(data_api, "async_sync_now", self._fake_async_sync_now)
        with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
            with mock.patch.object(settings, "UNIVERSE_SYNC_ENABLED", True):
                resp = client.post(
                    "/data/sync", headers={"Authorization": "Bearer secret"}
                )
        assert resp.status_code == 200
        body = resp.json()
        assert body["default_tickers"] == ["AAPL", "NVDA"]
        assert body["report"] == {"symbols": ["AAPL", "NVDA"], "generated_at": "x"}
        assert body["applies"] == "next_daemon_restart"

    def test_never_forces_a_live_login(self, monkeypatch):
        """fetch_account_snapshot must always be called with force=False —
        force=True can block on interactive MFA stdin, unsafe inside a
        headless HTTP request handler."""
        captured = {}

        def _fetch(force=False, **kw):
            captured["force"] = force
            captured["allow_live_fetch"] = kw.get("allow_live_fetch", True)
            return object()

        monkeypatch.setattr(data_api, "fetch_account_snapshot", _fetch)
        monkeypatch.setattr(data_api, "load_snapshot", lambda: {"signals": []})
        monkeypatch.setattr(data_api, "async_sync_now", self._fake_async_sync_now)
        with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
            with mock.patch.object(settings, "UNIVERSE_SYNC_ENABLED", True):
                client.post("/data/sync", headers={"Authorization": "Bearer secret"})
        assert captured["force"] is False
        # sw152: cache only, even with ROBINHOOD_AUTO_REFRESH_ENABLED on --
        # the default allow_live_fetch=True would let Tier 3 start a
        # device-approval login from this handler.
        assert captured["allow_live_fetch"] is False

    def test_tolerates_missing_account_snapshot(self, monkeypatch):
        def _fetch(**kw):
            raise RuntimeError("no robinhood creds")

        called = {}

        async def _sync(snapshot, **kwargs):
            called["snapshot"] = snapshot
            return SimpleNamespace(symbols={}, to_dict=lambda: {"symbols": []})

        monkeypatch.setattr(data_api, "fetch_account_snapshot", _fetch)
        monkeypatch.setattr(data_api, "load_snapshot", lambda: {"signals": []})
        monkeypatch.setattr(data_api, "async_sync_now", _sync)
        with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
            with mock.patch.object(settings, "UNIVERSE_SYNC_ENABLED", True):
                resp = client.post(
                    "/data/sync", headers={"Authorization": "Bearer secret"}
                )
        assert resp.status_code == 200
        assert called["snapshot"] is None  # degraded to None, never raised

    def test_sync_failure_returns_503_never_500(self, monkeypatch):
        async def _boom(snapshot, **kwargs):
            raise RuntimeError("provider outage")

        monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: object())
        monkeypatch.setattr(data_api, "load_snapshot", lambda: {"signals": []})
        monkeypatch.setattr(data_api, "async_sync_now", _boom)
        with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
            with mock.patch.object(settings, "UNIVERSE_SYNC_ENABLED", True):
                resp = client.post(
                    "/data/sync", headers={"Authorization": "Bearer secret"}
                )
        assert resp.status_code == 503

    def test_write_never_logs_token(self, monkeypatch, caplog):
        monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: object())
        monkeypatch.setattr(data_api, "load_snapshot", lambda: {"signals": []})
        monkeypatch.setattr(data_api, "async_sync_now", self._fake_async_sync_now)
        with caplog.at_level("DEBUG"):
            with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
                with mock.patch.object(settings, "UNIVERSE_SYNC_ENABLED", True):
                    client.post("/data/sync", headers={"Authorization": "Bearer secret"})
        assert "secret" not in caplog.text


class TestUniverseSyncInvariants:
    def test_universe_sync_enabled_is_gui_writable(self):
        """UNIVERSE_SYNC_ENABLED was previously a hand-set-only invariant (like
        the other *_WRITES_ENABLED flags in api/pilots_api.py) but was made
        GUI-writable by operator decision. It must stay a non-secret allowlisted
        key (POST /data/sync remains gated independently by STATE_API_TOKEN via
        require_write_token, so this flag's own writability is not the sole
        safeguard)."""
        from shared import env_io

        assert "UNIVERSE_SYNC_ENABLED" in env_io.ALLOWED_KEYS
        assert "UNIVERSE_SYNC_ENABLED" not in env_io.SECRET_KEYS


class TestProviderStatus:
    """GET /data/provider-status — fail-open read."""

    def test_shape_and_values(self, monkeypatch):
        provider = SimpleNamespace(
            quote_source="fmp", is_realtime=True, source_name="yahoo_computed",
        )
        monkeypatch.setattr(data_api, "get_provider", lambda: provider)
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "MARKET_DATA_QUOTE_TTL_SECONDS", 45):
                resp = client.get("/data/provider-status")
        assert resp.status_code == 200
        body = resp.json()
        assert body == {
            "provider": "fmp",
            "is_realtime": True,
            "mode": "real_time",
            "quote_ttl_seconds": 45,
            "fundamentals_source": "yahoo_computed",
        }

    def test_delayed_mode_for_non_realtime_provider(self, monkeypatch):
        provider = SimpleNamespace(
            quote_source="yfinance", is_realtime=False, source_name="yahoo_computed",
        )
        monkeypatch.setattr(data_api, "get_provider", lambda: provider)
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            resp = client.get("/data/provider-status")
        body = resp.json()
        assert body["mode"] == "delayed"
        assert body["is_realtime"] is False

    def test_fail_open_read_with_no_token(self, monkeypatch):
        monkeypatch.setattr(data_api, "get_provider", lambda: SimpleNamespace(
            quote_source="yfinance", is_realtime=False, source_name="yahoo_computed",
        ))
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            resp = client.get("/data/provider-status")
        assert resp.status_code == 200

    def test_401_on_wrong_read_token(self, monkeypatch):
        monkeypatch.setattr(data_api, "get_provider", lambda: SimpleNamespace(
            quote_source="yfinance", is_realtime=False, source_name="yahoo_computed",
        ))
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get(
                "/data/provider-status", headers={"Authorization": "Bearer wrong"}
            )
        assert resp.status_code == 401


def _all_route_paths(app) -> set:
    """Recursively collect every route path served by *app* -- see the
    identically-named helper's docstring in test_control_api.py for why a
    plain top-level scan of ``app.routes`` is not sufficient in the FastAPI/
    Starlette version this repo pins."""
    paths: set = set()
    stack = list(app.routes)
    while stack:
        route = stack.pop()
        path = getattr(route, "path", None)
        if path:
            paths.add(path)
        original_router = getattr(route, "original_router", None)
        if original_router is not None:
            stack.extend(original_router.routes)
    return paths


def test_mounts_tick_ws_route_but_not_the_unrelated_training_status_route():
    """Route-bleed regression guard, mirroring
    test_control_api.py::test_mounts_training_status_ws_route_but_not_the_unrelated_tick_route.
    This app correctly serves /ws/ticks/{symbol} (its own live-market-tick
    capability) but must NOT also serve /ws/training/status -- that route's
    broadcast singletons (training_status_manager/_MAIN_LOOP) are only ever
    populated by api/control_api.py's own startup hook and create_job/
    stream_job_logs call sites, so a copy mounted here could never broadcast
    anything. Both routers used to be one shared ``ws_router`` that any
    mounting process pulled in whole; see api/ws_api.py's docstring."""
    paths = _all_route_paths(data_api.app)
    assert "/ws/ticks/{symbol}" in paths
    assert "/ws/training/status" not in paths


# ---------------------------------------------------------------------------
# Removed routes stay removed (2026-10 dead-tab cleanup)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/data/trends/stitch-demo"),
        ("get", "/data/svi-stitching-demo"),
        ("post", "/data/pairs/analyze"),
        ("post", "/data/pairs/scan"),
        ("post", "/data/cache-long-short/simulate"),
    ],
)
def test_removed_demo_and_archived_routes_are_gone(method, path):
    """The SVI stitching demo, the Pairs radar recompute and the Cache L/S
    simulate routes were removed with their webapp screens."""
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = getattr(client, method)(path, json={}) if method == "post" else client.get(path)
    assert resp.status_code in (404, 405)


# ---------------------------------------------------------------------------
# Explain This Ticker — GET /data/explain/{symbol}
# ---------------------------------------------------------------------------


def test_explain_ticker_tracked_full_success(monkeypatch):
    profile_data = {
        "symbol": "AAPL",
        "companyName": "Apple Inc.",
        "description": "Apple Inc. designs, manufactures, and markets smartphones...",
        "sector": "Technology",
        "industry": "Consumer Electronics",
        "exchange": "NASDAQ",
        "website": "https://www.apple.com",
        "ceo": "Timothy D. Cook",
        "mktCap": 3450000000000.0,
    }
    monkeypatch.setattr(data_api, "company_profile", lambda sym: profile_data)

    symbol_status = SimpleNamespace(
        symbol="AAPL",
        held=True,
        quantity=15.0,
        avg_cost=182.50,
        market_value=2737.50,
        coverage=SimpleNamespace(value="full"),
        watchlists=("file:watchlist.txt",),
    )
    monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: object())
    monkeypatch.setattr(
        data_api,
        "build_sync_report",
        lambda snap, **kwargs: SimpleNamespace(symbols={"AAPL": symbol_status}),
    )

    # Shaped exactly like a real output/state_snapshot.json signals[] entry
    # (snake_case, see reporting/state_snapshot.py / main_orchestrator.py's
    # _write_state_snapshot) -- NOT the permanently-empty DailySignals table.
    signals_row = {
        "symbol": "AAPL",
        "_as_of": "2026-09-07T12:00:00",
        "action": "HOLD",
        "advisory_action": "BUY",
        "kelly_target": 0.045,
        "buy_range": "180.00-184.00",
        "sell_range": "195.00-205.00",
        "hmm_risk_on": 0.85,
        "macro_status": "EXPANSION",
        "garch_vol": 0.18,
        "news_sentiment": 0.62,
        "value_z": 0.45,
        "quality_z": 1.20,
        "lowvol_z": 0.30,
        "size_z": -0.10,
        "multifactor_composite": 0.65,
        "xsec_12_1m": 0.12,
        "xsec_momentum_rank": 0.82,
    }
    monkeypatch.setattr(data_api, "_load_symbol_signal", lambda sym: signals_row)

    fresh_dates = pd.date_range(end=date.today(), periods=10, freq="D")
    bars_df = pd.DataFrame(
        {
            "Open": np.linspace(100, 104, 10),
            "High": np.linspace(101, 105, 10),
            "Low": np.linspace(99, 103, 10),
            "Close": np.linspace(100.5, 104.5, 10),
            "Volume": [1_000_000] * 10,
        },
        index=fresh_dates,
    )
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=bars_df))

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/explain/AAPL")

    assert resp.status_code == 200
    data = resp.json()

    assert data["symbol"] == "AAPL"

    # Profile assertions
    prof = data["company_profile"]
    assert prof["available"] is True
    assert prof["company_name"] == "Apple Inc."
    assert prof["ceo"] == "Timothy D. Cook"
    assert prof["market_cap"] == 3450000000000.0
    assert prof["source"] == "fmp"
    assert prof["reason"] is None

    # Tracking assertions
    trk = data["tracking"]
    assert trk["tracked"] is True
    assert trk["held"] is True
    assert trk["quantity"] == 15.0
    assert trk["avg_cost"] == 182.50
    assert trk["market_value"] == 2737.50
    assert trk["coverage_status"] == "full"
    assert trk["watchlists"] == ["file:watchlist.txt"]
    assert any("Held in portfolio" in r for r in trk["reasons"])
    assert any("Tracked via watchlist 'file:watchlist.txt'" in r for r in trk["reasons"])

    # Factor breakdown assertions
    fb = data["factor_breakdown"]
    assert fb["available"] is True
    assert fb["as_of"] == "2026-09-07T12:00:00"
    assert fb["multifactor"]["value_z"] == 0.45
    assert fb["multifactor"]["low_vol_z"] == 0.30
    assert fb["multifactor"]["composite"] == 0.65
    assert fb["momentum"]["xsec_momentum_rank"] == 0.82
    assert fb["volatility_regime"]["regime"] == "EXPANSION"
    assert fb["volatility_regime"]["hmm_risk_on_probability"] == 0.85
    # advisory_action (holding-aware overlay) wins over the raw "action".
    assert fb["tactical"]["action"] == "BUY"
    assert fb["tactical"]["buy_range"] == "180.00-184.00"
    assert fb["sentiment"]["aggregate_score"] == 0.62
    assert fb["raw_factors"]["macro_status"] == "EXPANSION"
    assert fb["reason"] is None

    # Price history assertions
    ph = data["price_history_status"]
    assert ph["available"] is True
    assert ph["bar_count"] == 10
    assert ph["status"] == "ok"
    assert ph["latest_close"] is not None


def test_explain_ticker_untracked_symbol_honesty(monkeypatch):
    monkeypatch.setattr(data_api, "company_profile", lambda sym: None)
    monkeypatch.setattr(data_api, "fetch_account_snapshot", lambda **kw: None)
    monkeypatch.setattr(
        data_api,
        "build_sync_report",
        lambda snap, **kwargs: SimpleNamespace(symbols={}),
    )
    monkeypatch.setattr(data_api, "_load_symbol_signal", lambda sym: None)
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=None))

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/explain/XYZ")

    assert resp.status_code == 200
    data = resp.json()

    assert data["symbol"] == "XYZ"

    # Profile honesty
    assert data["company_profile"]["available"] is False
    assert data["company_profile"]["company_name"] is None
    assert data["company_profile"]["reason"] == "FMP profile unavailable for XYZ"

    # Tracking honesty: untracked must have quantity=None, not 0.0
    trk = data["tracking"]
    assert trk["tracked"] is False
    assert trk["held"] is False
    assert trk["quantity"] is None
    assert trk["avg_cost"] is None
    assert trk["coverage_status"] == "untracked"
    assert trk["watchlists"] == []
    assert trk["reasons"] == ["Symbol is not currently held or included in any active watchlist"]

    # Factors honesty: no fabricated composite or dummy scores
    fb = data["factor_breakdown"]
    assert fb["available"] is False
    assert fb["as_of"] is None
    assert fb["multifactor"] is None
    assert fb["raw_factors"] == {}
    assert fb["reason"] == "No signals computed this cycle for XYZ"

    # Price history honesty
    ph = data["price_history_status"]
    assert ph["available"] is False
    assert ph["bar_count"] == 0
    assert ph["status"] == "no_data"
    assert ph["reason"] == "No cached price bars found in historical store"


def test_explain_ticker_stale_price_bars(monkeypatch):
    # Bars ending in 2020 (far older than 7 days)
    old_dates = pd.date_range("2020-01-01", periods=5, freq="D")
    old_bars = pd.DataFrame(
        {
            "Open": [10.0] * 5,
            "High": [11.0] * 5,
            "Low": [9.0] * 5,
            "Close": [10.5] * 5,
            "Volume": [1000] * 5,
        },
        index=old_dates,
    )
    monkeypatch.setattr(data_api, "company_profile", lambda sym: None)
    monkeypatch.setattr(data_api, "build_sync_report", lambda snap, **kwargs: SimpleNamespace(symbols={}))
    monkeypatch.setattr(data_api, "_load_symbol_signal", lambda sym: None)
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=old_bars))

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/explain/OLDTICKER")

    assert resp.status_code == 200
    ph = resp.json()["price_history_status"]
    assert ph["available"] is True
    assert ph["bar_count"] == 5
    assert ph["status"] == "stale"
    assert "2020-01-05" in ph["latest_date"]
    assert ">7 days old" in ph["reason"]


def test_explain_ticker_nan_cleaning(monkeypatch):
    """Ensure non-finite / NaN values are recursively cleaned to JSON null."""
    signals_row = {
        "symbol": "NAN",
        "_as_of": "2026-09-07T12:00:00",
        "value_z": float("nan"),
        "garch_vol": float("inf"),
        "hmm_risk_on": float("-inf"),
    }
    monkeypatch.setattr(data_api, "company_profile", lambda sym: {"mktCap": float("nan")})
    symbol_status = SimpleNamespace(
        symbol="NAN",
        held=True,
        quantity=10.0,
        avg_cost=float("nan"),
        market_value=float("nan"),
        coverage=SimpleNamespace(value="full"),
        watchlists=(),
    )
    monkeypatch.setattr(data_api, "build_sync_report", lambda snap, **kwargs: SimpleNamespace(symbols={"NAN": symbol_status}))
    monkeypatch.setattr(data_api, "_load_symbol_signal", lambda sym: signals_row)
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=None))

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/explain/NAN")

    assert resp.status_code == 200
    data = resp.json()
    assert data["company_profile"]["market_cap"] is None
    assert data["tracking"]["avg_cost"] is None
    assert data["tracking"]["market_value"] is None
    assert data["factor_breakdown"]["multifactor"]["value_z"] is None
    assert data["factor_breakdown"]["volatility_regime"]["garch_vol"] is None
    assert data["factor_breakdown"]["volatility_regime"]["hmm_risk_on_probability"] is None


def test_explain_ticker_empty_symbol_validation():
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/explain/%20%20")
    assert resp.status_code == 422
    assert "Symbol cannot be empty" in resp.json()["detail"]


def test_explain_ticker_bearer_auth(monkeypatch):
    monkeypatch.setattr(data_api, "company_profile", lambda sym: None)
    monkeypatch.setattr(data_api, "build_sync_report", lambda snap, **kwargs: SimpleNamespace(symbols={}))
    monkeypatch.setattr(data_api, "_load_symbol_signal", lambda sym: None)
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=None))

    with mock.patch.object(settings, "STATE_API_TOKEN", "test-secret-token"):
        # Without auth header
        resp_unauth = client.get("/data/explain/AAPL")
        assert resp_unauth.status_code == 401

        # With bad token
        resp_bad = client.get("/data/explain/AAPL", headers={"Authorization": "Bearer wrong-token"})
        assert resp_bad.status_code == 401

        # With valid token
        resp_ok = client.get("/data/explain/AAPL", headers={"Authorization": "Bearer test-secret-token"})
        assert resp_ok.status_code == 200


def test_explain_ticker_rating_excluded_symbol(monkeypatch):
    symbol_status = SimpleNamespace(
        symbol="DROP",
        held=False,
        quantity=0.0,
        avg_cost=float("nan"),
        market_value=float("nan"),
        coverage=SimpleNamespace(value="uncovered"),
        watchlists=("watchlist1",),
    )
    monkeypatch.setattr(data_api, "company_profile", lambda sym: None)
    monkeypatch.setattr(data_api, "build_sync_report", lambda snap, **kwargs: SimpleNamespace(symbols={"DROP": symbol_status}))
    monkeypatch.setattr(data_api, "_load_symbol_signal", lambda sym: None)
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=None))

    class _MockRatingStore:
        def __init__(self, readonly=True):
            pass
        def get_consecutive_bad_cycles(self, sym):
            return 7
        def get_excluded_symbols(self, *, threshold_cycles, known_symbols=None):
            return {str(s).upper() for s in known_symbols}

    monkeypatch.setattr("rating.symbol_rating_store.SymbolRatingStore", _MockRatingStore)

    with mock.patch.object(settings, "STATE_API_TOKEN", None), \
         mock.patch.object(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5):
        resp = client.get("/data/explain/DROP")

    assert resp.status_code == 200
    trk = resp.json()["tracking"]
    assert trk["rating_consecutive_bad_cycles"] == 7
    assert trk["rating_excluded"] is True
    assert any("Excluded by rating filter (7 consecutive bad cycles)" in r for r in trk["reasons"])


# -- rating_excluded must follow the store's own auto-drop rule (batch1 review) --

def _rating_db(tmp_path, rows):
    """Real SymbolRatingStore on a temp DB: ``rows`` = [(symbol, is_held), ...]
    written as 5 consecutive BAD cycles each, newest row carrying that holding."""
    import functools
    from rating.symbol_rating_store import SymbolRatingStore

    url = f"sqlite:///{tmp_path / 'rating_api.db'}"
    store = SymbolRatingStore(db_url=url)
    bad = lambda sym, held: {"symbol": sym, "score": 20.0, "action_signal": "RISK REDUCE",
                             "tier": "BAD", "is_held": held}
    for _ in range(5):
        store.record_ratings([bad(sym, False if held is None else held) for sym, held in rows])
    store.record_ratings([bad(sym, held) for sym, held in rows])  # newest row
    return functools.partial(SymbolRatingStore, db_url=url)


@pytest.mark.parametrize("snapshot", [None, object()])
def test_sync_report_rating_excluded_follows_store_rule(monkeypatch, tmp_path, snapshot):
    """Snapshot unavailable -> every symbol reads held=False in the report, but a
    symbol whose newest rating row has an UNKNOWN holding is kept by auto-drop,
    so the badge must say excluded=False. Measured not-held + streak -> True;
    held -> False."""
    factory = _rating_db(tmp_path, [("UNK", None), ("GONE", False), ("HELD", True)])
    symbols = {s: {"symbol": s, "held": False, "coverage": "uncovered"} for s in ("UNK", "GONE", "HELD")}
    if snapshot is not None:
        symbols["HELD"]["held"] = True

    def _snap(**kw):
        if snapshot is None:
            raise RuntimeError("no snapshot")
        return snapshot

    monkeypatch.setattr(data_api, "fetch_account_snapshot", _snap)
    monkeypatch.setattr(
        data_api, "build_sync_report",
        lambda snap, **kwargs: SimpleNamespace(to_dict=lambda: {"symbols": symbols, "generated_at": "x"}),
    )
    monkeypatch.setattr("rating.symbol_rating_store.SymbolRatingStore", factory)
    with mock.patch.object(settings, "STATE_API_TOKEN", None), \
         mock.patch.object(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5):
        body = client.get("/data/sync-report").json()["symbols"]
    assert body["UNK"]["rating_excluded"] is False      # unknown holding, even with no snapshot
    assert body["UNK"]["rating_consecutive_bad_cycles"] == 6
    assert body["GONE"]["rating_excluded"] is True       # measured not held + streak
    assert body["HELD"]["rating_excluded"] is False      # held


@pytest.mark.parametrize("sym,expected", [("UNK", False), ("GONE", True), ("HELD", False)])
def test_explain_rating_excluded_follows_store_rule_without_snapshot(monkeypatch, tmp_path, sym, expected):
    factory = _rating_db(tmp_path, [("UNK", None), ("GONE", False), ("HELD", True)])
    status = SimpleNamespace(
        symbol=sym, held=False, quantity=0.0, avg_cost=float("nan"),
        market_value=float("nan"), coverage=SimpleNamespace(value="uncovered"), watchlists=(),
    )

    def _no_snapshot(**kw):
        raise RuntimeError("no snapshot")

    monkeypatch.setattr(data_api, "fetch_account_snapshot", _no_snapshot)
    monkeypatch.setattr(data_api, "company_profile", lambda s: None)
    monkeypatch.setattr(data_api, "build_sync_report", lambda snap, **kw: SimpleNamespace(symbols={sym: status}))
    monkeypatch.setattr(data_api, "_load_symbol_signal", lambda s: None)
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=None))
    monkeypatch.setattr("rating.symbol_rating_store.SymbolRatingStore", factory)
    with mock.patch.object(settings, "STATE_API_TOKEN", None), \
         mock.patch.object(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5):
        trk = client.get(f"/data/explain/{sym}").json()["tracking"]
    assert trk["rating_excluded"] is expected


def test_explain_ticker_factor_breakdown_reads_real_state_snapshot(monkeypatch):
    """Regression test for the audit finding that an earlier revision of this
    endpoint queried the DailySignals SQLite table directly -- a table no
    live code path in this repo ever writes a row into (see
    docs/known_issues/daily_signals_missing_table.md), so factor_breakdown
    would ALWAYS report unavailable in every real deployment.

    Exercises the real ``load_snapshot()`` -> ``find_signal()`` path
    end-to-end (only ``data_api.load_snapshot`` is monkeypatched, not the
    ``_load_symbol_signal`` seam itself) so a future regression back to a
    DailySignals-shaped query would fail this test even if
    ``_load_symbol_signal`` were mocked elsewhere in this file.
    """
    fake_snapshot = {
        "timestamp": "2026-09-07T08:00:00+00:00",
        "signals": [
            {
                "symbol": "SNAP",
                "action": "HOLD",
                "advisory_action": "BUY",
                "kelly_target": 0.08,
                "buy_range": "50.00-52.00",
                "sell_range": "60.00-62.00",
                "hmm_risk_on": 0.71,
                "macro_status": "RISK_ON",
                "garch_vol": 0.22,
                "news_sentiment": 0.4,
                "value_z": 0.9,
                "quality_z": 0.2,
                "lowvol_z": -0.3,
                "size_z": 0.1,
                "multifactor_composite": 0.4,
                "xsec_12_1m": 0.05,
                "xsec_momentum_rank": 0.6,
            },
            # A second, unrelated symbol proves find_signal() actually
            # matches by ticker rather than always returning the first row.
            {"symbol": "OTHER", "action": "SELL"},
        ],
    }
    monkeypatch.setattr(data_api, "company_profile", lambda sym: None)
    monkeypatch.setattr(data_api, "build_sync_report", lambda snap, **kwargs: SimpleNamespace(symbols={}))
    monkeypatch.setattr(data_api, "load_snapshot", lambda: fake_snapshot)
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=None))

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/explain/SNAP")

    assert resp.status_code == 200
    fb = resp.json()["factor_breakdown"]
    assert fb["available"] is True
    assert fb["as_of"] == "2026-09-07T08:00:00+00:00"
    assert fb["tactical"]["action"] == "BUY"
    assert fb["tactical"]["buy_range"] == "50.00-52.00"
    assert fb["volatility_regime"]["regime"] == "RISK_ON"
    assert fb["volatility_regime"]["hmm_risk_on_probability"] == 0.71
    assert fb["sentiment"]["aggregate_score"] == 0.4
    assert fb["multifactor"]["composite"] == 0.4


def test_explain_ticker_factor_breakdown_absent_from_snapshot_is_honest(monkeypatch):
    """A symbol with no entry in the real signals[] list this cycle must
    report the honest 'no signals computed' state -- never a fabricated or
    zeroed-out row (CONSTRAINT #4)."""
    monkeypatch.setattr(data_api, "company_profile", lambda sym: None)
    monkeypatch.setattr(data_api, "build_sync_report", lambda snap, **kwargs: SimpleNamespace(symbols={}))
    monkeypatch.setattr(
        data_api,
        "load_snapshot",
        lambda: {"timestamp": "2026-09-07T08:00:00+00:00", "signals": [{"symbol": "OTHER"}]},
    )
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=None))

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/explain/GHOST")

    assert resp.status_code == 200
    fb = resp.json()["factor_breakdown"]
    assert fb["available"] is False
    assert fb["as_of"] is None
    assert fb["multifactor"] is None
    assert fb["reason"] == "No signals computed this cycle for GHOST"


def test_load_symbol_signal_degrades_on_missing_snapshot(monkeypatch):
    """No output/state_snapshot.json on disk (a fresh clone/cold start) must
    degrade to None, never raise -- CONSTRAINT #6."""
    monkeypatch.setattr(data_api, "load_snapshot", lambda: None)
    assert data_api._load_symbol_signal("AAPL") is None


def test_load_symbol_signal_degrades_on_snapshot_read_failure(monkeypatch):
    """A corrupt/unreadable snapshot file must degrade to None rather than
    propagating out of the endpoint (CONSTRAINT #6)."""

    def _raise():
        raise OSError("disk read error")

    monkeypatch.setattr(data_api, "load_snapshot", _raise)
    assert data_api._load_symbol_signal("AAPL") is None


def test_load_symbol_signal_degrades_on_malformed_snapshot(monkeypatch):
    """A snapshot that parses but isn't the expected shape (e.g. 'signals'
    is not a list) must degrade to None, never raise."""
    monkeypatch.setattr(data_api, "load_snapshot", lambda: {"signals": "not-a-list"})
    assert data_api._load_symbol_signal("AAPL") is None


def test_explain_ticker_malformed_quantity_degrades_honestly(monkeypatch):
    """Regression test: a malformed (non-numeric) SymbolStatus.quantity used
    to raise an uncaught ValueError out of the whole endpoint (HTTP 500)
    instead of degrading -- a CONSTRAINT #6 violation for a section that is
    supposed to always return 200 with honest per-field nulling. The fix
    routes quantity/avg_cost/market_value through pilots.scoring._coerce_float
    (never a bare float()/math.isnan()), so a non-numeric value degrades to
    None instead of crashing the request."""
    bad_status = SimpleNamespace(
        symbol="MALFORMED_QTY",
        held=True,
        quantity="not-a-number",
        avg_cost=100.0,
        market_value=1000.0,
        coverage=SimpleNamespace(value="full"),
        watchlists=(),
    )
    monkeypatch.setattr(data_api, "company_profile", lambda s: None)
    monkeypatch.setattr(
        data_api,
        "build_sync_report",
        lambda snap, **k: SimpleNamespace(symbols={"MALFORMED_QTY": bad_status}),
    )
    monkeypatch.setattr(data_api, "_load_symbol_signal", lambda s: None)
    monkeypatch.setattr(data_api, "HistoricalStore", lambda **k: _FakeStore(bars=None))

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/data/explain/MALFORMED_QTY")

    assert resp.status_code == 200
    trk = resp.json()["tracking"]
    assert trk["tracked"] is True
    assert trk["held"] is True
    # Malformed quantity degrades to None -- never fabricated as 0.0 or a
    # crash. avg_cost is a genuine float and survives unaffected.
    assert trk["quantity"] is None
    assert trk["avg_cost"] == 100.0
    # The reason text says "unknown", not a fabricated "0.0 shares".
    assert any("Held in portfolio (unknown shares @ $100.00)" in r for r in trk["reasons"])

