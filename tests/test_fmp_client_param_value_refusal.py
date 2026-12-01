"""FMP "Premium Query Parameter" refusals skip one VALUE, never the endpoint.

Measured live on 2026-11-20 against the operator's account:
``historical-price-eod/dividend-adjusted?symbol=^VIX`` answered HTTP 402
"Premium Query Parameter: 'Special Endpoint : This value set for 'symbol' is
not available under your current subscription ..." while the same endpoint
served SPY and AAPL with HTTP 200. The client used to latch the whole endpoint
on that 402, so in one process every later stock's bars silently fell through
to the fallback provider until a restart. A whole-endpoint refusal reads
"Restricted Endpoint" instead (``batch-quote`` on the same account) and must
still latch.
"""
from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock, patch

import pytest

from data import fmp_client
from data.fmp_client import (
    FMPUnavailable,
    _fmp_get,
    historical_eod,
    is_endpoint_out_of_plan,
    reset_fmp_rate_limiter,
)
from settings import settings

BARS = "historical-price-eod/dividend-adjusted"
# Verbatim body FMP returned for ^VIX (2026-11-20), truncated where it was.
VIX_BODY = (
    "Premium Query Parameter: 'Special Endpoint : This value set for 'symbol' "
    "is not available under your current subscription please visit our "
    "subscription page to upgrade your plan at https://financialmodelingprep.com/"
)
RESTRICTED_BODY = (
    "Restricted Endpoint: This endpoint is not available under your current "
    "subscription please visit our subscription page to upgrade your plan at "
    "https://financialmodelingprep.com/"
)


def _resp(status: int, *, text: str = "", payload=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    resp.text = text
    if payload is None and status != 200:
        resp.json.side_effect = ValueError("Expecting value")
    else:
        resp.json.return_value = payload if payload is not None else [
            {"symbol": "SPY", "date": "2026-11-19", "adjClose": 715.87}
        ]
    return resp


@pytest.fixture
def fmp(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key-abc123")
    monkeypatch.setattr(settings, "FMP_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 5)
    skips = tmp_path / "fmp_plan_skips.json"
    monkeypatch.setattr(fmp_client, "_fmp_plan_skips_path_override", skips)
    reset_fmp_rate_limiter()
    yield skips
    reset_fmp_rate_limiter()


def _get(resp):
    return patch("data.fmp_client.requests.get", return_value=resp)


class TestSymbolValueRefusal:
    def test_vix_402_does_not_latch_the_bars_endpoint(self, fmp):
        with _get(_resp(402, text=VIX_BODY)) as get:
            with pytest.raises(FMPUnavailable, match="endpoint stays live"):
                _fmp_get(BARS, {"symbol": "^VIX", "from": "2026-11-01", "to": "2026-11-20"})
        assert get.call_count == 1
        assert not is_endpoint_out_of_plan(BARS)

        # The next stock goes out to the network and gets its data.
        with _get(_resp(200)) as get:
            rows = _fmp_get(BARS, {"symbol": "SPY", "from": "2026-11-01", "to": "2026-11-20"})
        assert get.call_count == 1
        assert rows[0]["symbol"] == "SPY"

    def test_the_refused_value_itself_is_skipped_with_zero_network(self, fmp):
        with _get(_resp(402, text=VIX_BODY)):
            with pytest.raises(FMPUnavailable):
                _fmp_get(BARS, {"symbol": "^VIX", "from": "2026-11-01"})
        # A later window for the same symbol costs nothing.
        with _get(_resp(200)) as get:
            with pytest.raises(FMPUnavailable, match=r"\^VIX.*that value only"):
                _fmp_get(BARS, {"symbol": "^VIX", "from": "2026-10-01"})
        assert get.call_count == 0

    def test_through_the_public_bars_function(self, fmp):
        """The path CompositeProvider takes: ^VIX first, then SPY."""
        with _get(_resp(402, text=VIX_BODY)):
            with pytest.raises(FMPUnavailable):
                historical_eod("^VIX", variant="dividend-adjusted",
                               from_date="2026-11-01", to_date="2026-11-20")
        with _get(_resp(200)) as get:
            rows = historical_eod("SPY", variant="dividend-adjusted",
                                  from_date="2026-11-01", to_date="2026-11-20")
        assert get.call_count == 1 and rows

    def test_403_with_the_value_wording_is_treated_the_same(self, fmp):
        with _get(_resp(403, text=VIX_BODY)):
            with pytest.raises(FMPUnavailable, match="HTTP 403"):
                _fmp_get(BARS, {"symbol": "^VIX"})
        assert not is_endpoint_out_of_plan(BARS)

    def test_200_entitlement_body_with_the_value_wording(self, fmp):
        """FMP also answers refusals as 200 + a small JSON error body."""
        with _get(_resp(200, payload={"Error Message": VIX_BODY})):
            with pytest.raises(FMPUnavailable, match="200 entitlement body"):
                _fmp_get("news/stock", {"symbols": "^VIX", "limit": 5})
        assert not is_endpoint_out_of_plan("news/stock")
        with _get(_resp(200, payload=[{"symbol": "AAPL", "title": "t"}])) as get:
            _fmp_get("news/stock", {"symbols": "AAPL", "limit": 5})
        assert get.call_count == 1

    def test_old_from_date_on_news_does_not_latch_news(self, fmp):
        """Measured 2026-11-20: news/stock?from=2024-01-01 → 402 "value set for
        'from'" while recent news on the same endpoint is 200. That one
        history request used to switch company news off for the process."""
        body = VIX_BODY.replace("'symbol'", "'from'")
        with _get(_resp(402, text=body)):
            with pytest.raises(FMPUnavailable, match="from value"):
                _fmp_get("news/stock", {"symbols": "AAPL", "from": "2024-01-01", "limit": 50})
        assert not is_endpoint_out_of_plan("news/stock")
        assert "news/stock?from=2024-01-01" in fmp_client._fmp_dead_param_values
        with _get(_resp(200, payload=[{"symbol": "AAPL", "title": "t"}])) as get:
            _fmp_get("news/stock", {"symbols": "AAPL", "from": "2026-11-13", "limit": 50})
        assert get.call_count == 1

    def test_value_refusal_is_not_written_to_the_plan_skips_file(self, fmp):
        """Entries in fmp_plan_skips.json mean "endpoint out of plan"
        (observability/data_health.py reads them that way)."""
        with _get(_resp(402, text=VIX_BODY)):
            with pytest.raises(FMPUnavailable):
                _fmp_get(BARS, {"symbol": "^VIX"})
        assert not fmp.exists() or BARS not in json.loads(fmp.read_text()).get("endpoints", {})

    def test_logged_at_info_once_per_value_not_error(self, fmp, caplog):
        caplog.set_level(logging.INFO, logger="data.fmp_client")
        with _get(_resp(402, text=VIX_BODY)):
            with pytest.raises(FMPUnavailable):
                _fmp_get(BARS, {"symbol": "^VIX"})
        mine = [r for r in caplog.records if r.name == "data.fmp_client" and "^VIX" in r.getMessage()]
        assert len(mine) == 1 and mine[0].levelno == logging.INFO
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_value_wording_naming_a_param_the_request_lacks(self, fmp):
        """Still a value refusal (no endpoint latch), but nothing to key on, so
        the next identical request is asked again rather than guessed dead."""
        with _get(_resp(402, text=VIX_BODY.replace("'symbol'", "'exchange'"))):
            with pytest.raises(FMPUnavailable):
                _fmp_get(BARS, {"symbol": "SPY"})
        assert not is_endpoint_out_of_plan(BARS)
        with _get(_resp(200)) as get:
            _fmp_get(BARS, {"symbol": "SPY"})
        assert get.call_count == 1

    def test_reset_clears_value_skips(self, fmp):
        with _get(_resp(402, text=VIX_BODY)):
            with pytest.raises(FMPUnavailable):
                _fmp_get(BARS, {"symbol": "^VIX"})
        reset_fmp_rate_limiter()
        with _get(_resp(200)) as get:
            _fmp_get(BARS, {"symbol": "^VIX"})
        assert get.call_count == 1


class TestEndpointRefusalUnchanged:
    def test_restricted_endpoint_402_still_latches_the_endpoint(self, fmp):
        with _get(_resp(402, text=RESTRICTED_BODY)):
            with pytest.raises(FMPUnavailable, match="HTTP 402"):
                _fmp_get("batch-aftermarket-quote", {"symbols": "SPY,AAPL"})
        assert is_endpoint_out_of_plan("batch-aftermarket-quote")
        with _get(_resp(200)) as get:
            with pytest.raises(FMPUnavailable, match="out of plan"):
                _fmp_get("batch-aftermarket-quote", {"symbols": "MSFT"})
        assert get.call_count == 0
        assert "batch-aftermarket-quote" in json.loads(fmp.read_text())["endpoints"]

    def test_bare_403_still_latches_the_endpoint(self, fmp):
        with _get(_resp(403, text="Forbidden")):
            with pytest.raises(FMPUnavailable):
                _fmp_get("form-13f", {"cik": "1"})
        assert is_endpoint_out_of_plan("form-13f")
