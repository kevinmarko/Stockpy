"""Tests for GET /risk/var-es (pilots/var_es.py) and the shared VaR/ES math
(validation/var_es.py).

Every store here is the per-test temp DB the root conftest's
``_isolate_historical_store_db_in_tests`` points bare ``HistoricalStore()`` at;
the route opens the same file read-only. No test touches the network: the
helper's offline provider is the only bars provider it ever gives the store.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from unittest import mock

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from pilots import var_es as var_es_mod
from settings import settings
from validation.var_es import var_es_from_returns

# Loopback host: require_read_token fails closed for non-loopback clients.
client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))


@pytest.fixture(autouse=True)
def _fresh_cache():
    var_es_mod.clear_cache()
    yield
    var_es_mod.clear_cache()


@pytest.fixture(autouse=True)
def _no_read_token():
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        yield


def _bars(n: int, *, seed: int, vol: float = 0.02, end: pd.Timestamp | None = None) -> pd.DataFrame:
    end = end if end is not None else pd.Timestamp(datetime.now(timezone.utc).date()) - pd.Timedelta(days=1)
    idx = pd.bdate_range(end=end, periods=n)
    rng = np.random.default_rng(seed)
    close = 100.0 * np.cumprod(1.0 + rng.normal(0.0005, vol, size=n))
    return pd.DataFrame(
        {"Open": close, "High": close, "Low": close, "Close": close, "Volume": 1000},
        index=idx,
    )


def _store():
    from data.historical_store import HistoricalStore

    return HistoricalStore()


def _seed_snapshot(store, positions: dict, *, fetched_at: datetime | None = None) -> None:
    from data.robinhood_portfolio import AccountSnapshot, PortfolioPosition

    pos = {}
    for sym, (qty, price) in positions.items():
        pos[sym] = PortfolioPosition(
            symbol=sym, quantity=qty, average_cost=price, current_price=price,
            market_value=qty * price, unrealized_pl=0.0, unrealized_pl_pct=0.0,
            dividends_received=None, name=sym,
        )
    store.save_account_snapshot(AccountSnapshot(
        positions=pos, buying_power=100.0, total_equity=sum(q * p for q, p in positions.values()),
        total_dividends=0.0, fetched_at=fetched_at or datetime.now(timezone.utc),
    ))


# ---------------------------------------------------------------------------
# validation/var_es.py
# ---------------------------------------------------------------------------

class TestVarEsMath:
    def test_historical_matches_numpy(self):
        rng = np.random.default_rng(1)
        r = pd.Series(rng.normal(0, 0.02, 300))
        res = var_es_from_returns(r, 0.95)
        exp_var = np.percentile(r, 5)
        assert res.var == exp_var  # bit-identical: 1-0.95 is rounded to 0.05
        assert res.es == r[r <= exp_var].mean()
        assert res.tail_count == int((r <= exp_var).sum())
        assert res.sample_size == 300

    def test_parametric(self):
        from scipy.stats import norm

        rng = np.random.default_rng(2)
        r = pd.Series(rng.normal(0, 0.02, 300))
        res = var_es_from_returns(r, 0.95, "parametric")
        assert res.var == norm.ppf(0.05, r.mean(), r.std())
        assert res.tail_count is None

    def test_degenerate_and_short_are_reasons_not_numbers(self):
        flat = var_es_from_returns(pd.Series([0.0] * 50))
        assert flat.var is None and flat.es is None and "degenerate" in flat.reason
        short = var_es_from_returns(pd.Series([0.01]))
        assert short.var is None and short.reason

    def test_bad_arguments_raise(self):
        with pytest.raises(ValueError):
            var_es_from_returns(pd.Series([0.1, 0.2]), 1.0)
        with pytest.raises(ValueError):
            var_es_from_returns(pd.Series([0.1, 0.2]), 0.95, "monte_carlo")


# ---------------------------------------------------------------------------
# pilots/var_es.py + GET /risk/var-es
# ---------------------------------------------------------------------------

class TestVarEsRoute:
    def test_happy_path_with_graduated_degrade(self):
        store = _store()
        store._upsert_bars("AAA", _bars(400, seed=1), source="test")
        store._upsert_bars("BBB", _bars(400, seed=2, vol=0.03), source="test")
        store._upsert_bars("NEW", _bars(50, seed=3), source="test")
        _seed_snapshot(store, {"AAA": (10, 100.0), "BBB": (5, 200.0), "NEW": (1, 50.0), "ZERO": (0, 10.0)})

        resp = client.get("/risk/var-es")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True and body["reason"] is None
        assert body["method"] == "historical"
        assert body["confidence"] == 0.95 and body["lookback"] == 252
        assert body["positions_source"] == "robinhood_account_snapshot"
        assert body["as_of"] is not None and body["cached"] is False

        syms = {p["symbol"] for p in body["positions"]}
        assert syms == {"AAA", "BBB"}
        unavailable = {u["symbol"]: u["reason"] for u in body["unavailable"]}
        assert "insufficient history" in unavailable["NEW"]
        assert "market value" in unavailable["ZERO"]

        port = body["portfolio"]
        assert port["n_included"] == 2 and port["n_positions"] == 4
        assert port["covered_market_value"] == pytest.approx(2000.0)
        assert port["total_market_value"] == pytest.approx(2050.0)
        assert port["coverage_fraction"] == pytest.approx(2000.0 / 2050.0)
        assert port["sample_size"] == 252
        weights = {p["symbol"]: p["weight"] for p in body["positions"]}
        assert weights == {"AAA": pytest.approx(0.5), "BBB": pytest.approx(0.5)}

        # Independent recomputation of the portfolio number from the same bars.
        ra = store.get_bars("AAA", lookback_days=400, provider=var_es_mod._OfflineBarsProvider())["Close"].pct_change()
        rb = store.get_bars("BBB", lookback_days=400, provider=var_es_mod._OfflineBarsProvider())["Close"].pct_change()
        aligned = pd.concat({"AAA": ra, "BBB": rb}, axis=1, join="inner").dropna().iloc[-252:]
        port_r = 0.5 * aligned["AAA"] + 0.5 * aligned["BBB"]
        exp = var_es_from_returns(port_r, 0.95)
        assert port["var_return"] == pytest.approx(exp.var, rel=1e-12)
        assert port["es_return"] == pytest.approx(exp.es, rel=1e-12)
        assert port["var_dollars"] == pytest.approx(exp.var * 2000.0)
        assert port["var_return"] < 0 and port["es_return"] <= port["var_return"]

    def test_no_snapshot_is_unavailable(self):
        body = client.get("/risk/var-es").json()
        assert body["available"] is False
        assert "account snapshot" in body["reason"]
        assert body["portfolio"] is None and body["positions"] == []

    def test_no_position_measurable(self):
        store = _store()
        _seed_snapshot(store, {"NOBARS": (1, 10.0)})
        body = client.get("/risk/var-es").json()
        assert body["available"] is False
        assert body["portfolio"] is None
        assert body["unavailable"] == [
            {"symbol": "NOBARS", "market_value": 10.0, "reason": "no stored price bars"}
        ]

    def test_readonly_store_and_no_network(self, monkeypatch):
        store = _store()
        # Bars end 30 days ago: a top-up is due, which a write-mode store with
        # the default provider would fetch from the network.
        stale_end = pd.Timestamp(datetime.now(timezone.utc).date()) - pd.Timedelta(days=30)
        store._upsert_bars("AAA", _bars(400, seed=1, end=stale_end), source="test")
        _seed_snapshot(store, {"AAA": (10, 100.0)})

        import data.historical_store as hs
        import data.market_data as md

        def _boom(*a, **k):
            raise AssertionError("network provider resolved from GET /risk/var-es")

        monkeypatch.setattr(md, "get_provider", _boom)
        seen = []
        real_init = hs.HistoricalStore.__init__

        def _spy(self, *a, **k):
            seen.append(k.get("readonly"))
            real_init(self, *a, **k)

        monkeypatch.setattr(hs.HistoricalStore, "__init__", _spy)
        body = client.get("/risk/var-es").json()
        assert seen == [True]
        assert body["available"] is True
        assert body["positions"][0]["stale_last_bar_date"] == body["positions"][0]["window_end"]

    def test_ttl_cache_hit_and_expiry(self, monkeypatch):
        store = _store()
        store._upsert_bars("AAA", _bars(400, seed=1), source="test")
        _seed_snapshot(store, {"AAA": (10, 100.0)})
        calls = []
        real = var_es_mod._compute
        monkeypatch.setattr(var_es_mod, "_compute", lambda *a: calls.append(a) or real(*a))
        clock = [1000.0]
        monkeypatch.setattr(var_es_mod.time, "monotonic", lambda: clock[0])

        first = client.get("/risk/var-es").json()
        second = client.get("/risk/var-es").json()
        assert len(calls) == 1
        assert first["cached"] is False and second["cached"] is True
        assert second["portfolio"] == first["portfolio"]
        # Different params are a different key.
        client.get("/risk/var-es?confidence=0.99")
        assert len(calls) == 2
        clock[0] += var_es_mod.CACHE_TTL_SECONDS + 1
        third = client.get("/risk/var-es").json()
        assert len(calls) == 3 and third["cached"] is False

    def test_failure_is_not_cached_and_never_500(self, monkeypatch):
        def _raise(*a):
            raise RuntimeError("boom")

        monkeypatch.setattr(var_es_mod, "_compute", _raise)
        resp = client.get("/risk/var-es")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is False and "boom" in body["reason"]
        assert var_es_mod._cache == {}

    def test_unavailable_result_is_not_cached_so_a_new_snapshot_shows_at_once(self):
        """No snapshot yet -> unavailable; the daemon then stores one. The next
        request must measure it, not repeat the cached 'no snapshot' for 300 s."""
        first = client.get("/risk/var-es").json()
        assert first["available"] is False and "no stored" in first["reason"]
        assert var_es_mod._cache == {}
        store = _store()
        store._upsert_bars("AAA", _bars(400, seed=1), source="test")
        _seed_snapshot(store, {"AAA": (10, 100.0)})
        second = client.get("/risk/var-es").json()
        assert second["available"] is True and second["cached"] is False

    def test_snapshot_read_failure_is_reported_as_a_failure_not_cold_state(self, monkeypatch):
        """latest_account_snapshot used to swallow every error into None, so a
        locked or corrupt DB read as 'no stored Robinhood account snapshot'."""
        import data.historical_store as hs

        real = hs.HistoricalStore.latest_account_snapshot

        def _locked(self, *, raise_on_error=False):
            exc = RuntimeError("database is locked")
            if raise_on_error:
                raise exc
            return None

        monkeypatch.setattr(hs.HistoricalStore, "latest_account_snapshot", _locked)
        body = client.get("/risk/var-es").json()
        assert body["available"] is False
        assert "read failed" in body["reason"] and "database is locked" in body["reason"]
        assert "no stored" not in body["reason"]
        assert real is not None

    def test_route_survives_helper_crash(self, monkeypatch):
        monkeypatch.setattr(var_es_mod, "var_es_view", mock.Mock(side_effect=RuntimeError("x")))
        resp = client.get("/risk/var-es")
        assert resp.status_code == 200
        assert resp.json()["available"] is False

    @pytest.mark.parametrize("qs", [
        "confidence=0.5", "confidence=1.0", "confidence=0.9995", "confidence=abc",
        "lookback=59", "lookback=1261", "lookback=x",
    ])
    def test_bad_params_422(self, qs):
        assert client.get(f"/risk/var-es?{qs}").status_code == 422

    def test_read_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            assert client.get("/risk/var-es").status_code == 401
            assert client.get("/risk/var-es", headers={"Authorization": "Bearer WRONG"}).status_code == 401
            ok = client.get("/risk/var-es", headers={"Authorization": "Bearer read-tok"})
        assert ok.status_code == 200


class TestMcpParity:
    def test_route_matches_mcp_tool_on_same_series(self, monkeypatch):
        """The MCP tool and the route call the same math: on the same bars
        (the MCP tool's 95 %, all returns) they report the same VaR/ES."""
        from investyo_mcp_server import get_var_es_metrics

        bars = _bars(300, seed=7)

        def _get_bars(self, symbol, lookback_days=504, *, provider=None):
            return bars.copy()

        _seed_snapshot(_store(), {"AAPL": (3, 150.0)})
        monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", _get_bars)

        text = get_var_es_metrics("AAPL")
        payload = json.loads(re.search(r"```json\n(.*)\n```", text, re.S).group(1))
        mcp_var = payload["metrics"][0]["value"]
        mcp_es = payload["metrics"][1]["value"]

        body = client.get("/risk/var-es?confidence=0.95&lookback=299").json()
        pos = body["positions"][0]
        assert pos["sample_size"] == payload["sample_size"] == 299
        assert pos["var_return"] == mcp_var
        assert pos["es_return"] == mcp_es
        # One position at weight 1.0: the portfolio is the position.
        assert body["portfolio"]["var_return"] == mcp_var
        assert body["portfolio"]["es_return"] == mcp_es
