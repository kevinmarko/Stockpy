"""Tests for skills/discovery_skill.py.

Covers the fix from querying a nonexistent 'dashboard' SQL table to reading
the live advisory engine's per-symbol output from output/state_snapshot.json
(the same file api/state_api.py's /state endpoint serves).
"""
from __future__ import annotations

import json

import pytest

from settings import settings
import skills.discovery_skill as discovery_skill
from skills.discovery_skill import (
    _db_advisory_scores,
    create_scan,
    run_scan,
    update_scan_filters,
)


@pytest.fixture(autouse=True)
def _isolated_scans_and_output(tmp_path, monkeypatch):
    """Each test gets an empty in-process scan registry and OUTPUT_DIR under
    tmp_path, so run_scan never touches the real output/ directory."""
    discovery_skill._SCANS.clear()
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    yield
    discovery_skill._SCANS.clear()


def _write_snapshot(tmp_path, monkeypatch, signals):
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    (tmp_path / "state_snapshot.json").write_text(
        json.dumps({"signals": signals}), encoding="utf-8"
    )


class TestDbAdvisoryScores:
    def test_no_snapshot_file_degrades_to_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        assert _db_advisory_scores(min_score=0.0) == []

    def test_reads_real_snapshot_fields(self, tmp_path, monkeypatch):
        _write_snapshot(
            tmp_path,
            monkeypatch,
            [
                {"symbol": "NVDA", "score": 0.82, "action": "STRONG BUY"},
                {"symbol": "AAPL", "score": 0.41, "action": "HOLD"},
            ],
        )
        result = _db_advisory_scores(min_score=0.0)
        assert result == [
            {"symbol": "NVDA", "score": 0.82, "recommendation": "STRONG BUY"},
            {"symbol": "AAPL", "score": 0.41, "recommendation": "HOLD"},
        ]

    def test_min_score_filters(self, tmp_path, monkeypatch):
        _write_snapshot(
            tmp_path,
            monkeypatch,
            [
                {"symbol": "NVDA", "score": 0.82, "action": "STRONG BUY"},
                {"symbol": "XOM", "score": 0.15, "action": "SELL"},
            ],
        )
        result = _db_advisory_scores(min_score=0.5)
        assert [c["symbol"] for c in result] == ["NVDA"]

    def test_malformed_json_degrades_to_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        (tmp_path / "state_snapshot.json").write_text("{not valid json", encoding="utf-8")
        assert _db_advisory_scores(min_score=0.0) == []

    def test_missing_symbol_skipped(self, tmp_path, monkeypatch):
        _write_snapshot(tmp_path, monkeypatch, [{"score": 0.9, "action": "BUY"}])
        assert _db_advisory_scores(min_score=0.0) == []


class TestMissingScores:
    SIGNALS = [
        {"symbol": "NOSCORE", "action": "BUY"},
        {"symbol": "NONE", "score": None, "action": "BUY"},
        {"symbol": "NAN", "score": float("nan"), "action": "BUY"},
        {"symbol": "TEXT", "score": "abc", "action": "BUY"},
        {"symbol": "OK", "score": 0.7, "action": "BUY"},
    ]

    def test_missing_scores_are_none_not_zero(self, tmp_path, monkeypatch):
        _write_snapshot(tmp_path, monkeypatch, self.SIGNALS)
        by_sym = {r["symbol"]: r["score"] for r in _db_advisory_scores(min_score=None)}
        assert by_sym == {"NOSCORE": None, "NONE": None, "NAN": None, "TEXT": None, "OK": 0.7}

    def test_missing_scores_excluded_by_min_score(self, tmp_path, monkeypatch):
        _write_snapshot(tmp_path, monkeypatch, self.SIGNALS)
        for floor in (0.0, -1.0, 0.5):
            assert [r["symbol"] for r in _db_advisory_scores(min_score=floor)] == ["OK"]


class TestRunScan:
    def test_end_to_end_min_score_and_writes_output(self, tmp_path, monkeypatch):
        _write_snapshot(
            tmp_path,
            monkeypatch,
            [
                {"symbol": "NVDA", "score": 0.82, "action": "STRONG BUY"},
                {"symbol": "AAPL", "score": 0.41, "action": "HOLD"},
            ],
        )
        create_scan("s1", {"min_score": 0.5})
        msg = run_scan("s1")
        assert "1 candidates" in msg

        out_path = tmp_path / "advisory_scan_results.json"
        payload = json.loads(out_path.read_text())
        assert payload["candidates"] == [
            {"symbol": "NVDA", "score": 0.82, "recommendation": "STRONG BUY"}
        ]

    def test_recommendation_filter(self, tmp_path, monkeypatch):
        _write_snapshot(
            tmp_path,
            monkeypatch,
            [
                {"symbol": "NVDA", "score": 0.82, "action": "STRONG BUY"},
                {"symbol": "XOM", "score": 0.15, "action": "SELL"},
            ],
        )
        create_scan("s2", {"min_score": 0.0, "recommendation": "SELL"})
        run_scan("s2")
        out_path = tmp_path / "advisory_scan_results.json"
        payload = json.loads(out_path.read_text())
        assert [c["symbol"] for c in payload["candidates"]] == ["XOM"]

    def test_max_rsi_criterion_is_ignored_not_fabricated(self, tmp_path, monkeypatch, caplog):
        """max_rsi has no backing field in state_snapshot.json — it must be
        logged as unsupported, never silently applied against fake data."""
        _write_snapshot(
            tmp_path, monkeypatch, [{"symbol": "NVDA", "score": 0.9, "action": "BUY"}]
        )
        create_scan("s3", {"min_score": 0.0, "max_rsi": 30})
        import logging
        with caplog.at_level(logging.WARNING, logger="skills.discovery_skill"):
            run_scan("s3")
        assert any("max_rsi" in rec.message for rec in caplog.records)
        out_path = tmp_path / "advisory_scan_results.json"
        payload = json.loads(out_path.read_text())
        # Not filtered out just because a (currently unsupported) max_rsi was set.
        assert [c["symbol"] for c in payload["candidates"]] == ["NVDA"]

    def test_never_writes_scan_candidates_and_has_generated_at(self, tmp_path, monkeypatch):
        _write_snapshot(
            tmp_path, monkeypatch, [{"symbol": "NVDA", "score": 0.9, "action": "BUY"}]
        )
        create_scan("s5", {"min_score": 0.0})
        run_scan("s5")
        assert not (tmp_path / "scan_candidates.json").exists()
        assert not (tmp_path / "output" / "scan_candidates.json").exists()
        payload = json.loads((tmp_path / "advisory_scan_results.json").read_text())
        from datetime import datetime
        assert datetime.fromisoformat(payload["generated_at"]).tzinfo is not None
        assert not list(tmp_path.glob(".advisory_scan_*.tmp"))

    def test_unknown_scan_id_errors_cleanly(self):
        assert "not found" in run_scan("does-not-exist")

    def test_min_score_none_means_no_floor_not_typeerror(self, tmp_path, monkeypatch):
        """``min_score: None`` is "no floor" (as in _db_advisory_scores), never a TypeError."""
        _write_snapshot(
            tmp_path, monkeypatch,
            [{"symbol": "NVDA", "score": 0.82, "action": "BUY"},
             {"symbol": "XOM", "score": -0.4, "action": "SELL"},
             {"symbol": "NOSCORE", "action": "HOLD"}],
        )
        create_scan("none", {"min_score": None})
        msg = run_scan("none")
        assert not msg.startswith("Error")
        payload = json.loads((tmp_path / "advisory_scan_results.json").read_text())
        # No floor: negative and missing scores kept; a missing score stays None.
        assert {c["symbol"]: c["score"] for c in payload["candidates"]} == {
            "NVDA": 0.82, "XOM": -0.4, "NOSCORE": None}

    def test_absent_min_score_keeps_zero_default(self, tmp_path, monkeypatch):
        _write_snapshot(
            tmp_path, monkeypatch,
            [{"symbol": "NVDA", "score": 0.82, "action": "BUY"},
             {"symbol": "XOM", "score": -0.4, "action": "SELL"}],
        )
        create_scan("absent", {})
        run_scan("absent")
        payload = json.loads((tmp_path / "advisory_scan_results.json").read_text())
        assert [c["symbol"] for c in payload["candidates"]] == ["NVDA"]

    @pytest.mark.parametrize("bad", ["abc", float("nan"), [1]])
    def test_invalid_min_score_is_reported_not_raised(self, tmp_path, monkeypatch, bad):
        _write_snapshot(tmp_path, monkeypatch, [{"symbol": "NVDA", "score": 0.82, "action": "BUY"}])
        create_scan("bad", {"min_score": bad})
        msg = run_scan("bad")
        assert msg.startswith("Error") and "min_score" in msg
        assert not (tmp_path / "advisory_scan_results.json").exists()


class TestUpdateScanFilters:
    def test_update_then_run_reflects_new_criteria(self, tmp_path, monkeypatch):
        _write_snapshot(
            tmp_path,
            monkeypatch,
            [{"symbol": "AAPL", "score": 0.6, "action": "BUY"}],
        )
        create_scan("s4", {"min_score": 0.9})
        assert "0 candidates" in run_scan("s4")
        update_scan_filters("s4", {"min_score": 0.1})
        assert "1 candidates" in run_scan("s4")
