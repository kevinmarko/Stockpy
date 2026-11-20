"""tests/test_pit_audit_as_of_mode.py

The point-in-time audit's ``as_of`` mode checks the fundamentals row that was
current on the decision date (newest row cached on or before it) instead of
the newest row. Covers:

* ``HistoricalStore.read_fundamentals_row_as_of`` (boundary, ordering, empty,
  case, timestamp-format rows);
* ``validation.pit_fundamentals.audit_from_historical_store(as_of=True)``:
  the motivating case (newest row FAILs a past date, the row current then
  PASSes), no row yet, a row whose report is dated after its own cache day,
  undated rows, a DB error, and a lookahead perturbation (rows cached after
  the decision date never change the result);
* ``latest`` (the default) is unchanged;
* ``pilots.pit_validation.pit_audit(mode=...)`` and
  ``GET /validation/pit-audit?mode=`` (422 on a bad mode, never 500), matching
  the MCP tool ``run_pit_audit``.
"""
from __future__ import annotations

import json
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from data.historical_store import HistoricalStore
from validation.pit_fundamentals import audit_from_historical_store


def _insert(store, symbol, as_of, report_date=None, raw=None, source="t"):
    with store.engine.begin() as conn:
        conn.execute(text(
            "INSERT OR REPLACE INTO fundamentals_history "
            "(symbol, as_of, raw_json, report_date, source, fetched_at) "
            "VALUES (:s, :a, :r, :d, :src, :f)"
        ), {"s": symbol, "a": as_of, "r": json.dumps(raw or {}), "d": report_date,
            "src": source, "f": f"{as_of[:10]}T21:00:00+00:00"})


@pytest.fixture
def store(tmp_path):
    s = HistoricalStore(db_path=str(tmp_path / "pit.db"))
    # Daily snapshots of AAPL: each day's cache carries the latest quarter
    # reported by then.
    _insert(s, "AAPL", "2025-07-15", "2025-03-31")
    _insert(s, "AAPL", "2025-08-15", "2025-06-30")
    _insert(s, "AAPL", "2025-11-14", "2025-09-30")
    return s


class TestReadFundamentalsRowAsOf:
    def test_picks_newest_row_on_or_before_the_date(self, store):
        assert store.read_fundamentals_row_as_of("AAPL", "2025-09-01")[:2] == ("2025-08-15", "2025-06-30")

    def test_same_day_row_counts(self, store):
        assert store.read_fundamentals_row_as_of("AAPL", "2025-08-15")[0] == "2025-08-15"

    def test_before_the_first_row_is_none(self, store):
        assert store.read_fundamentals_row_as_of("AAPL", "2025-07-14") is None

    def test_unknown_symbol_is_none_and_symbol_is_case_insensitive(self, store):
        assert store.read_fundamentals_row_as_of("ZZZZ", "2026-01-01") is None
        assert store.read_fundamentals_row_as_of("aapl", "2026-01-01")[0] == "2025-11-14"

    def test_timestamp_format_as_of_is_judged_by_its_day(self, store):
        _insert(store, "TS", "2025-08-15T20:00:00+00:00", "2025-06-30")
        assert store.read_fundamentals_row_as_of("TS", "2025-08-15")[0].startswith("2025-08-15")
        assert store.read_fundamentals_row_as_of("TS", "2025-08-14") is None

    def test_db_error_propagates(self, store, monkeypatch):
        def _boom():
            raise RuntimeError("db locked")
        monkeypatch.setattr(store, "_get_conn", _boom)
        with pytest.raises(RuntimeError):
            store.read_fundamentals_row_as_of("AAPL", "2025-09-01")


class TestAsOfAudit:
    def test_motivating_case_latest_fails_as_of_passes(self, store):
        """The newest row (cached 2025-11-14, report 2025-09-30) FAILs a
        2025-09-01 decision; the row the platform held that day (cached
        2025-08-15, report 2025-06-30) PASSes."""
        latest = audit_from_historical_store(store, "AAPL", "2025-09-01")
        as_of = audit_from_historical_store(store, "AAPL", "2025-09-01", as_of=True)
        assert (latest.verdict, latest.report_date, latest.row_as_of) == ("FAIL", "2025-09-30", "2025-11-14")
        assert (as_of.verdict, as_of.report_date, as_of.row_as_of) == ("PASS", "2025-06-30", "2025-08-15")

    def test_no_row_cached_yet_is_unverifiable(self, store):
        r = audit_from_historical_store(store, "AAPL", "2025-01-02", as_of=True)
        assert r.verdict == "UNVERIFIABLE" and r.row_as_of is None
        assert "cached on or before 2025-01-02" in r.reason

    def test_row_with_a_report_dated_after_its_own_cache_day_fails(self, store):
        """A genuine data problem: a row held on the decision date already
        carried a report dated later."""
        _insert(store, "BAD", "2025-08-15", "2025-09-30")
        r = audit_from_historical_store(store, "BAD", "2025-08-20", as_of=True)
        assert r.verdict == "FAIL" and r.row_as_of == "2025-08-15"

    def test_edgar_row_passes(self, store):
        store.upsert_fundamentals_pit("EDGR", {"pe_ratio": 20.0}, {}, report_date="2025-05-01", source="edgar")
        r = audit_from_historical_store(store, "EDGR", "2025-06-01", as_of=True)
        assert (r.verdict, r.row_as_of, r.report_date) == ("PASS", "2025-05-01", "2025-05-01")

    def test_undated_row_falls_back_to_raw_json(self, store):
        _insert(store, "RAW", "2025-08-15", None, raw={"mostRecentQuarter": "2025-06-30"})
        r = audit_from_historical_store(store, "RAW", "2025-08-20", as_of=True)
        assert r.verdict == "PASS" and r.report_date_source_key == "mostRecentQuarter"

    def test_undated_row_without_any_date_is_unverifiable(self, store):
        _insert(store, "NONE", "2025-08-15", None, raw={"trailingPE": 20})
        r = audit_from_historical_store(store, "NONE", "2025-08-20", as_of=True)
        assert r.verdict == "UNVERIFIABLE" and r.row_as_of == "2025-08-15"

    def test_db_error_is_unverifiable_with_error(self, store, monkeypatch):
        def _boom(*a, **k):
            raise RuntimeError("db locked")
        monkeypatch.setattr(store, "read_fundamentals_row_as_of", _boom)
        r = audit_from_historical_store(store, "AAPL", "2025-09-01", as_of=True)
        assert r.verdict == "UNVERIFIABLE" and r.error == "db locked"

    def test_bad_decision_date_fails_closed_with_error(self, store):
        r = audit_from_historical_store(store, "AAPL", "not-a-date", as_of=True)
        assert r.verdict == "FAIL" and r.error

    def test_rows_cached_after_the_decision_never_change_the_result(self, store):
        """Lookahead perturbation: mutate and add rows dated after the
        decision; the as_of result must be identical."""
        before = audit_from_historical_store(store, "AAPL", "2025-09-01", as_of=True)
        _insert(store, "AAPL", "2025-11-14", "2030-01-01")  # rewrite a future row
        _insert(store, "AAPL", "2025-09-02", "2099-12-31")  # add one the next day
        after = audit_from_historical_store(store, "AAPL", "2025-09-01", as_of=True)
        assert after == before

    def test_latest_mode_is_unchanged_apart_from_row_as_of(self, store):
        r = audit_from_historical_store(store, "AAPL", "2026-01-01")
        assert (r.verdict, r.report_date, r.report_date_source_key) == ("PASS", "2025-09-30", "report_date")
        assert r.row_as_of == "2025-11-14"


# ---------------------------------------------------------------------------
# Read helper, route and MCP tool
# ---------------------------------------------------------------------------


@pytest.fixture
def seeded_default_store():
    """The per-test DB the root conftest points bare HistoricalStore() at."""
    s = HistoricalStore()
    _insert(s, "AAPL", "2025-08-15", "2025-06-30")
    _insert(s, "AAPL", "2025-11-14", "2025-09-30")
    return s


@pytest.fixture
def api_client():
    import api.pilots_api as pilots_api
    from settings import settings
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        yield TestClient(pilots_api.app, client=("127.0.0.1", 54123))


class TestPitAuditModeEndpoint:
    def test_helper_as_of(self, seeded_default_store):
        from pilots import pit_validation
        out = pit_validation.pit_audit("AAPL", "2025-09-01", mode="as_of")
        assert (out["mode"], out["verdict"], out["row_as_of"]) == ("as_of", "PASS", "2025-08-15")
        assert out["source"] == "fundamentals_history row current on the decision date (offline)"

    def test_helper_default_is_latest(self, seeded_default_store):
        from pilots import pit_validation
        out = pit_validation.pit_audit("AAPL", "2025-09-01")
        assert (out["mode"], out["verdict"], out["row_as_of"]) == ("latest", "FAIL", "2025-11-14")
        assert out["source"] == "newest cached fundamentals_history row (offline)"

    def test_helper_unknown_mode_is_unverifiable(self, seeded_default_store):
        from pilots import pit_validation
        out = pit_validation.pit_audit("AAPL", "2025-09-01", mode="weekly")
        assert out["verdict"] == "UNVERIFIABLE" and out["error"]

    def test_route_as_of_and_default(self, seeded_default_store, api_client):
        r = api_client.get("/validation/pit-audit", params={"symbol": "aapl", "date": "2025-09-01", "mode": "as_of"})
        assert r.status_code == 200
        body = r.json()
        assert (body["mode"], body["verdict"], body["row_as_of"]) == ("as_of", "PASS", "2025-08-15")
        d = api_client.get("/validation/pit-audit", params={"symbol": "AAPL", "date": "2025-09-01"}).json()
        assert (d["mode"], d["verdict"]) == ("latest", "FAIL")

    def test_route_bad_mode_is_422(self, api_client):
        r = api_client.get("/validation/pit-audit", params={"symbol": "AAPL", "date": "2025-09-01", "mode": "weekly"})
        assert r.status_code == 422
        assert r.json()["detail"]["error"] == "invalid_mode"

    def test_route_never_500(self, api_client, monkeypatch):
        from pilots import pit_validation

        def _boom(*a, **k):
            raise RuntimeError("x")
        monkeypatch.setattr(pit_validation, "pit_audit", _boom)
        r = api_client.get("/validation/pit-audit", params={"symbol": "AAPL", "date": "2025-09-01", "mode": "as_of"})
        assert r.status_code == 200
        body = r.json()
        assert (body["verdict"], body["mode"], body["row_as_of"]) == ("UNVERIFIABLE", "as_of", None)

    def test_route_matches_mcp_tool_in_as_of_mode(self, seeded_default_store, api_client):
        import investyo_mcp_server as srv
        body = api_client.get(
            "/validation/pit-audit", params={"symbol": "AAPL", "date": "2025-09-01", "mode": "as_of"}).json()
        md = srv.run_pit_audit("AAPL", "2025-09-01", mode="as_of")
        assert f"**Verdict**: {body['verdict']}" in md
        assert f"**Row checked (cached on)**: {body['row_as_of']}" in md
        assert f"**Report Date**: {body['report_date']}" in md
