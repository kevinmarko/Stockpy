"""Tests for scripts/module_sleeve_read.py (M1's read CLI, report only).

Freeze-once under a tmp OUTPUT_DIR, reprint without recompute or a second
push, a lost race, an unreadable frozen file kept byte-identical, never
freezing on a database error, dry run, a failed write showing no verdict, and
the no-adoption / no-settings-write guard.
"""
from __future__ import annotations

import ast
import importlib
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from execution import module_sleeve_study as m1
from tests.test_module_sleeve_study import CTRL, trips_for

script = importlib.import_module("scripts.module_sleeve_read")
REPO = Path(__file__).resolve().parents[1]


class _Store:
    def __init__(self, rows=None, exc=None):
        self.rows, self.exc, self.calls = list(rows or []), exc, 0

    def closed_trades_for_strategies(self, ids):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return [r for r in self.rows if r["strategy_id"] in set(ids)]


class _Push:
    def __init__(self):
        self.sent = []

    def __call__(self, title, message, priority="default"):
        self.sent.append((title, message, priority))


def _rows_at_read_point():
    rows = trips_for(CTRL, 125) + trips_for("module/" + m1.M1_MODULES[0], 125, ret=lambda i: 0.03)
    ts = m1.study_trips(rows)
    d = date.fromisoformat(m1.read_point(ts["trips"][CTRL], date(2028, 1, 1))["read_day"])
    return rows, d + timedelta(days=1)


def _files(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_progress_before_the_read_point_writes_nothing(tmp_path):
    push = _Push()
    out = script.run(today=date(2027, 1, 4), output_dir=tmp_path,
                     store=_Store(trips_for(CTRL, 30)), notifier=push)
    assert out["status"] == "progress" and out["exit_code"] == 0
    assert out["report"]["sleeves"][CTRL]["n"] == 30
    assert _files(tmp_path) == [] and push.sent == []


def test_freezes_once_then_reprints_without_recompute_or_push(tmp_path):
    rows, today = _rows_at_read_point()
    push = _Push()
    first = script.run(today=today, output_dir=tmp_path, store=_Store(rows), notifier=push)
    assert first["status"] == "frozen_now" and first["exit_code"] == 0
    path = m1.read_path(tmp_path)
    assert first["report"]["frozen_read_path"] == str(path)
    assert _files(tmp_path) == ["module_sleeves/m1_note.md", "module_sleeves/m1_read.json"]
    assert len(push.sent) == 1 and "report only" in push.sent[0][0] and str(path) in push.sent[0][1]
    stored = json.loads(path.read_text())
    assert stored["report_only"] is True and stored["kind"] == "m1_read"
    assert "Report only" in m1.note_path(tmp_path).read_text()
    before = path.read_bytes()
    # Later runs print the frozen file: the database is not even read.
    dead = _Store(exc=RuntimeError("must not be read"))
    again = script.run(today=today + timedelta(days=30), output_dir=tmp_path, store=dead, notifier=push)
    assert again["status"] == "frozen" and again["exit_code"] == 0 and dead.calls == 0
    assert again["report"]["results"] == stored["results"]
    assert path.read_bytes() == before and len(push.sent) == 1


def test_a_lost_race_loads_the_winner(tmp_path, monkeypatch):
    rows, today = _rows_at_read_point()
    path = m1.read_path(tmp_path)
    real = script._publish_once
    winner = {}

    def racing(p, text):
        if Path(p) == path and not winner:
            rep = json.loads(text)
            rep["winner"] = True
            winner["x"] = real(p, json.dumps(rep))  # another run publishes first
            return False
        return real(p, text)

    monkeypatch.setattr(script, "_publish_once", racing)
    push = _Push()
    out = script.run(today=today, output_dir=tmp_path, store=_Store(rows), notifier=push)
    assert out["status"] == "frozen" and out["report"]["winner"] is True
    assert push.sent == [] and not m1.note_path(tmp_path).exists()


@pytest.mark.parametrize("content", ["{not json", "[]", json.dumps({"study": "other"})])
def test_an_unreadable_frozen_file_is_kept_and_never_refrozen(tmp_path, content):
    rows, today = _rows_at_read_point()
    path = m1.read_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(content)
    push = _Push()
    out = script.run(today=today, output_dir=tmp_path, store=_Store(rows), notifier=push)
    assert out["status"] == "frozen_unreadable" and out["exit_code"] == 2 and out["report"] is None
    assert path.read_text() == content and push.sent == []
    assert _files(tmp_path) == ["module_sleeves/m1_read.json"]


def test_a_database_error_never_freezes(tmp_path):
    _, today = _rows_at_read_point()
    push = _Push()
    out = script.run(today=today, output_dir=tmp_path, store=_Store(exc=RuntimeError("db down")), notifier=push)
    assert out["status"] == "data_unavailable" and out["exit_code"] == 2 and "db down" in out["error"]
    assert _files(tmp_path) == [] and push.sent == []


def test_dry_run_writes_and_pushes_nothing(tmp_path):
    rows, today = _rows_at_read_point()
    push = _Push()
    out = script.run(dry_run=True, today=today, output_dir=tmp_path, store=_Store(rows), notifier=push)
    assert out["status"] == "read_unfrozen" and out["report"]["kind"] == "m1_read"
    assert _files(tmp_path) == [] and push.sent == []


def test_a_failed_write_shows_no_verdict(tmp_path, monkeypatch):
    rows, today = _rows_at_read_point()

    def boom(p, text):
        raise OSError("disk full")

    monkeypatch.setattr(script, "_publish_once", boom)
    push = _Push()
    out = script.run(today=today, output_dir=tmp_path, store=_Store(rows), notifier=push)
    assert out["status"] == "write_failed" and out["exit_code"] == 2 and out["report"] is None
    assert push.sent == []


def test_a_push_failure_never_fails_the_freeze(tmp_path):
    rows, today = _rows_at_read_point()

    def bad(*a, **k):
        raise RuntimeError("ntfy down")

    out = script.run(today=today, output_dir=tmp_path, store=_Store(rows), notifier=bad)
    assert out["status"] == "frozen_now" and m1.read_path(tmp_path).exists()


def test_main_prints_and_returns_the_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(script, "run", lambda **k: {"status": "data_unavailable", "exit_code": 2,
                                                    "report": None, "error": "x"})
    assert script.main([]) == 2
    assert "DATA_UNAVAILABLE" in capsys.readouterr().out
    assert script.main(["--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "data_unavailable"


# ---------------------------------------------------------------------------
# Report only: no adoption, no settings write
# ---------------------------------------------------------------------------

def test_a_full_freeze_writes_no_setting_and_only_its_two_files(tmp_path, monkeypatch):
    import runtime_flags_writer
    import shared.env_io as env_io
    from settings import settings

    calls = []
    for mod, names in ((runtime_flags_writer, ("write_override", "delete_override")),
                       (env_io, ("write_setting", "write_many", "write_many_atomic"))):
        for name in names:
            if hasattr(mod, name):
                monkeypatch.setattr(mod, name, lambda *a, _n=name, **k: calls.append(_n))
    out_root = Path(settings.OUTPUT_DIR)
    outside_before = _files(out_root) if out_root.exists() else []
    before = settings.model_dump()
    rows, today = _rows_at_read_point()
    out = script.run(today=today, output_dir=tmp_path, store=_Store(rows), notifier=_Push())
    assert out["status"] == "frozen_now"
    assert calls == []
    assert settings.model_dump() == before
    assert _files(tmp_path) == ["module_sleeves/m1_note.md", "module_sleeves/m1_read.json"]
    assert (_files(out_root) if out_root.exists() else []) == outside_before


_FORBIDDEN = ("runtime_flags_writer", "shared.env_io", "execution.rule_study_promotion",
              "execution.order_manager", "execution.broker_selection", "execution.fmp_paper_broker")


@pytest.mark.parametrize("rel", ["execution/module_sleeve_study.py", "scripts/module_sleeve_read.py"])
def test_the_m1_code_imports_nothing_that_writes_settings_or_orders(rel):
    tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names |= {f"{node.module}.{a.name}" for a in node.names}
    bad = sorted(n for n in names for f in _FORBIDDEN if n == f or n.startswith(f + "."))
    assert bad == []
    assert "env_io" not in (REPO / rel).read_text() and "write_override" not in (REPO / rel).read_text()
