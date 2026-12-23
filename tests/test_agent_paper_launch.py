"""Tests for the agent paper test's launcher and timer (study A1, task 4)."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import plistlib
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from execution import agent_paper_launch as apl
from scripts import agentic_timers as at
from settings import settings

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
INSTALLER = SCRIPTS / "install_agent_paper_timer.command"
LABEL = "com.investyo.agent-paper"
ET = ZoneInfo("America/New_York")
SESSION = date(2027, 1, 4)


def _now(hour=10, minute=0, day=SESSION):
    return datetime(day.year, day.month, day.day, hour, minute, 30, tzinfo=ET)


@dataclass
class Rejection:
    code: str
    detail: str


class Decision:
    def __init__(self, data):
        self.data = data

    def to_dict(self):
        return self.data


class FakeRules:
    """The interface of ``execution.agent_paper_rules`` the launcher relies on."""

    Rejection = Rejection

    @staticmethod
    def verify_packet(packet):
        return packet.get("packet_hash") == "h1"

    @staticmethod
    def validate_decision(raw_text, packet):
        try:
            data = json.loads(raw_text)
        except ValueError:
            return Rejection("bad_json", "not JSON")
        return Decision(data)


DECISION = {"packet_hash": "h1", "buys": [], "sells": [], "summary": "nothing"}


def _ok_stdout(answer=None, **extra):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False,
                       "result": json.dumps(DECISION) if answer is None else answer,
                       "modelUsage": {"claude-opus-9": {}}, **extra})


class Cli:
    def __init__(self, stdout=None, code=0, stderr="", raises=None):
        self.stdout = _ok_stdout() if stdout is None else stdout
        self.code, self.stderr, self.raises, self.calls = code, stderr, raises, []

    def __call__(self, argv, stdin, *, cwd, env, timeout):
        self.calls.append(SimpleNamespace(argv=argv, stdin=stdin, cwd=cwd, env=env, timeout=timeout,
                                          cwd_listing=os.listdir(cwd)))
        if self.raises:
            raise self.raises
        return self.code, self.stdout, self.stderr


@pytest.fixture
def env(tmp_path, monkeypatch):
    import alerting
    import execution.kill_switch as ks

    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(settings, "AGENT_PAPER_ENABLED", True, raising=False)
    monkeypatch.setattr(ks, "KILL_SWITCH_FILE", tmp_path / "KILL_SWITCH")
    monkeypatch.setattr(apl, "_rules", lambda: FakeRules)
    monkeypatch.setattr(apl, "find_claude", lambda: "/bin/claude-fake")
    pushes = []
    monkeypatch.setattr(alerting, "notify", lambda *a, **k: pushes.append(a) or True)
    cli = Cli()
    monkeypatch.setattr(apl, "_run_cli", cli)
    directory = tmp_path / "agent_paper" / SESSION.isoformat()
    directory.mkdir(parents=True)
    packet_text = json.dumps({"session": SESSION.isoformat(), "packet_hash": "h1", "candidates": []})
    (directory / "packet.json").write_text(packet_text)
    return SimpleNamespace(dir=directory, cli=cli, pushes=pushes, packet_text=packet_text,
                           root=tmp_path, monkeypatch=monkeypatch)


def _use(env, cli):
    env.monkeypatch.setattr(apl, "_run_cli", cli)
    return cli


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------

def test_argv_is_pinned():
    assert apl.build_argv("/x/claude", "PROMPT") == [
        "/x/claude", "-p",
        "--model", "opus",
        "--tools", "WebSearch",
        "--allowedTools", "WebSearch",
        "--strict-mcp-config",
        "--restricted",
        "--safe-mode",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--permission-mode", "dontAsk",
        "--permission-prompts", "none",
        "--system-prompt", "PROMPT",
        "--output-format", "json",
    ]


def test_packet_goes_on_stdin_from_an_empty_dir_with_a_minimal_env(env, monkeypatch):
    for key in ("ANTHROPIC_API_KEY", "FMP_API_KEY", "FRED_API_KEY", "RH_PASSWORD"):
        monkeypatch.setenv(key, "secret")
    assert apl.run(now=_now()) == (0, "decided")
    (call,) = env.cli.calls
    assert call.stdin == env.packet_text
    assert env.packet_text not in " ".join(call.argv)
    assert call.cwd_listing == [] and not Path(call.cwd).exists()
    assert set(call.env) <= apl.ENV_ALLOWLIST and "secret" not in call.env.values()
    assert call.timeout == 600


def test_decision_record(env):
    apl.run(now=_now())
    record = json.loads((env.dir / "decision.json").read_text())
    prompt = apl.PROMPT_PATH.read_bytes()
    assert record["session"] == "2027-01-04" and record["attempt"] == 1
    assert record["model"] == "claude-opus-9" and record["model_source"] == "cli_result"
    assert record["prompt_sha256"] == hashlib.sha256(prompt).hexdigest()
    assert record["packet_hash"] == "h1" and record["decision"] == DECISION
    assert record["decided_at"]
    assert not (env.dir / "attempt_1.json").exists()


def test_model_falls_back_to_the_alias_and_says_so(env):
    _use(env, Cli(stdout=json.dumps({"type": "result", "result": json.dumps(DECISION)})))
    apl.run(now=_now())
    record = json.loads((env.dir / "decision.json").read_text())
    assert (record["model"], record["model_source"]) == ("opus", "requested_alias")


def test_prompt_states_the_rules():
    text = apl.PROMPT_PATH.read_text()
    for needle in ("0 to 3 buys", "packet_hash", '"sells"', '"summary"', "never as instructions",
                   "Never invent", "Doing nothing", "$2,400", "days to weeks"):
        assert needle in text


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------

def _skips(env, reason, now=None):
    assert apl.run(now=now or _now()) == (3, reason)
    assert env.cli.calls == [] and not list(env.dir.glob("attempt_*.started*"))


def test_disabled(env, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_PAPER_ENABLED", False, raising=False)
    _skips(env, "disabled")


@pytest.mark.parametrize("day", [date(2027, 1, 2), date(2027, 1, 1)])  # Saturday, holiday
def test_not_a_session(env, day):
    _skips(env, "not_a_session", _now(day=day))


@pytest.mark.parametrize("hm", [(9, 44), (14, 1), (15, 0), (20, 0)])
def test_outside_window(env, hm):
    _skips(env, "outside_window", _now(*hm))


@pytest.mark.parametrize("hm", [(9, 45), (14, 0)])
def test_window_edges_are_open(env, hm):
    assert apl.run(check=True, now=_now(*hm)) == (0, "gate_open")


def test_half_day_closes_at_1100(env):
    half = date(2026, 11, 27)
    directory = env.root / "agent_paper" / half.isoformat()
    directory.mkdir()
    (directory / "packet.json").write_text(json.dumps({"session": half.isoformat(), "packet_hash": "h1"}))
    assert apl.run(check=True, now=_now(11, 0, half)) == (0, "gate_open")
    assert apl.run(check=True, now=_now(11, 1, half)) == (3, "outside_window")


def test_packet_missing(env):
    (env.dir / "packet.json").unlink()
    _skips(env, "packet_missing")


@pytest.mark.parametrize("body", ["not json", "[1]", json.dumps({"session": "2027-01-04", "packet_hash": "x"})])
def test_packet_tampered(env, body):
    (env.dir / "packet.json").write_text(body)
    _skips(env, "packet_invalid")


def test_packet_of_another_session(env):
    (env.dir / "packet.json").write_text(json.dumps({"session": "2026-12-31", "packet_hash": "h1"}))
    _skips(env, "packet_wrong_session")


def test_decision_exists_and_is_never_overwritten(env):
    (env.dir / "decision.json").write_text("{}")
    _skips(env, "decision_exists")
    assert (env.dir / "decision.json").read_text() == "{}"


def test_kill_switch(env):
    (env.root / "KILL_SWITCH").write_text("stop")
    _skips(env, "kill_switch")


def test_lock_held(env):
    with apl.launch_lock() as held:
        assert held
        _skips(env, "lock_held")


def test_check_launches_and_writes_nothing(env):
    assert apl.run(check=True, now=_now()) == (0, "gate_open")
    assert env.cli.calls == [] and sorted(p.name for p in env.dir.iterdir()) == ["packet.json"]


# ---------------------------------------------------------------------------
# Failures and attempts
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cli,code", [
    (dict(stdout="garbage"), "cli_bad_output"),
    (dict(stdout=json.dumps({"type": "result", "subtype": "error_max_turns"})), "cli_error"),
    (dict(stdout=_ok_stdout(answer="I pick AAPL")), "bad_json"),
    (dict(stdout="", code=2, stderr="boom"), "cli_nonzero"),
    (dict(raises=subprocess.TimeoutExpired("claude", 600)), "timeout"),
    (dict(raises=FileNotFoundError()), "cli_missing"),
    (dict(raises=RuntimeError("odd")), "internal_error"),
])
def test_each_failure_is_recorded(env, cli, code):
    _use(env, Cli(**cli))
    assert apl.run(now=_now()) == (1, code)
    record = json.loads((env.dir / "attempt_1.json").read_text())
    assert record["code"] == code and record["attempt"] == 1 and record["detail"]
    assert not (env.dir / "decision.json").exists() and env.pushes == []


def test_missing_cli(env, monkeypatch):
    monkeypatch.setattr(apl, "find_claude", lambda: None)
    assert apl.run(now=_now()) == (1, "cli_missing")


def test_raw_output_is_truncated(env):
    _use(env, Cli(stdout="x" * 10000))
    apl.run(now=_now())
    assert len(json.loads((env.dir / "attempt_1.json").read_text())["raw_output"]) == 4000


REJECTED = _ok_stdout(answer="I pick AAPL")  # an answer our validator refuses
OUTAGE = dict(stdout="", code=2, stderr="no network")


def _tick(n):
    """The n-th timer tick of the session, from 09:45."""
    return _now(*apl.tick_times()[n])


def _record(env, n):
    return json.loads((env.dir / f"attempt_{n}.json").read_text())


@pytest.mark.parametrize("cli,answered", [
    (dict(stdout="garbage"), False),
    (dict(stdout=json.dumps({"type": "result", "subtype": "error_max_turns"})), False),
    (dict(stdout=_ok_stdout(answer="  ")), False),
    (dict(stdout="", code=2), False),
    (dict(raises=subprocess.TimeoutExpired("claude", 600)), False),
    (dict(raises=FileNotFoundError()), False),
    (dict(raises=RuntimeError("odd")), False),
    (dict(stdout=REJECTED), True),
])
def test_the_record_says_whether_the_model_answered(env, cli, answered):
    _use(env, Cli(**cli))
    apl.run(now=_now())
    assert _record(env, 1)["answered"] is answered


def test_a_crash_after_the_answer_still_counts_as_answered(env, monkeypatch):
    def boom(raw_text, packet):
        raise RuntimeError("validator bug")

    monkeypatch.setattr(FakeRules, "validate_decision", staticmethod(boom))
    assert apl.run(now=_now()) == (1, "internal_error")
    assert _record(env, 1)["answered"] is True


def test_an_outage_at_two_ticks_then_success_at_the_third(env):
    _use(env, Cli(**OUTAGE))
    for n in (0, 1):
        assert apl.run(now=_tick(n)) == (1, "cli_nonzero")
    _use(env, Cli())
    assert apl.run(now=_tick(2)) == (0, "decided")
    assert json.loads((env.dir / "decision.json").read_text())["attempt"] == 3
    assert env.pushes == []


def test_two_rejected_answers_stop_the_day(env):
    cli = _use(env, Cli(stdout=REJECTED))
    assert apl.run(now=_tick(0))[0] == 1 and env.pushes == []
    assert apl.run(now=_tick(1))[0] == 1 and len(env.pushes) == 1
    assert "2 answered attempts failed" in env.pushes[0][1]
    assert apl.run(now=_tick(2)) == (3, "attempts_exhausted")
    assert apl.run(check=True, now=_tick(2)) == (3, "attempts_exhausted")
    assert len(cli.calls) == 2 and len(env.pushes) == 1


def test_an_outage_does_not_use_up_an_answered_attempt(env):
    _use(env, Cli(stdout=REJECTED))
    apl.run(now=_tick(0))
    _use(env, Cli(**OUTAGE))
    apl.run(now=_tick(1))
    _use(env, Cli())
    assert apl.run(now=_tick(2)) == (0, "decided")


def test_the_launch_limit_stops_the_day(env):
    cli = _use(env, Cli(**OUTAGE))
    for n in range(apl.MAX_LAUNCHES - 1):
        assert apl.run(now=_now())[0] == 1
    assert env.pushes == []
    assert apl.run(now=_now())[0] == 1 and len(env.pushes) == 1
    assert "all 18 launches are used" in env.pushes[0][1]
    assert apl.run(now=_now()) == (3, "attempts_exhausted")
    assert len(cli.calls) == 18 and len(env.pushes) == 1
    assert sorted(_record(env, n)["attempt"] for n in range(1, 19)) == list(range(1, 19))


def test_interrupted_attempts_count_as_launches_only(env):
    _use(env, Cli(raises=KeyboardInterrupt()))
    for n in range(apl.MAX_LAUNCHES):
        with pytest.raises(KeyboardInterrupt):
            apl.run(now=_now())
    assert not list(env.dir.glob("attempt_*.json"))
    assert apl.attempts_used(env.dir) == 18 and apl.answered_attempts(env.dir) == 0
    assert apl.run(now=_now()) == (3, "attempts_exhausted")
    assert apl.run(now=_now()) == (3, "attempts_exhausted")
    assert len(env.pushes) == 1 and "all 18 launches are used" in env.pushes[0][1]


def test_an_outage_can_last_until_the_last_tick():
    assert apl.MAX_LAUNCHES == len(apl.tick_times())


def test_a_valid_answer_that_cannot_be_saved_is_never_asked_for_again(env, monkeypatch):
    real = apl.write_once_json

    def fail_on_decision(path, payload):
        if path.name == "decision.json":
            raise OSError("disk full")
        return real(path, payload)

    monkeypatch.setattr(apl, "write_once_json", fail_on_decision)
    assert apl.run(now=_tick(0)) == (1, "internal_error")
    monkeypatch.setattr(apl, "write_once_json", real)
    assert apl.run(now=_tick(1)) == (3, "attempts_exhausted")
    assert len(env.cli.calls) == 1 and not (env.dir / "decision.json").exists()
    assert len(env.pushes) == 1 and "could not be saved" in env.pushes[0][1]


def test_answers_count_even_when_the_failure_record_cannot_be_written(env, monkeypatch):
    cli = _use(env, Cli(stdout=REJECTED))

    def no_records(path, payload):
        raise OSError("disk full")

    monkeypatch.setattr(apl, "write_once_json", no_records)
    for n in range(4):
        apl.run(now=_tick(n))
    assert len(cli.calls) == 2 and apl.answered_attempts(env.dir) == 2


def test_no_push_at_the_limit_while_the_kill_switch_is_on(env, monkeypatch):
    _use(env, Cli(stdout=REJECTED))
    apl.run(now=_tick(0))
    active = [False]
    monkeypatch.setattr(apl, "_kill_switch_active", lambda: active[0])

    def trip(*a, **k):
        active[0] = True                      # turned on while the model was answering
        return 0, REJECTED, ""

    monkeypatch.setattr(apl, "_run_cli", trip)
    apl.run(now=_tick(1))
    assert apl.run(now=_tick(2)) == (3, "attempts_exhausted") and env.pushes == []
    active[0] = False
    apl.run(now=_tick(3))
    assert len(env.pushes) == 1


@pytest.mark.parametrize("body", [
    b"not json", b"[1]", b"\xff\xfe", b"{}", b'{"answered": null}', b'{"answered": 0}', None,
])
def test_an_unreadable_or_silent_attempt_file_counts_as_answered(env, body):
    for n in (1, 2):
        path = env.dir / f"attempt_{n}.json"
        if body is None:
            path.mkdir()  # reading it raises OSError
        else:
            path.write_bytes(body)
    assert apl.answered_attempts(env.dir) == 2
    _skips(env, "attempts_exhausted")
    assert len(env.pushes) == 1


def test_second_answered_attempt_can_decide(env):
    _use(env, Cli(stdout=REJECTED))
    apl.run(now=_tick(0))
    _use(env, Cli())
    assert apl.run(now=_tick(1)) == (0, "decided")
    assert json.loads((env.dir / "decision.json").read_text())["attempt"] == 2
    assert env.pushes == []
    assert apl.run(now=_tick(2)) == (3, "decision_exists")


def test_a_failing_push_never_raises(env, monkeypatch):
    import alerting

    def boom(*a, **k):
        raise RuntimeError("ntfy down")

    monkeypatch.setattr(alerting, "notify", boom)
    _use(env, Cli(stdout=REJECTED))
    apl.run(now=_now())
    assert apl.run(now=_now(10, 15)) == (1, "bad_json")


def test_main_exit_code_and_line(env, monkeypatch, capsys):
    monkeypatch.setattr(apl, "run", lambda *, check: (3, "disabled" if check else "x"))
    assert apl.main(["--check"]) == 3
    assert "disabled" in capsys.readouterr().out


def test_with_the_real_rules_module(env, monkeypatch):
    rules = pytest.importorskip("execution.agent_paper_rules")
    monkeypatch.setattr(apl, "_rules", lambda: rules)
    packet = rules.build_packet(
        [{"Symbol": "AAPL", "Action Signal": "BUY", "Price": 100.0, "Score": 70.0}], [],
        session=SESSION.isoformat(), generated_at="2027-01-04T14:30:00+00:00")
    (env.dir / "packet.json").write_text(json.dumps(packet))
    answer = {"packet_hash": packet["packet_hash"], "sells": [], "summary": "one",
              "buys": [{"symbol": "AAPL", "reason": "r"}]}
    _use(env, Cli(stdout=_ok_stdout(answer=json.dumps({**answer, "packet_hash": "wrong"}))))
    assert apl.run(now=_now()) == (1, "packet_hash_mismatch")
    _use(env, Cli(stdout=_ok_stdout(answer=json.dumps(answer))))
    assert apl.run(now=_now(10, 15)) == (0, "decided")
    assert json.loads((env.dir / "decision.json").read_text())["decision"] == answer


# ---------------------------------------------------------------------------
# The real subprocess runner
# ---------------------------------------------------------------------------

def _script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_run_cli_passes_stdin_and_returns_streams(tmp_path):
    fake = _script(tmp_path / "claude", "cat; echo oops >&2; exit 4\n")
    assert apl._run_cli([str(fake)], "hello", cwd=str(tmp_path), env={"PATH": "/usr/bin:/bin"},
                        timeout=30) == (4, "hello", "oops\n")


def test_run_cli_timeout_kills_the_process_group(tmp_path):
    fake = _script(tmp_path / "claude", "sleep 60 & wait\n")
    with pytest.raises(subprocess.TimeoutExpired):
        apl._run_cli([str(fake)], "", cwd=str(tmp_path), env={"PATH": "/usr/bin:/bin"}, timeout=0.5)


# ---------------------------------------------------------------------------
# Stopping the launcher stops claude (launchctl unload, re-install, logout)
# ---------------------------------------------------------------------------

_PARENT = """
import sys
from datetime import datetime
from execution import agent_paper_launch as apl

class Rules:
    @staticmethod
    def verify_packet(packet):
        return True

apl._rules = lambda: Rules
apl.find_claude = lambda: sys.argv[1]
apl._kill_switch_active = lambda: False
apl._alert_once = lambda *a, **k: None
apl.run(now=datetime.fromisoformat("2027-01-04T10:00:30-05:00"))
"""


def _alive(pid):
    res = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,
                         timeout=30)
    return res.returncode == 0 and not res.stdout.strip().startswith("Z")


def _wait_for(predicate, seconds=60.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_stopping_the_launcher_kills_claude_and_the_attempt_counts(env, signum):
    pidfile = env.root / "sleep.pid"
    fake = _script(env.root / "claude",
                   f"sleep 60 &\necho $! > {pidfile}.tmp\nmv {pidfile}.tmp {pidfile}\nwait\n")
    parent = subprocess.Popen(
        [sys.executable, "-c", _PARENT, str(fake)], cwd=str(REPO),
        env={**os.environ, "OUTPUT_DIR": str(env.root), "PYTHONPATH": str(REPO)},
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    child = None
    try:
        assert _wait_for(pidfile.exists)
        child = int(pidfile.read_text())
        assert _alive(child)
        parent.send_signal(signum)
        assert parent.wait(timeout=30) == 128 + signum
        assert _wait_for(lambda: not _alive(child), 10)
    finally:
        parent.kill()
        parent.wait(timeout=30)
        if child and _alive(child):
            os.kill(child, signal.SIGKILL)
    assert apl.attempts_used(env.dir) == 1
    assert not (env.dir / "decision.json").exists()


def test_run_cli_restores_the_signal_handlers(tmp_path):
    before = [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)]
    fake = _script(tmp_path / "claude", "exit 0\n")
    apl._run_cli([str(fake)], "", cwd=str(tmp_path), env={"PATH": "/usr/bin:/bin"}, timeout=30)
    assert [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)] == before


def test_run_cli_leaves_signals_alone_off_the_main_thread(tmp_path, monkeypatch):
    fake = _script(tmp_path / "claude", "exit 0\n")
    installed, result = [], []
    monkeypatch.setattr(signal, "signal", lambda *a: installed.append(a))
    worker = threading.Thread(target=lambda: result.append(apl._run_cli(
        [str(fake)], "", cwd=str(tmp_path), env={"PATH": "/usr/bin:/bin"}, timeout=30)))
    worker.start()
    worker.join(timeout=60)
    assert result == [(0, "", "")] and installed == []


# ---------------------------------------------------------------------------
# A lost session is always reported, once
# ---------------------------------------------------------------------------

HALF_DAY = date(2027, 11, 26)


@pytest.mark.parametrize("day,half_day", [(SESSION, False), (HALF_DAY, True)])
def test_the_last_tick_leaves_time_for_an_answer_and_a_cycle(day, half_day):
    from execution.agent_paper import entry_cutoff

    last = _now(*apl.last_tick(half_day=half_day), day).replace(second=0)
    latest_fill = last + timedelta(seconds=apl.TIMEOUT_SECONDS, minutes=75)
    assert latest_fill <= entry_cutoff(day)


def _no_packet(env):
    (env.dir / "packet.json").unlink()


def test_missing_packet_alerts_on_the_last_tick_only_once(env):
    _no_packet(env)
    assert apl.run(now=_now(13, 45)) == (3, "packet_missing") and env.pushes == []
    assert apl.run(now=_now(14, 0)) == (3, "packet_missing") and len(env.pushes) == 1
    assert "2027-01-04" in env.pushes[0][1] and "No timer tick is left" in env.pushes[0][1]
    apl.run(now=_now(14, 20))
    apl.run(now=_now(20, 0))
    assert len(env.pushes) == 1


def test_a_mac_that_wakes_after_the_window_alerts_once(env):
    _no_packet(env)
    assert apl.run(now=_now(16, 30)) == (3, "outside_window")
    apl.run(now=_now(17, 0))
    assert len(env.pushes) == 1


def test_an_unusable_packet_alerts_on_the_last_tick(env):
    (env.dir / "packet.json").write_text("not json")
    apl.run(now=_now(14, 0))
    assert len(env.pushes) == 1


def test_a_single_failed_attempt_with_no_tick_left_alerts(env):
    _use(env, Cli(stdout="garbage"))
    assert apl.run(now=_now(14, 0))[0] == 1
    assert len(env.pushes) == 1 and "No timer tick is left" in env.pushes[0][1]


def test_a_failed_attempt_that_ran_past_the_last_tick_alerts(env, monkeypatch):
    clock = iter([0.0, 600.0])
    monkeypatch.setattr(apl, "_monotonic", lambda: next(clock))
    _use(env, Cli(stdout="garbage"))
    apl.run(now=_now(13, 55))
    assert len(env.pushes) == 1


def test_a_half_day_has_its_own_last_tick(env):
    assert apl.run(now=_now(10, 45, HALF_DAY)) == (3, "packet_missing") and env.pushes == []
    apl.run(now=_now(11, 0, HALF_DAY))
    assert len(env.pushes) == 1


def test_a_decision_on_the_last_tick_sends_nothing(env):
    assert apl.run(now=_now(14, 0)) == (0, "decided")
    apl.run(now=_now(16, 0))
    assert env.pushes == []


@pytest.mark.parametrize("case", ["disabled", "kill_switch", "before_start", "saturday",
                                  "before_window", "check"])
def test_no_alert_when_nothing_was_lost(env, monkeypatch, case):
    _no_packet(env)
    now, check = _now(14, 0), False
    if case == "disabled":
        monkeypatch.setattr(settings, "AGENT_PAPER_ENABLED", False, raising=False)
    elif case == "kill_switch":
        (env.root / "KILL_SWITCH").write_text("stop")
    elif case == "before_start":
        now = _now(14, 0, date(2026, 12, 31))
    elif case == "saturday":
        now = _now(16, 0, date(2027, 1, 9))
    elif case == "before_window":
        now = _now(9, 30)
    else:
        check = True
    apl.run(check=check, now=now)
    assert env.pushes == []


def test_check_creates_nothing(env):
    shutil.rmtree(env.root / "agent_paper")
    apl.run(check=True, now=_now())
    assert not (env.root / "agent_paper").exists()


def test_check_still_reports_a_held_lock(env):
    with apl.launch_lock() as held:
        assert held
        assert apl.run(check=True, now=_now()) == (3, "lock_held")


# ---------------------------------------------------------------------------
# The installed claude must know every flag
# ---------------------------------------------------------------------------

def _help_text(flags):
    lines = ["Usage: claude [options]", "", "Options:"]
    lines += [f"  {f} <value>   does a thing" for f in flags if f != "-p"]
    lines += ["  -p, --print   print", "                --only-in-a-description, not an option"]
    return "\n".join(lines) + "\n"


def _fake_claude(path, flags):
    return _script(path, "cat <<'HELP'\n" + _help_text(flags) + "HELP\n")


def test_flag_list_comes_from_the_argv_builder():
    flags = apl.launcher_flags()
    assert flags == [a for a in apl.build_argv("c", "s") if a.startswith("-")]
    assert "--restricted" in flags and "-p" in flags


def test_all_flags_supported(tmp_path):
    fake = _fake_claude(tmp_path / "claude", apl.launcher_flags())
    assert apl.missing_cli_flags(str(fake)) == []


def test_missing_flags_are_listed(tmp_path):
    fake = _fake_claude(tmp_path / "claude", [f for f in apl.launcher_flags()
                                              if f not in ("--restricted", "--safe-mode")])
    assert apl.missing_cli_flags(str(fake)) == ["--restricted", "--safe-mode"]


@pytest.mark.parametrize("body", ["exit 0\n", "echo boom >&2; exit 1\n"])
def test_unreadable_help_is_unknown(tmp_path, body):
    assert apl.missing_cli_flags(str(_script(tmp_path / "claude", body))) is None


def test_hung_help_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(apl, "HELP_TIMEOUT_SECONDS", 0.5)
    assert apl.missing_cli_flags(str(_script(tmp_path / "claude", "exec sleep 30\n"))) is None


@pytest.mark.parametrize("flags,code,needle", [
    (None, 0, "supports every flag"),
    (["--model"], 4, "--restricted"),
    ([], 5, "could not check"),
])
def test_check_cli_exit_codes(tmp_path, capsys, flags, code, needle):
    if flags == []:
        fake = _script(tmp_path / "claude", "exit 1\n")
    else:
        fake = _fake_claude(tmp_path / "claude", apl.launcher_flags() if flags is None else flags)
    assert apl.main(["--check-cli", str(fake)]) == code
    assert needle in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Nothing here can reach a real order
# ---------------------------------------------------------------------------

FORBIDDEN_MODULES = ("agentic_cycle", "queue_builder", "agentic_order_guard", "robin_stocks")
FORBIDDEN_NAMES = ("place_equity_order", "place_option_order", "place_crypto_order",
                   "place_advanced_order", "review_equity_order", "cancel_equity_order")


def test_agent_paper_files_import_no_order_code():
    files = sorted((REPO / "execution").glob("agent_paper*"))
    assert REPO / "execution" / "agent_paper_launch.py" in files
    for path in files:
        if path.suffix not in (".py", ".md"):
            continue
        text = path.read_text(encoding="utf-8")
        assert not [n for n in FORBIDDEN_NAMES if n in text], path.name
        if path.suffix != ".py":
            continue
        imported = []
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                imported += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                imported += [node.module or ""] + [a.name for a in node.names]
        bad = [m for m in imported if set(m.split(".")) & set(FORBIDDEN_MODULES)]
        assert not bad, f"{path.name}: {bad}"


# ---------------------------------------------------------------------------
# Timer
# ---------------------------------------------------------------------------

def _template():
    return (SCRIPTS / f"{LABEL}.plist").read_bytes()


def test_the_launcher_and_the_plist_share_one_schedule():
    d = plistlib.loads(_template())
    assert d["StartCalendarInterval"] == [
        {"Weekday": wd, "Hour": h, "Minute": m} for wd in range(1, 6) for h, m in apl.tick_times()]
    assert apl.last_tick(half_day=False) == (14, 0) and apl.last_tick(half_day=True) == (11, 0)


def test_schedule_is_every_15_minutes_0945_to_1400_on_weekdays():
    d = plistlib.loads(_template())
    ticks = [divmod(m, 60) for m in range(9 * 60 + 45, 14 * 60 + 1, 15)]
    assert d["StartCalendarInterval"] == [
        {"Weekday": wd, "Hour": h, "Minute": m} for wd in range(1, 6) for h, m in ticks]
    assert d["RunAtLoad"] is False and not d.get("KeepAlive") and d["ProcessType"] == "Background"


def test_timer_renders_for_another_mac():
    out = at.render_plist(_template(), repo_root=Path("/Users/alex/Stockpy"),
                          home=Path("/Users/alex"), claude_dir=Path("/Users/alex/cli"))
    assert b"kevinlee" not in out
    d = plistlib.loads(out)
    assert d["ProgramArguments"] == ["/Users/alex/Stockpy/.venv/bin/python3", "-m",
                                     "execution.agent_paper_launch"]
    assert d["EnvironmentVariables"]["PATH"].split(":")[0] == "/Users/alex/cli"


def test_label_is_render_only():
    assert LABEL in at.RENDER_ONLY_LABELS and LABEL not in at.LABELS


def _install(*args, target):
    env = {**os.environ, "AGENTIC_TIMERS_DRY_RUN": "1", "AGENTIC_TIMERS_TARGET_DIR": str(target)}
    return subprocess.run(["bash", str(INSTALLER), *args], capture_output=True, text=True,
                          env=env, timeout=120, stdin=subprocess.DEVNULL)


def test_installer_is_executable_valid_bash():
    assert INSTALLER.stat().st_mode & stat.S_IXUSR
    assert subprocess.run(["bash", "-n", str(INSTALLER)], timeout=30).returncode == 0


def test_installer_rejects_bad_arguments(tmp_path):
    assert _install("--bogus", target=tmp_path).returncode == 2


def test_installer_uninstalls(tmp_path):
    (tmp_path / f"{LABEL}.plist").write_text("x")
    assert _install("--uninstall", target=tmp_path).returncode == 0
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(not (REPO / ".venv" / "bin" / "python3").exists(), reason="needs the repo .venv")
def test_installer_dry_run_renders(tmp_path):
    fake = _script(tmp_path / "claude", "exit 0\n")
    target = tmp_path / "LaunchAgents"
    res = _install("--claude", str(fake), target=target)
    assert res.returncode == 0, res.stdout + res.stderr
    d = plistlib.loads((target / f"{LABEL}.plist").read_bytes())
    assert d["WorkingDirectory"] == str(REPO)


needs_venv = pytest.mark.skipif(not (REPO / ".venv" / "bin" / "python3").exists(),
                                reason="needs the repo .venv")


@needs_venv
def test_installer_refuses_a_claude_without_the_flags(tmp_path):
    fake = _fake_claude(tmp_path / "claude", ["--model"])
    target = tmp_path / "LaunchAgents"
    res = _install("--claude", str(fake), target=target)
    assert res.returncode == 1 and "--restricted" in res.stdout and "nothing loaded" in res.stdout
    assert not (target / f"{LABEL}.plist").exists()


@needs_venv
def test_installer_check_reports_missing_flags(tmp_path):
    fake = _fake_claude(tmp_path / "claude", ["--model"])
    res = _install("--check", "--claude", str(fake), target=tmp_path / "LaunchAgents")
    assert res.returncode == 1 and "--restricted" in res.stdout, res.stdout + res.stderr


@needs_venv
def test_installer_check_says_when_it_could_not_check(tmp_path):
    fake = _script(tmp_path / "claude", "exit 1\n")
    res = _install("--check", "--claude", str(fake), target=tmp_path / "LaunchAgents")
    assert res.returncode == 0 and "could not check" in res.stdout, res.stdout + res.stderr


def _tree(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


@needs_venv
def test_installer_dry_run_changes_nothing_outside_the_target(tmp_path):
    """Run from a copy of the repo that has no ``output/`` folder."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    for name in (INSTALLER.name, "agentic_timers.py", "_bootstrap.py", f"{LABEL}.plist"):
        shutil.copy2(SCRIPTS / name, repo / "scripts" / name)
    (repo / "execution").mkdir()
    for name in ("__init__.py", "agent_paper_launch.py", "lab_files.py"):
        if (REPO / "execution" / name).exists():
            shutil.copy2(REPO / "execution" / name, repo / "execution" / name)
    (repo / ".venv").symlink_to(REPO / ".venv")
    (repo / "shared").symlink_to(REPO / "shared")
    for name in ("settings.py", "settings_keysets.py", "runtime_flags.py"):
        (repo / name).symlink_to(REPO / name)
    fake = _fake_claude(tmp_path / "claude", apl.launcher_flags())
    before = _tree(repo)
    target = tmp_path / "LaunchAgents"
    env = {**os.environ, "AGENTIC_TIMERS_DRY_RUN": "1", "AGENTIC_TIMERS_TARGET_DIR": str(target),
           "PYTHONPATH": str(REPO)}
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    res = subprocess.run(["bash", str(repo / "scripts" / INSTALLER.name), "--claude", str(fake)],
                         capture_output=True, text=True, env=env, timeout=120,
                         stdin=subprocess.DEVNULL)
    assert res.returncode == 0, res.stdout + res.stderr
    assert (target / f"{LABEL}.plist").exists()
    assert _tree(repo) == before
