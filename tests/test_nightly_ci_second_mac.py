"""A second, test-only Mac running the nightly suite (RUNBOOK 5.1b "On a second Mac").

``scripts/nightly_ci_update.py`` against real git repositories, the wrapper's use of it, and
one report's whole trip: ``nightly_ci_report.py`` -> ``nightly_ci_send_report.sh`` ->
``nightly_ci_receive_report.sh`` ->
``pilots/testing_health.py``. No network: ``ssh`` and ``uv`` are stubs.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pilots import testing_health as th
from scripts import nightly_ci_report as rep
from scripts import nightly_ci_update as upd
from scripts.nightly_ci_notify import summarize

REPO = Path(__file__).resolve().parents[1]
RECEIVER = REPO / "scripts" / "nightly_ci_receive_report.sh"
SENDER = REPO / "scripts" / "nightly_ci_send_report.sh"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, timeout=60,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


def _commit(repo: Path, name: str, text: str) -> str:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", f"change {name}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """(upstream work tree, checkout, uv call log). ``git push`` in upstream publishes."""
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(upd, "FETCH_RETRY_SECONDS", 0)
    bare, up, co = tmp_path / "origin.git", tmp_path / "up", tmp_path / "co"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    _git(tmp_path, "clone", "-q", str(bare), str(up))
    _git(up, "checkout", "-qB", "main")
    _commit(up, "requirements.txt", "a==1\n")
    _git(up, "push", "-q", "origin", "main")
    _git(tmp_path, "clone", "-q", str(bare), str(co))
    (co / ".venv" / "bin").mkdir(parents=True)
    calls = tmp_path / "uv_calls"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\necho "$*" >> "{calls}"\n[ ! -e "{tmp_path}/uv_fails" ]\n')
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{uv.parent}:{os.environ['PATH']}")
    return up, co, calls


def _n_calls(calls: Path) -> int:
    return len(calls.read_text().splitlines()) if calls.exists() else 0


# ── The update step ──────────────────────────────────────────────────────────

def test_fast_forwards_and_installs_only_when_requirements_change(repos, tmp_path):
    up, co, calls = repos
    upd.update(co, tmp_path)
    assert _n_calls(calls) == 1  # no stamp yet
    want = _commit(up, "code.py", "x = 1\n")
    _git(up, "push", "-q", "origin", "main")
    line = upd.update(co, tmp_path)
    assert _git(co, "rev-parse", "HEAD") == want
    assert "->" in line and "dependencies unchanged" in line and _n_calls(calls) == 1
    _commit(up, "requirements.txt", "a==2\n")
    _git(up, "push", "-q", "origin", "main")
    assert "dependencies installed" in upd.update(co, tmp_path) and _n_calls(calls) == 2


def test_a_failed_install_is_retried_next_time(repos, tmp_path):
    _up, co, calls = repos
    (tmp_path / "uv_fails").touch()
    with pytest.raises(upd.UpdateError, match="uv pip install failed"):
        upd.update(co, tmp_path)
    (tmp_path / "uv_fails").unlink()
    assert "dependencies installed" in upd.update(co, tmp_path) and _n_calls(calls) == 2


def test_refuses_and_touches_nothing(repos, tmp_path):
    up, co, _calls = repos
    _commit(up, "code.py", "x = 1\n")
    _git(up, "push", "-q", "origin", "main")
    before = _git(co, "rev-parse", "HEAD")

    (co / "requirements.txt").write_text("mine\n")
    with pytest.raises(upd.UpdateError, match="uncommitted changes"):
        upd.update(co, tmp_path)
    assert (co / "requirements.txt").read_text() == "mine\n"
    _git(co, "checkout", "-q", "--", "requirements.txt")

    _git(co, "checkout", "-qb", "feature")
    with pytest.raises(upd.UpdateError, match="on feature, not main"):
        upd.update(co, tmp_path)
    _git(co, "checkout", "-q", "main")

    plist = tmp_path / upd.DAEMON_PLIST
    plist.parent.mkdir(parents=True)
    plist.touch()
    with pytest.raises(upd.UpdateError, match="live app"):
        upd.update(co, tmp_path)
    plist.unlink()
    assert _git(co, "rev-parse", "HEAD") == before


def test_refuses_local_commits_diverged_or_ahead(repos, tmp_path):
    up, co, _calls = repos
    mine = _commit(co, "mine.py", "1\n")
    with pytest.raises(upd.UpdateError, match="not on origin/main"):
        upd.update(co, tmp_path)
    _commit(up, "code.py", "x = 1\n")
    _git(up, "push", "-q", "origin", "main")
    with pytest.raises(upd.UpdateError, match="merge"):
        upd.update(co, tmp_path)
    assert _git(co, "rev-parse", "HEAD") == mine


def test_a_single_branch_clone_never_passes_on_a_stale_main(repos, tmp_path):
    up, co, _calls = repos
    _git(co, "config", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/other")
    want = _commit(up, "code.py", "x = 1\n")
    _git(up, "push", "-q", "origin", "main")
    upd.update(co, tmp_path)
    assert _git(co, "rev-parse", "HEAD") == want


def test_an_unreachable_origin_fails_after_retries(repos, tmp_path):
    _up, co, _calls = repos
    shutil.rmtree(tmp_path / "origin.git")
    with pytest.raises(upd.UpdateError, match="could not fetch origin/main in 3 tries"):
        upd.update(co, tmp_path)


def test_the_failure_output_reads_as_a_failed_update_step(monkeypatch, capsys):
    def boom(_repo):
        raise upd.UpdateError("the checkout is on x, not main")
    monkeypatch.setattr(upd, "update", boom)
    assert upd.main() == 1
    out = capsys.readouterr().out
    assert th.parse_summary(out)["failed_steps"] == ["update"]
    assert "Steps: update" in summarize(out, "red")[1]


# ── The wrapper ──────────────────────────────────────────────────────────────

def _run_wrapper(tmp_path: Path, env: dict, *, update_exit: int = 0, running: str = "", make_body: str = ""):
    if running:
        log_dir = tmp_path / "root" / "logs" / "nightly_ci"
        log_dir.mkdir(parents=True)
        (log_dir / "running").write_text(running)
    co = tmp_path / "checkout"
    (co / "scripts").mkdir(parents=True)
    shutil.copy2(REPO / "scripts" / "nightly_local_ci.sh", co / "scripts")
    shutil.copy2(SENDER, co / "scripts")
    bin_dir = tmp_path / "bin"
    py = co / ".venv" / "bin" / "python3"
    py.parent.mkdir(parents=True)
    bin_dir.mkdir()
    py.write_text(
        '#!/bin/bash\n[ "$1" = "-c" ] && exit 1\n'
        f'echo "$*" >> "{tmp_path}/calls"\n'
        'case "$1" in *nightly_ci_update.py)\n'
        f'  if [ {update_exit} -ne 0 ]; then printf "== summary\\n   update    FAIL  0.1s  why\\n== FAILED: update\\n"; fi\n'
        f'  exit {update_exit};; esac\n')
    make = bin_dir / "make"
    make.write_text(f'#!/bin/bash\necho make >> "{tmp_path}/calls"\n{make_body}')
    for f in (py, make):
        f.chmod(0o755)
    proc = subprocess.run(
        ["/bin/bash", str(co / "scripts" / "nightly_local_ci.sh")], capture_output=True, text=True, timeout=60,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "LOCAL_DATA_ROOT": str(tmp_path / "root"), **env})
    calls = (tmp_path / "calls").read_text().splitlines() if (tmp_path / "calls").exists() else []
    return proc, [Path(c.split()[0]).name for c in calls], calls


def test_the_wrapper_neither_updates_nor_reports_by_default(tmp_path):
    proc, names, _ = _run_wrapper(tmp_path, {})
    assert proc.returncode == 0 and names == ["regenerate_settings_artifacts.py", "make"]


@pytest.mark.parametrize("update", [{"NIGHTLY_CI_UPDATE": "1"}, {}], ids=["set", "implied-by-report"])
def test_the_wrapper_updates_first_and_reports_last(tmp_path, update):
    proc, names, calls = _run_wrapper(tmp_path, {**update, "NIGHTLY_CI_REPORT_TO": "me@mini"})
    assert proc.returncode == 0
    assert names == ["nightly_ci_update.py", "regenerate_settings_artifacts.py", "make", "nightly_ci_report.py"]
    assert calls[-1].endswith("--to me@mini")


def test_a_failed_update_runs_no_test_and_is_a_red_night(tmp_path):
    proc, names, _ = _run_wrapper(tmp_path, {"NIGHTLY_CI_UPDATE": "1", "NIGHTLY_CI_REPORT_TO": "me@mini"}, update_exit=1)
    assert proc.returncode == 1
    assert names == ["nightly_ci_update.py", "nightly_ci_report.py"]
    block, _src = th.nightly_ci(tmp_path / "root")
    assert block["state"] == "bad" and block["failed_steps"] == ["update"]
    assert block["reason"] == "no test ran: that Mac could not update its copy of the code"


def test_a_stopped_run_is_reported_after_its_marker_is_gone(tmp_path):
    # make sends the wrapper SIGTERM; the report stub then says whether the marker is still there.
    marker = tmp_path / "root" / "logs" / "nightly_ci" / "running"
    proc, names, calls = _run_wrapper(
        tmp_path, {"NIGHTLY_CI_REPORT_TO": "me@mini"},
        make_body=f'kill -TERM "$(sed -n "s/.* pid=\\([0-9]*\\) .*/\\1/p" "{marker}")"\nsleep 20\n')
    assert proc.returncode == 143, proc.stderr
    assert names[-1] == "nightly_ci_report.py" and not marker.exists()
    assert "exit=143" in (marker.parent / "last_status").read_text()


def test_no_pull_while_another_run_is_going(tmp_path):
    other = tmp_path / "nightly_local_ci.sh"
    other.write_text("#!/bin/bash\nsleep 30\n")
    live = subprocess.Popen(["/bin/bash", str(other)])
    try:
        proc, names, _ = _run_wrapper(tmp_path, {"NIGHTLY_CI_UPDATE": "1", "NIGHTLY_CI_REPORT_TO": "me@mini"},
                                      running=f"20261227_203000 pid={live.pid} log=/x\n")
    finally:
        live.kill()
        live.wait(timeout=10)
    assert proc.returncode == 1 and names == []
    log_dir = tmp_path / "root" / "logs" / "nightly_ci"
    assert f"pid={live.pid} " in (log_dir / "running").read_text()  # the live run keeps its marker
    assert not (log_dir / "last_status").exists()                   # and records the night itself
    assert "another nightly run is still going" in next(log_dir.glob("nightly_ci_*.log")).read_text()


# ── The report's trip to the app ─────────────────────────────────────────────

def _run_dir(root: Path, code: str, *, hours_ago: float = 1.0, head: str = "0aa2ab2b3b3a") -> None:
    d = root / "logs" / "nightly_ci"
    d.mkdir(parents=True, exist_ok=True)
    log = d / "nightly_ci_20261227_203000.log"
    ok = code == "0"
    log.write_text("" if code == "deferred" else (
        f"== summary\n   tested: HEAD {head} (tree abc), clean worktree; python x\n"
        f"   nightly  {'PASS' if ok else 'FAIL'}      12.0s\n"
        + ("== all selected steps passed\n" if ok else "== FAILED: nightly\n")) + "nightly local CI: end\n")
    st = d / "last_status"
    st.write_text(f"20261227_203000 exit={code} log={log}\n")
    when = time.time() - hours_ago * 3600
    os.utime(log, (when, when))
    os.utime(st, (when, when))


def _receive(root: Path, body: str) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/bash", str(RECEIVER)], input=body, capture_output=True, text=True, timeout=30,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(root), "LOCAL_DATA_ROOT": str(root)})


@pytest.fixture
def studio_report(tmp_path, monkeypatch):
    monkeypatch.setattr(rep, "host_name", lambda: "Kevins-Mac-Studio")

    def make(code: str, **kw):
        _run_dir(tmp_path / "studio", code, **kw)
        return rep.build_report(tmp_path / "studio")
    return make


@pytest.mark.parametrize("code,result,state", [("0", "passed", "ok"), ("2", "failed", "bad"),
                                               ("deferred", "deferred", "warn"), ("unfinished", "failed", "bad")])
def test_a_report_arrives_and_is_shown_with_its_host_and_commit(tmp_path, studio_report, code, result, state):
    report = studio_report(code)
    assert str(tmp_path) not in json.dumps(report)  # no path leaves the Mac
    mini = tmp_path / "mini"
    assert _receive(mini, json.dumps(report)).returncode == 0
    block, src = th.nightly_ci(mini)
    assert src["ok"] and (block["result"], block["state"], block["host"]) == (result, state, "Kevins-Mac-Studio")
    assert block["head"] == (None if code == "deferred" else "0aa2ab2b3b3a")
    assert block["age_hours"] == pytest.approx(1.0, abs=0.05)
    assert block["failed_steps"] == {"0": [], "deferred": None}.get(code, ["nightly"])


def test_a_deferred_night_here_does_not_hide_the_other_macs_pass(tmp_path, studio_report):
    mini = tmp_path / "mini"
    _run_dir(mini, "deferred", hours_ago=0.5)
    _receive(mini, json.dumps(studio_report("0", hours_ago=3)))
    block, _ = th.nightly_ci(mini)
    assert block["result"] == "passed" and block["host"] == "Kevins-Mac-Studio"
    assert block["other"]["result"] == "deferred" and block["other"]["host"] is None


def test_a_red_run_on_either_mac_stays_visible(tmp_path, studio_report):
    mini = tmp_path / "mini"
    _run_dir(mini, "0", hours_ago=1)
    _receive(mini, json.dumps(studio_report("2", hours_ago=5)))
    block, _ = th.nightly_ci(mini)
    assert block["result"] == "passed" and block["host"] is None and block["state"] == "warn"
    assert block["other"]["result"] == "failed" and block["other"]["host"] == "Kevins-Mac-Studio"


# (this Mac's run, the other Mac's report) as (exit word, hours ago) -> what the tile shows.
@pytest.mark.parametrize("local,remote,host,result,state,other", [
    (("0", 3), ("0", 1), "S", "passed", "ok", "passed"),
    (("0", 1), ("0", 3), None, "passed", "ok", "passed"),
    (("0", 3), ("2", 1), "S", "failed", "bad", "passed"),
    (("2", 5), ("0", 3), "S", "passed", "warn", "failed"),        # a recent red is not cleared
    (("2", 40), ("0", 3), "S", "passed", "ok", None),             # an old one is, by a newer pass
    (("2", 40), ("deferred", 3), "S", "deferred", "warn", "failed"),
    (("deferred", 1), ("2", 37), None, "deferred", "warn", "failed"),
    (("deferred", 1), ("0", 35), "S", "passed", "ok", "deferred"),
    (("0", 1), ("0", 90), None, "passed", "ok", "passed"),        # the other Mac stopped reporting
    (("0", 90), ("0", 1), "S", "passed", "ok", None),             # this Mac's timer was retired
    (("bad line", 0), ("0", 3), "S", "passed", "ok", "unknown"),  # an unreadable file beats nothing
])
def test_which_result_is_shown(tmp_path, studio_report, local, remote, host, result, state, other):
    mini = tmp_path / "mini"
    _run_dir(mini, local[0], hours_ago=local[1])
    _receive(mini, json.dumps(studio_report(remote[0], hours_ago=remote[1])))
    block, _ = th.nightly_ci(mini)
    assert (block["host"] and "S", block["result"], block["state"]) == (host, result, state)
    assert (block["other"] or {}).get("result") == other


def test_in_progress_is_about_this_mac_even_when_the_other_is_shown(tmp_path, studio_report):
    mini = tmp_path / "mini"
    _run_dir(mini, "deferred", hours_ago=20)
    (mini / "logs" / "nightly_ci" / "nightly_ci_20261228_203000.log").write_text("nightly local CI: start\n")
    _receive(mini, json.dumps(studio_report("0")))
    block, _ = th.nightly_ci(mini)
    assert block["host"] == "Kevins-Mac-Studio" and block["in_progress"] is True


def test_no_free_text_from_the_report_reaches_the_app(tmp_path, studio_report):
    # A lone surrogate is valid JSON but cannot be sent on as UTF-8: it was a 500 for the whole strip.
    mini = tmp_path / "mini"
    _receive(mini, json.dumps({**studio_report("0"), "settings_artifacts": {"result": "failed", "reason": "\ud800"}}))
    block, _ = th.nightly_ci(mini)
    assert block["settings_artifacts"] == {"result": "failed", "reason": None}
    json.dumps(block, ensure_ascii=False).encode("utf-8")


def test_an_oversized_report_is_refused_by_the_reader(tmp_path, studio_report):
    mini = tmp_path / "mini"
    _receive(mini, json.dumps(studio_report("0")))
    path = mini / "logs" / "nightly_ci" / th.REPORT_FILE
    path.write_text(path.read_text() + " " * th.MAX_REPORT_BYTES)
    block, _ = th.nightly_ci(mini)
    assert block["result"] == "unknown" and "too large" in block["other"]["reason"]


def test_an_old_report_is_never_green_and_an_old_other_is_dropped(tmp_path, studio_report):
    mini = tmp_path / "mini"
    _run_dir(mini, "deferred", hours_ago=200)
    _receive(mini, json.dumps(studio_report("0", hours_ago=40)))
    block, _ = th.nightly_ci(mini)
    assert block["state"] == "warn" and "40 h ago" in block["reason"] and block["other"] is None


def _now_iso(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


@pytest.mark.parametrize("change", [
    {"schema": 2}, {"host": "<b>x</b>"}, {"host": None}, {"result": "great"}, {"exit_code": 1}, {"exit_code": True},
    {"finished_at": "yesterday"}, {"finished_at": "2026-12-27T20:30:00"}, {"finished_at": None},
    {"finished_at": _now_iso(hours=2)}, {"failed_steps": ["nightly"]}, {"failed_steps": 7}, {"steps": [1]},
    {"failed_steps": "nightly"}, {"failed_steps": ["lint failed!"]}, {"steps": [{"id": "a b", "status": "PASS"}]},
    {"result": "failed", "exit_code": 1, "failed_steps": "nightly"}, {"failed_steps": ["a"] * 41},
    {"steps": [{"id": "nightly", "status": "FAIL"}]}, {"settings_artifacts": None},
])
def test_a_bad_report_is_named_and_never_replaces_this_macs_result(tmp_path, studio_report, change):
    mini = tmp_path / "mini"
    _run_dir(mini, "2")
    assert _receive(mini, json.dumps({**studio_report("0"), **change})).returncode == 0
    block, src = th.nightly_ci(mini)
    assert src["ok"] and block["result"] == "failed" and block["host"] is None
    assert block["other"]["result"] == "unknown" and "sent a nightly report this app can't read" in block["other"]["reason"]


def test_garbage_and_missing_fields(tmp_path, studio_report):
    mini = tmp_path / "mini"
    for body in ("not json", "[]", "{}", '{"schema": 1}'):
        _receive(mini, body)
        block, _ = th.nightly_ci(mini)
        assert block["state"] == "unknown" and block["other"]["result"] == "unknown", body
    odd = {**studio_report("0"), "head": "$(x)", "log_name": "../../etc/passwd", "stamp_local": "<i>"}
    _receive(mini, json.dumps(odd))
    block, _ = th.nightly_ci(mini)
    assert block["result"] == "passed" and (block["head"], block["log_name"], block["stamp_local"]) == (None, None, None)


def test_the_receiver_keeps_the_last_good_report_and_caps_the_size(tmp_path, studio_report):
    mini = tmp_path / "mini"
    _receive(mini, json.dumps(studio_report("0")))
    saved = mini / "logs" / "nightly_ci" / th.REPORT_FILE
    good = saved.read_text()
    assert _receive(mini, "").returncode != 0 and saved.read_text() == good
    _receive(mini, "x" * 200_000)
    assert saved.stat().st_size == th.MAX_REPORT_BYTES
    assert oct(saved.stat().st_mode & 0o777) == "0o600"
    assert not list(saved.parent.glob(".other_mac_report.*"))


@pytest.mark.parametrize("target", ["-oProxyCommand=x@h", "mini", "me@-x", "me@mini; rm", "me@mini\n", ""])
def test_an_odd_target_is_refused(target):
    with pytest.raises(ValueError):
        rep.check_target(target)


def test_the_script_prints_one_report_line_and_opens_no_connection(monkeypatch, capsys, studio_report):
    report = studio_report("0")
    monkeypatch.setattr(rep, "build_report", lambda: report)
    assert not hasattr(rep, "subprocess")  # a login started from Python could not reach the other Mac
    assert rep.main(["--to", "me@mini"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == report
    assert rep.main(["--to", "bad"]) == 1
    out = capsys.readouterr()
    assert out.out == "" and "ValueError" in out.err


def _send(tmp_path: Path, ssh_body: str, *, py_body: str = "echo noise; echo '{\"schema\": 1}'",
          ignore_term: bool = False, **env: str):
    bin_dir = tmp_path / "sendbin"
    bin_dir.mkdir()
    for name, body in (("ssh", ssh_body), ("python3", py_body)):
        (bin_dir / name).write_text("#!/bin/bash\n" + body + "\n")
        (bin_dir / name).chmod(0o755)
    argv = ["/bin/bash", str(SENDER), str(bin_dir / "python3"), "me@mini"]
    if ignore_term:  # inherited by everything below, and a shell cannot take it back
        argv = ["/bin/bash", "-c", "trap '' TERM; exec \"$@\"", "-", *argv]
    return subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False,
                          env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), **env})


def test_the_shell_itself_starts_ssh_with_the_dedicated_key(tmp_path):
    proc = _send(tmp_path, f'echo "$*" > "{tmp_path}/argv"\nps -o command= -p "$PPID" > "{tmp_path}/parent"\n'
                           f'cat > "{tmp_path}/stdin"')
    assert (proc.returncode, proc.stdout.strip()) == (0, "nightly report: sent"), proc.stderr
    assert (tmp_path / "stdin").read_text() == '{"schema": 1}'  # the last line only, nothing else Python printed
    argv = (tmp_path / "argv").read_text().strip()
    assert f"-i {tmp_path}/.ssh/stockpy_nightly_report" in argv
    assert "IdentitiesOnly=yes" in argv and "BatchMode=yes" in argv
    assert argv.endswith("me@mini stockpy-nightly-report")
    assert "nightly_ci_send_report.sh" in (tmp_path / "parent").read_text()


def test_a_failed_send_is_named_and_never_fails_the_night(tmp_path):
    # OpenSSH ends its stderr lines with CRLF.
    proc = _send(tmp_path, "cat >/dev/null; printf 'ssh: connect: No route to host\\r\\n\\r\\n' >&2; exit 255")
    assert proc.returncode == 0
    assert proc.stdout == "nightly report: not sent (ssh exit 255: ssh: connect: No route to host)\n"


def test_no_report_means_no_connection(tmp_path):
    # A line on stdout from a failed build is not a report: only the exit status says so.
    proc = _send(tmp_path, f'touch "{tmp_path}/called"',
                 py_body="echo '{\"schema\": 1}'; echo why >&2; exit 1")
    assert proc.returncode == 0 and "nightly report: not sent (no report was built)" in proc.stdout
    assert not (tmp_path / "called").exists()


def _left_running(tmp_path: Path) -> str:
    """Pids of processes of this send still alive (the watchdog's command line names tmp_path)."""
    return subprocess.run(["pgrep", "-f", str(tmp_path)], capture_output=True, text=True, timeout=10, check=False).stdout


# A connected ssh traps SIGTERM and exits 255 without a word; one that ignores it needs SIGKILL.
@pytest.mark.parametrize("ssh_body", [
    "trap 'kill -9 $S; exit 255' TERM\nsleep 25 & S=$!\nwait $S",
    "trap '' TERM\nexec sleep 25",
], ids=["exits-255-on-term", "ignores-term"])
def test_a_hung_send_is_ended(tmp_path, ssh_body):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    started = time.time()
    proc = _send(tmp_path, f'ls "{scratch}" > "{tmp_path}/during"\n{ssh_body}',
                 NIGHTLY_CI_REPORT_TIMEOUT_SECONDS="1", TMPDIR=str(scratch))
    # An orphan holding the captured pipe would show up in the elapsed time.
    assert time.time() - started < 15
    assert (proc.returncode, proc.stdout, proc.stderr) == (
        0, "nightly report: not sent (ssh took longer than 1s)\n", "")
    assert (tmp_path / "during").read_text() and not list(scratch.iterdir())
    assert _left_running(tmp_path) == ""


@pytest.mark.parametrize("ignore_term", [False, True])
def test_a_finished_send_leaves_no_watchdog(tmp_path, ignore_term):
    proc = _send(tmp_path, "cat >/dev/null", ignore_term=ignore_term, NIGHTLY_CI_REPORT_TIMEOUT_SECONDS="20")
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "nightly report: sent\n", "")
    assert _left_running(tmp_path) == ""
