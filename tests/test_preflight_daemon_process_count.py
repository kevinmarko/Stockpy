"""check_single_daemon_process: counts live ``desktop.orchestrator_daemon``
processes (docs/known_issues/duplicate_orchestrator_daemon_processes.md)."""
from __future__ import annotations

import types

import scripts.preflight_check as pc


def _stub(monkeypatch, pids=None, raises=None):
    def _fake():
        if raises is not None:
            raise raises
        return list(pids or [])

    monkeypatch.setattr(pc, "_list_daemon_pids", _fake, raising=False)


def test_exactly_one_passes(monkeypatch):
    _stub(monkeypatch, [4242])
    r = pc.check_single_daemon_process()
    assert r.name == "single_daemon_process"
    assert r.passed and not r.warning
    assert "4242" in r.reason


def test_zero_is_informational_pass_like_missing_daemon_json(monkeypatch):
    _stub(monkeypatch, [])
    r = pc.check_single_daemon_process()
    assert r.passed and not r.warning
    assert "no" in r.reason.lower() and "running" in r.reason.lower()


def test_two_warns_and_names_pids(monkeypatch):
    _stub(monkeypatch, [111, 222])
    r = pc.check_single_daemon_process()
    assert r.passed and r.warning  # WARN-level: never blocks the gate
    assert "111" in r.reason and "222" in r.reason


def test_listing_failure_warns_could_not_determine_never_pass_clean(monkeypatch):
    _stub(monkeypatch, raises=RuntimeError("boom"))
    r = pc.check_single_daemon_process()
    assert r.warning
    assert "could not determine" in r.reason.lower()


def test_listing_matches_only_daemon_module_processes(monkeypatch):
    import psutil

    def _proc(pid, cmdline):
        return types.SimpleNamespace(info={"pid": pid, "cmdline": cmdline})

    procs = [
        _proc(10, ["/venv/bin/python", "-m", "desktop.orchestrator_daemon", "--interval", "300"]),
        _proc(11, ["/venv/bin/python", "-m", "pytest", "tests/test_x.py", "desktop.orchestrator_daemon"]),
        _proc(12, ["vim", "desktop/orchestrator_daemon.py"]),
        _proc(13, None),  # access denied -> unreadable cmdline
        _proc(14, ["python3", "-m", "desktop.orchestrator_daemon"]),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: iter(procs))
    assert sorted(pc._list_daemon_pids()) == [10, 14]
