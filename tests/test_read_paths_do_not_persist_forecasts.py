"""sw080: ad-hoc read paths must call advisory.evaluate(persist_forecast=False)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pandas as pd
from fastapi.testclient import TestClient

import engine.advisory
from api import metrics_api
from settings import settings


from tests.test_metrics_api import _FakeProvider, _quote, _synthetic_bars as _bars  # noqa: E402


def test_metrics_symbol_signals_does_not_persist_forecast(monkeypatch):
    calls = []

    def fake_eval(**kw):
        calls.append(kw)
        return SimpleNamespace(action="HOLD", conviction=0.1)

    monkeypatch.setattr(engine.advisory, "evaluate", fake_eval)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=_quote()))
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda s, lb: _bars())
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        TestClient(metrics_api.app, client=("127.0.0.1", 54123)).get("/metrics/signals/AAPL")
    assert calls and calls[0].get("persist_forecast") is False


def test_llm_commentary_does_not_persist_forecast(monkeypatch):
    from engine import llm_commentary

    calls = []

    def fake_eval(**kw):
        calls.append(kw)
        raise RuntimeError("stop after capture")

    monkeypatch.setattr(engine.advisory, "evaluate", fake_eval)
    monkeypatch.setattr("data.market_data.get_provider", lambda: object())
    monkeypatch.setattr(
        "data.robinhood_portfolio.fetch_account_snapshot",
        lambda: (_ for _ in ()).throw(RuntimeError("no rh")),
    )
    assert llm_commentary.main(["AAPL"]) == 3
    assert calls and calls[0].get("persist_forecast") is False
