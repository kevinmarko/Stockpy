"""
tests/test_daily_briefing.py
============================
Pins where ``scripts/daily_briefing.py`` reads and writes by default.

The daemon writes ``state_snapshot.json``, ``dead_letter.json`` and
``history/`` to ``settings.OUTPUT_DIR`` (``<LOCAL_DATA_ROOT>/output`` by
default). The script used to default to the repo's ``output/``, which a
LOCAL_DATA_ROOT install never writes, so a plain run read an empty or stale
folder (the shared/dead_letter.py bug class, #1231). These tests fail on that
old default.

Section-level behavior is covered in ``tests/test_operator_ergonomics.py``.
The root ``conftest.py`` already points OUTPUT_DIR at a temp dir; each test
here patches ``settings.settings.OUTPUT_DIR`` to its own ``tmp_path``.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

from scripts import daily_briefing as db

_REPO_OUTPUT = Path(__file__).resolve().parent.parent / "output"


def _patch_output_dir(monkeypatch, path: Path) -> None:
    from settings import settings

    monkeypatch.setattr(settings, "OUTPUT_DIR", path)


class TestDefaultOutputDir:
    def test_default_is_settings_output_dir_not_repo_output(self):
        from settings import settings

        resolved = db._resolve_default_output_dir()
        assert resolved == Path(settings.OUTPUT_DIR)
        assert resolved != _REPO_OUTPUT

    def test_default_follows_a_patched_output_dir_at_call_time(self, tmp_path, monkeypatch):
        _patch_output_dir(monkeypatch, tmp_path)
        assert db._resolve_default_output_dir() == tmp_path

    def test_falls_back_to_repo_output_when_settings_cannot_import(self, monkeypatch, caplog):
        # ``sys.modules[name] = None`` makes ``import name`` raise ImportError.
        monkeypatch.setitem(sys.modules, "settings", None)
        with caplog.at_level("WARNING"):
            assert db._resolve_default_output_dir() == _REPO_OUTPUT
        # The fallback is loud: a broken settings import must not pass silently.
        assert any(r.levelname == "WARNING" and str(_REPO_OUTPUT) in r.getMessage() for r in caplog.records)


class TestNoArgumentCallsUseOutputDir:
    def test_generate_briefing_reads_the_snapshot_in_output_dir(self, tmp_path, monkeypatch):
        _patch_output_dir(monkeypatch, tmp_path)
        snap = {"market_regime": "RECESSION", "vix": 35.0, "kill_switch_active": False,
                "timestamp": "2026-11-20T12:00:00Z", "signals": []}
        (tmp_path / "state_snapshot.json").write_text(json.dumps(snap), encoding="utf-8")
        assert "RECESSION" in db.generate_briefing()

    def test_write_briefing_writes_into_output_dir(self, tmp_path, monkeypatch):
        _patch_output_dir(monkeypatch, tmp_path)
        out_path = db.write_briefing()
        assert out_path == tmp_path / f"briefing_{date.today().isoformat()}.md"
        assert out_path.exists()

    def test_cli_without_output_dir_writes_into_output_dir(self, tmp_path, monkeypatch):
        _patch_output_dir(monkeypatch, tmp_path)
        assert db.main([]) == 0
        assert (tmp_path / f"briefing_{date.today().isoformat()}.md").exists()

    def test_explicit_output_dir_still_wins(self, tmp_path, monkeypatch):
        """Callers that pass a path (scripts/step5_4_verify_cycle.py) are unchanged."""
        _patch_output_dir(monkeypatch, tmp_path / "configured")
        explicit = tmp_path / "explicit"
        assert db.main(["--output-dir", str(explicit)]) == 0
        assert (explicit / f"briefing_{date.today().isoformat()}.md").exists()
        assert not (tmp_path / "configured").exists()
