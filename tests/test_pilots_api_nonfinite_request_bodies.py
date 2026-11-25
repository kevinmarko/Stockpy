"""Regression: Pilots API request bodies reject NaN / Infinity with a 422
before anything is written (docs/known_issues/pilots_api_nonfinite_request_bodies_2026_11.md).

Starlette's ``json.loads`` accepts the bare ``NaN`` / ``Infinity`` tokens and a
pydantic ``float`` (even with ``gt=0``) accepts ``inf``; ``NaN`` passes a plain
``Optional[float]``. A NaN decision ``conviction`` was persisted to the decision
journal and then every ``GET /decisions`` 500'd rendering it; ``cash=Infinity``
wiped the paper account and re-seeded it with infinite cash.
"""

from __future__ import annotations

from unittest import mock

import pytest
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123), raise_server_exceptions=False)
_TOK = "cmd-tok"
_H = {"Authorization": f"Bearer {_TOK}", "Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def _tokens(monkeypatch):
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", _TOK)
    monkeypatch.setattr(settings, "PAPER_BROKER_WRITES_ENABLED", True)
    yield


def test_nan_decision_conviction_rejected_and_journal_still_readable():
    resp = client.post(
        "/decisions",
        content='{"symbol":"AAPL","action_taken":"acted","conviction":NaN}',
        headers=_H,
    )
    assert resp.status_code == 422, resp.text
    assert client.get("/decisions", headers=_H).status_code == 200


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_paper_reset_cash_rejected_before_wipe(token):
    with mock.patch("data.paper_account_store.PaperAccountStore") as store:
        resp = client.post("/pilots/paper-broker/reset", content=f'{{"cash":{token}}}', headers=_H)
    assert resp.status_code == 422, resp.text
    store.return_value.reset_account.assert_not_called()


@pytest.mark.parametrize(
    "field", ["quantity", "dollar_amount", "limit_price"],
)
def test_nonfinite_paper_order_fields_rejected(field):
    with mock.patch("pilots.paper_broker.execute_equity_order") as ex:
        resp = client.post(
            "/pilots/paper-broker/order",
            content=f'{{"symbol":"AAPL","side":"buy","{field}":Infinity}}',
            headers=_H,
        )
    assert resp.status_code == 422, resp.text
    ex.assert_not_called()


def test_infinite_simulation_allocation_rejected():
    resp = client.post("/pilots/any/simulate", content='{"allocation_amount":Infinity}', headers=_H)
    assert resp.status_code == 422, resp.text


def test_finite_decision_still_accepted():
    resp = client.post(
        "/decisions",
        content='{"symbol":"AAPL","action_taken":"acted","conviction":0.7}',
        headers=_H,
    )
    assert resp.status_code == 200, resp.text


def test_validation_error_with_nonfinite_input_is_422_not_500():
    """The shared 422 handler must render an echoed NaN input (FastAPI's default
    handler raised ValueError serializing it)."""
    resp = client.post("/pilots/paper-broker/reset", content='{"cash":NaN}', headers=_H)
    assert resp.status_code == 422
    assert "nan" in resp.text
