"""
tests/test_pilots_cycle_steps.py
================================
``pilots/cycle_steps.py::last_cycle`` (reader) and ``GET /pipeline/last-cycle``
(contract C-1): missing / corrupt record → ``available: false`` + the contract
reason; an older snapshot or a missing dead-letter file → ``null`` + a reason
(never ``0``); the route is fail-open read tier, 401 on a wrong token and never
a 500. Every file is under ``tmp_path`` (``settings.OUTPUT_DIR`` is patched).
"""
from __future__ import annotations

import json
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import api.pilots_api as pilots_api
from pilots import cycle_steps
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))

_RECORD = {
    "cycle_started_at": "2026-11-26T19:01:00+00:00",
    "cycle_finished_at": "2026-11-26T19:05:12+00:00",
    "outcome": "timed_out",
    "data_is_synthetic": False,
    "total_seconds": 252.1,
    "steps": [
        {"index": 1, "name": "execution", "step_class": "BrokerExecutionStep",
         "status": "timed_out", "duration_seconds": 120.0, "error": "TimeoutError: "},
        {"index": 0, "name": "data", "step_class": "AsyncDataFetchStep",
         "status": "ran", "duration_seconds": 108.2, "error": None},
        {"index": 2, "name": "execution", "step_class": "RuleShadowStep",
         "status": "not_reached", "duration_seconds": None, "error": None},
    ],
}

_SNAPSHOT = {
    "timestamp": "2026-11-26T18:30:00+00:00",
    "paper_corporate_actions": {"session_date": "2026-11-26", "splits_applied": 0,
                                "attention": None},
    "paper_stuck_exits": [{"symbol": "XYZ", "last_quote_age_seconds": float("nan")}],
    "paper_partial_exits": [],
}


def _write(path, payload) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def out_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    return tmp_path


class TestReader:
    def test_missing_everything(self, out_dir):
        data = cycle_steps.last_cycle()
        assert data["available"] is False
        assert data["reason"] == cycle_steps.UNAVAILABLE_REASON
        assert data["steps"] == []
        assert data["outcome"] is None and data["total_seconds"] is None
        ex = data["extras"]
        assert ex["dead_letter_count"] is None
        assert ex["dead_letter_reason"] == "dead_letter.json not found"
        assert ex["snapshot_timestamp"] is None
        assert ex["snapshot_reason"] == "state_snapshot.json not found"
        for key in ("paper_corporate_actions", "paper_stuck_exits", "paper_partial_exits"):
            assert ex[key] is None

    def test_file_age_seconds(self, out_dir):
        import os
        import time

        assert cycle_steps.last_cycle()["file_age_seconds"] is None  # no record: unknown
        path = out_dir / "cycle_steps.json"
        _write(path, {"outcome": "succeeded", "steps": [], "data_is_synthetic": False})
        old = time.time() - 7200
        os.utime(path, (old, old))
        age = cycle_steps.last_cycle()["file_age_seconds"]
        assert age is not None and 7190 <= age <= 7300

    def test_corrupt_record(self, out_dir):
        (out_dir / "cycle_steps.json").write_text("{not json", encoding="utf-8")
        data = cycle_steps.last_cycle()
        assert data["available"] is False
        assert data["reason"] == cycle_steps.UNAVAILABLE_REASON

    @pytest.mark.parametrize("payload", [[], {"steps": "x"}, {"outcome": "succeeded"}])
    def test_wrong_shape_record(self, out_dir, payload):
        _write(out_dir / "cycle_steps.json", payload)
        assert cycle_steps.last_cycle()["available"] is False

    def test_full_record(self, out_dir):
        _write(out_dir / "cycle_steps.json", _RECORD)
        _write(out_dir / "state_snapshot.json", _SNAPSHOT)
        _write(out_dir / "dead_letter.json", {"generated_at": "x", "entries": [{"symbol": "A"}] * 3})
        data = cycle_steps.last_cycle()
        assert data["available"] is True and data["reason"] is None
        assert data["outcome"] == "timed_out"
        assert data["total_seconds"] == 252.1
        assert data["data_is_synthetic"] is False
        assert [s["index"] for s in data["steps"]] == [0, 1, 2]
        assert [s["name"] for s in data["steps"]] == ["data", "execution", "execution"]
        ex = data["extras"]
        assert ex["dead_letter_count"] == 3 and ex["dead_letter_reason"] is None
        assert ex["snapshot_timestamp"] == "2026-11-26T18:30:00+00:00"
        assert ex["snapshot_reason"] is None
        assert ex["paper_corporate_actions"]["session_date"] == "2026-11-26"
        # A NaN in the snapshot becomes null (it would 500 the JSON response).
        assert ex["paper_stuck_exits"] == [{"symbol": "XYZ", "last_quote_age_seconds": None}]
        assert ex["paper_partial_exits"] == []

    def test_older_snapshot_without_the_new_keys(self, out_dir):
        _write(out_dir / "cycle_steps.json", _RECORD)
        _write(out_dir / "state_snapshot.json", {"timestamp": "2026-11-01T00:00:00+00:00"})
        ex = cycle_steps.last_cycle()["extras"]
        assert ex["snapshot_timestamp"] == "2026-11-01T00:00:00+00:00"
        assert ex["paper_corporate_actions"] is None
        assert ex["paper_stuck_exits"] is None
        assert ex["paper_partial_exits"] is None
        assert "older snapshot" in ex["snapshot_reason"]
        assert "paper_stuck_exits" in ex["snapshot_reason"]

    def test_empty_dead_letter_is_zero_not_null(self, out_dir):
        _write(out_dir / "dead_letter.json", {"entries": []})
        ex = cycle_steps.last_cycle()["extras"]
        assert ex["dead_letter_count"] == 0 and ex["dead_letter_reason"] is None

    def test_corrupt_dead_letter_is_null_with_reason(self, out_dir):
        (out_dir / "dead_letter.json").write_text("[[[", encoding="utf-8")
        ex = cycle_steps.last_cycle()["extras"]
        assert ex["dead_letter_count"] is None
        assert ex["dead_letter_reason"].startswith("dead_letter.json unreadable")

    def test_bad_values_in_record_are_null_not_invented(self, out_dir):
        _write(out_dir / "cycle_steps.json", {
            "cycle_started_at": 5, "outcome": "healthy", "data_is_synthetic": "no",
            "total_seconds": "fast",
            "steps": [{"index": 0, "status": "ran", "duration_seconds": "x"},
                      {"index": 1, "status": "exploded"}],
        })
        data = cycle_steps.last_cycle()
        assert data["available"] is True
        assert data["cycle_started_at"] is None
        assert data["outcome"] is None
        assert data["data_is_synthetic"] is None
        assert data["total_seconds"] is None
        assert len(data["steps"]) == 1
        assert data["steps"][0]["duration_seconds"] is None

    def test_cancelled_status_and_outcome_are_accepted(self, out_dir):
        _write(out_dir / "cycle_steps.json", {
            "cycle_started_at": "2026-11-26T19:01:00+00:00", "outcome": "cancelled",
            "data_is_synthetic": False, "total_seconds": 3.0,
            "steps": [{"index": 0, "name": "a", "step_class": "A", "status": "ran",
                       "duration_seconds": 1.0, "error": None},
                      {"index": 1, "name": "b", "step_class": "B", "status": "cancelled",
                       "duration_seconds": 2.0, "error": "CancelledError: "}],
        })
        data = cycle_steps.last_cycle()
        assert data["outcome"] == "cancelled"
        assert [s["status"] for s in data["steps"]] == ["ran", "cancelled"]

    def test_explicit_output_dir(self, tmp_path):
        _write(tmp_path / "cycle_steps.json", _RECORD)
        assert cycle_steps.last_cycle(tmp_path)["available"] is True


class TestRoute:
    def test_200_shape_fail_open_without_token(self, out_dir, monkeypatch):
        monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
        _write(out_dir / "cycle_steps.json", _RECORD)
        resp = client.get("/pipeline/last-cycle")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {"available", "reason", "cycle_started_at", "cycle_finished_at",
                             "outcome", "data_is_synthetic", "total_seconds", "file_age_seconds",
                            "steps", "extras"}
        assert body["available"] is True
        assert set(body["steps"][0]) == {"index", "name", "step_class", "status",
                                         "duration_seconds", "error"}
        assert {"paper_corporate_actions", "paper_stuck_exits", "paper_partial_exits",
                "dead_letter_count", "dead_letter_reason", "snapshot_timestamp",
                "snapshot_reason"} <= set(body["extras"])

    def test_missing_record_is_200_unavailable(self, out_dir, monkeypatch):
        monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
        resp = client.get("/pipeline/last-cycle")
        assert resp.status_code == 200
        assert resp.json()["available"] is False
        assert resp.json()["reason"] == cycle_steps.UNAVAILABLE_REASON

    def test_wrong_token_is_401(self, out_dir):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get("/pipeline/last-cycle", headers={"Authorization": "Bearer nope"})
        assert resp.status_code == 401

    def test_right_token_is_200(self, out_dir):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get("/pipeline/last-cycle", headers={"Authorization": "Bearer read-tok"})
        assert resp.status_code == 200

    def test_helper_failure_is_never_a_500(self, out_dir, monkeypatch):
        monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)

        def _boom(*_a, **_kw):
            raise RuntimeError("reader exploded")

        monkeypatch.setattr(cycle_steps, "last_cycle", _boom)
        resp = client.get("/pipeline/last-cycle")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is False
        assert "RuntimeError" in body["reason"]
        assert body["steps"] == []
        assert body["extras"]["dead_letter_count"] is None
