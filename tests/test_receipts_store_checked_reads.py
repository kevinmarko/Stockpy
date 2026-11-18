"""Tests for receipts_store's line-by-line decoding and the checked ledger readers
(2026-11-18 review fix, plan .claude/agentic_agent_review_2026_11_18_fixes_implementation_plan.md).

The verified bug: ``_read_jsonl`` decoded the whole file at once and returned
``[]`` on any failure, so one non-UTF-8 byte anywhere made the placed ledger
read as empty and the agentic preflight's same-day dedup failed open.
Fully offline.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import pytest

from execution import receipts_store as rs


def _rec(symbol, side="buy", **extra):
    return {"symbol": symbol, "side": side, "qty": 1, "target_notional": 100.0,
            "client_order_id": f"c-{symbol}", "ts": datetime.now(timezone.utc).isoformat(), **extra}


class TestLineByLineDecoding:
    def test_one_bad_byte_loses_only_that_line(self, tmp_path, caplog):
        assert rs.append_placed(_rec("AAPL"), output_dir=tmp_path)
        with open(tmp_path / rs.PLACED_FILENAME, "ab") as fh:
            fh.write(b'{"symbol": "BAD\xff", "side": "buy"}\n')
        assert rs.append_placed(_rec("MSFT"), output_dir=tmp_path)
        with caplog.at_level(logging.WARNING, logger="execution.receipts_store"):
            got = rs.read_placed_ledger(tmp_path)
        assert [r["symbol"] for r in got] == ["AAPL", "MSFT"]
        assert "undecodable" in caplog.text and "line 2" in caplog.text
        records, error = rs.read_placed_ledger_checked(tmp_path)
        assert error is None and [r["symbol"] for r in records] == ["AAPL", "MSFT"]

    def test_already_placed_survives_a_bad_byte(self, tmp_path):
        assert rs.append_placed(_rec("AAPL"), output_dir=tmp_path)
        with open(tmp_path / rs.PLACED_FILENAME, "ab") as fh:
            fh.write(b"\x80\x81 garbage\n")
        assert rs.already_placed("AAPL", "buy", tmp_path) is True

    def test_bad_byte_in_approvals_log_loses_one_line(self, tmp_path):
        assert rs.append_approval_event({"approval_id": "a1", "state": "declined", "symbol": "AAPL",
                                         "side": "buy"}, output_dir=tmp_path)
        with open(tmp_path / rs.APPROVALS_FILENAME, "ab") as fh:
            fh.write(b'{"approval_id": "a2\xc3"}\n')
        events, error = rs.read_approval_events_checked(tmp_path)
        assert error is None and [e["approval_id"] for e in events] == ["a1"]
        assert [e["approval_id"] for e in rs.read_approval_events(tmp_path)] == ["a1"]

    def test_crlf_blank_and_corrupt_lines_still_tolerated(self, tmp_path):
        (tmp_path / rs.PLACED_FILENAME).write_bytes(
            b'{"dedup_key": "k1"}\r\n\n   \n{not json\n[1, 2]\n{"dedup_key": "k2"}')
        assert [r["dedup_key"] for r in rs.read_placed_ledger(tmp_path)] == ["k1", "k2"]

    def test_non_ascii_utf8_is_kept(self, tmp_path):
        (tmp_path / rs.PLACED_FILENAME).write_bytes(
            json.dumps({"note": "café   sep"}, ensure_ascii=False).encode("utf-8") + b"\n")
        assert rs.read_placed_ledger(tmp_path) == [{"note": "café   sep"}]


class TestCheckedReaders:
    @pytest.mark.parametrize("reader", [rs.read_placed_ledger_checked, rs.read_approval_events_checked])
    def test_missing_file_is_empty_without_error(self, tmp_path, reader):
        assert reader(tmp_path) == ([], None)

    @pytest.mark.parametrize("reader,filename", [
        (rs.read_placed_ledger_checked, rs.PLACED_FILENAME),
        (rs.read_approval_events_checked, rs.APPROVALS_FILENAME),
    ])
    def test_unreadable_existing_path_reports_error(self, tmp_path, reader, filename):
        # A directory where the file should be: unreadable even as root.
        (tmp_path / filename).mkdir()
        records, error = reader(tmp_path)
        assert records == []
        assert isinstance(error, str) and error.startswith("IsADirectoryError")

    def test_output_dir_that_is_a_file_reports_error(self, tmp_path):
        not_a_dir = tmp_path / "out"
        not_a_dir.write_text("x")
        records, error = rs.read_placed_ledger_checked(not_a_dir)
        assert records == [] and error is not None and error.startswith("NotADirectoryError")

    def test_permission_denied_reports_error(self, tmp_path, monkeypatch):
        path = tmp_path / rs.PLACED_FILENAME
        path.write_text('{"dedup_key": "k"}\n')
        real = type(path).read_bytes

        def denied(self):
            if self.name == rs.PLACED_FILENAME:
                raise PermissionError(13, "Permission denied")
            return real(self)
        monkeypatch.setattr(type(path), "read_bytes", denied)
        records, error = rs.read_placed_ledger_checked(tmp_path)
        assert records == [] and error.startswith("PermissionError")

    def test_tolerant_readers_still_return_empty_on_error(self, tmp_path, caplog):
        (tmp_path / rs.PLACED_FILENAME).mkdir()
        (tmp_path / rs.APPROVALS_FILENAME).mkdir()
        with caplog.at_level(logging.WARNING, logger="execution.receipts_store"):
            assert rs.read_placed_ledger(tmp_path) == []
            assert rs.read_approval_events(tmp_path) == []
        assert "could not read" in caplog.text

    def test_checked_reader_needs_a_resolvable_output_dir(self, monkeypatch):
        import builtins
        real_import = builtins.__import__

        def no_settings(name, *a, **kw):
            if name == "settings":
                raise ImportError("no settings here")
            return real_import(name, *a, **kw)
        monkeypatch.setattr(builtins, "__import__", no_settings)
        with pytest.raises(RuntimeError, match="OUTPUT_DIR is unavailable"):
            rs.read_placed_ledger_checked()


class TestAlreadyPlacedUnreadable:
    def test_returns_false_and_warns(self, tmp_path, caplog):
        """Attended semantics kept (False → the operator is asked), now at WARNING."""
        (tmp_path / rs.PLACED_FILENAME).mkdir()
        with caplog.at_level(logging.WARNING, logger="execution.receipts_store"):
            assert rs.already_placed("AAPL", "buy", tmp_path) is False
        assert any(r.levelno == logging.WARNING and "unreadable" in r.getMessage() for r in caplog.records)
