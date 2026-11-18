"""Tests for GET /validation/pit-coverage and GET /validation/pit-audit
(pilots/pit_validation.py).

Seeded on the per-test temp DB the root conftest points bare
``HistoricalStore()`` at; the routes open the same file read-only. They must
match what the MCP tools ``get_pit_coverage_report`` / ``run_pit_audit``
compute, report an unreadable table as unavailable (never "0 rows"), and
never 500.
"""
from __future__ import annotations

from unittest import mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

import api.pilots_api as pilots_api
from pilots import pit_validation
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))


@pytest.fixture(autouse=True)
def _no_read_token():
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        yield


def _store():
    from data.historical_store import HistoricalStore

    return HistoricalStore()


def _seed(store) -> None:
    store.upsert_fundamentals_pit("AAPL", {"pe_ratio": 30.0}, {}, report_date="2024-01-31", source="t")
    store.upsert_fundamentals_pit("AAPL", {"pe_ratio": 31.0}, {}, report_date="2024-04-30", source="t")
    store.upsert_fundamentals_pit("MSFT", {"pe_ratio": 35.0}, {}, report_date="2024-03-31", source="t")
    # One row with no report_date: counted as undated, never in the GROUP BY.
    with store.engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO fundamentals_history (symbol, as_of, raw_json, source, fetched_at) "
            "VALUES ('NODATE', '2024-05-01', '{}', 't', '2024-05-01T00:00:00+00:00')"
        ))


class TestPitCoverage:
    def test_happy_path(self):
        _seed(_store())
        resp = client.get("/validation/pit-coverage")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True and body["reason"] is None
        assert body["n_symbols"] == 2
        assert body["rows_with_report_date"] == 3
        assert body["rows_without_report_date"] == 1
        assert body["rows"] == [
            {"symbol": "AAPL", "pit_rows": 2, "earliest_report_date": "2024-01-31",
             "latest_report_date": "2024-04-30"},
            {"symbol": "MSFT", "pit_rows": 1, "earliest_report_date": "2024-03-31",
             "latest_report_date": "2024-03-31"},
        ]

    def test_matches_mcp_tool(self):
        import json
        import re

        from investyo_mcp_server import get_pit_coverage_report

        _seed(_store())
        mcp_rows = json.loads(
            re.search(r"```json\n(.*)\n```", get_pit_coverage_report(), re.S).group(1)
        )["rows"]
        body = client.get("/validation/pit-coverage").json()
        assert sorted(mcp_rows, key=lambda r: r["symbol"]) == body["rows"]

    def test_empty_table_is_a_real_reading(self):
        _store()  # creates the schema, no rows
        body = client.get("/validation/pit-coverage").json()
        assert body["available"] is True
        assert body["rows"] == [] and body["n_symbols"] == 0
        assert body["rows_with_report_date"] == 0
        assert "report_date" in body["reason"]

    def test_unreadable_table_is_unavailable_not_zero(self, tmp_path):
        import sqlite3

        db = tmp_path / "empty.db"
        sqlite3.connect(db).close()  # exists, no fundamentals_history table
        body = pit_validation.pit_coverage(db_path=str(db))
        assert body["available"] is False
        assert "fundamentals_history unreadable" in body["reason"]
        assert body["n_symbols"] is None and body["rows_with_report_date"] is None

    def test_uses_readonly_store(self, monkeypatch):
        _seed(_store())
        import data.historical_store as hs

        seen = []
        real_init = hs.HistoricalStore.__init__

        def _spy(self, *a, **k):
            seen.append(k.get("readonly"))
            real_init(self, *a, **k)

        monkeypatch.setattr(hs.HistoricalStore, "__init__", _spy)
        client.get("/validation/pit-coverage")
        assert seen == [True]

    def test_never_500(self, monkeypatch):
        monkeypatch.setattr(pit_validation, "pit_coverage", mock.Mock(side_effect=RuntimeError("x")))
        resp = client.get("/validation/pit-coverage")
        assert resp.status_code == 200
        assert resp.json()["available"] is False

    def test_read_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            assert client.get("/validation/pit-coverage").status_code == 401
            ok = client.get("/validation/pit-coverage", headers={"Authorization": "Bearer read-tok"})
        assert ok.status_code == 200


class TestPitAudit:
    def test_pass(self):
        _seed(_store())
        body = client.get("/validation/pit-audit?symbol=aapl&date=2024-06-01").json()
        assert body["symbol"] == "AAPL"
        assert body["decision_date"] == "2024-06-01"
        assert body["verdict"] == "PASS" and body["passed"] is True
        assert body["report_date"] == "2024-04-30"

    def test_fail_on_lookahead(self):
        _seed(_store())
        body = client.get("/validation/pit-audit?symbol=AAPL&date=2024-02-15").json()
        assert body["verdict"] == "FAIL" and body["passed"] is False
        assert "look-ahead" in body["reason"]

    def test_unknown_symbol_is_unverifiable(self):
        _store()
        body = client.get("/validation/pit-audit?symbol=ZZZZ&date=2024-06-01").json()
        assert body["verdict"] == "UNVERIFIABLE" and body["passed"] is False
        assert body["report_date"] is None

    def test_matches_mcp_tool(self):
        from investyo_mcp_server import run_pit_audit

        _seed(_store())
        text_out = run_pit_audit("MSFT", "2024-02-01")
        body = client.get("/validation/pit-audit?symbol=MSFT&date=2024-02-01").json()
        assert f"**Verdict**: {body['verdict']}" in text_out
        assert f"**Report Date**: {body['report_date']}" in text_out

    @pytest.mark.parametrize("qs", [
        "symbol=AAPL",                       # missing date
        "date=2024-01-01",                   # missing symbol
        "symbol=AAPL&date=2024-13-01",
        "symbol=AAPL&date=2024-1-01x",
        "symbol=AAPL&date=01/02/2024",
        "symbol=1ABC&date=2024-01-01",
        "symbol=AA%20PL&date=2024-01-01",
        "symbol=TOOLONGTICKER&date=2024-01-01",
        "symbol=;drop&date=2024-01-01",
    ])
    def test_bad_params_422(self, qs):
        assert client.get(f"/validation/pit-audit?{qs}").status_code == 422

    def test_helper_failure_is_unverifiable(self, monkeypatch):
        import validation.pit_fundamentals as pf

        monkeypatch.setattr(pf, "audit_from_historical_store", mock.Mock(side_effect=RuntimeError("db")))
        body = client.get("/validation/pit-audit?symbol=AAPL&date=2024-06-01").json()
        assert body["verdict"] == "UNVERIFIABLE" and body["error"] == "db"

    def test_errored_fail_is_unverifiable_not_lookahead(self, monkeypatch):
        """validation.pit_fundamentals fails closed with verdict FAIL when the
        audit itself errors; the display route must not show that as a
        detected look-ahead."""
        import validation.pit_fundamentals as pf

        crashed = pf.PITAuditResult(
            symbol="AAPL", decision_date="2024-06-01", verdict="FAIL",
            fields_checked=[], reason="Audit raised an unexpected exception: bad row",
            error="bad row",
        )
        monkeypatch.setattr(pf, "audit_from_historical_store", mock.Mock(return_value=crashed))
        body = client.get("/validation/pit-audit?symbol=AAPL&date=2024-06-01").json()
        assert body["verdict"] == "UNVERIFIABLE" and body["passed"] is False
        assert body["error"] == "bad row"

    def test_real_lookahead_fail_without_error_stays_fail(self):
        _seed(_store())
        body = client.get("/validation/pit-audit?symbol=AAPL&date=2024-02-15").json()
        assert body["verdict"] == "FAIL" and body["error"] is None

    def test_never_500(self, monkeypatch):
        monkeypatch.setattr(pit_validation, "pit_audit", mock.Mock(side_effect=RuntimeError("x")))
        resp = client.get("/validation/pit-audit?symbol=AAPL&date=2024-06-01")
        assert resp.status_code == 200
        assert resp.json()["verdict"] == "UNVERIFIABLE"

    def test_read_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            assert client.get("/validation/pit-audit?symbol=AAPL&date=2024-06-01").status_code == 401
