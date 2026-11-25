"""Behavioural tests for the small Claude Code guard hooks and their wiring.

Covers what tests/test_hook_verify_cache.py (the verify hooks) and
tests/test_agentic_order_guard.py (the order guard) do not:

* .claude/hooks/git_bash_guard.sh -- the flag-level backstop for the
  `Bash(git commit *)` / `Bash(git add *)` / `Bash(ruff check *)` allowlist
  entries, plus the hard `git stash` deny. Pins the bypasses fixed in the
  2026-11 automation audit: a multi-line command (only the first line used to
  be read), `git -C <dir> stash`, `(git stash)` / `x;git stash`, and short-flag
  clusters such as `git commit -anm`.
* .claude/hooks/block_env_write.sh -- denies writes to a file named exactly `.env`.
* .claude/hooks/block_env_bash_write.sh -- the Bash-tool half of that policy
  (`echo X >> .env`, `tee .env`, `sed -i .env`, `cp x .env`, ... used to bypass
  the Edit|Write hook); reads of `.env` stay allowed. ENV_BASH_CASES pins it.
* .claude/settings.json permissions -- no order-power tool is ever allowlisted,
  and the read-only Robinhood entries are the same under every server spelling
  (docs/known_issues/claude_settings_mcp_allowlist_audit_2026_11.md).
* .claude/hooks/webapp_typecheck.sh -- a failing typecheck exits 2 with the tsc
  output on STDERR (Claude Code feeds only stderr back on a PostToolUse exit 2;
  the errors used to go to stdout, so the model saw an empty message).
* .claude/settings.json -- every hook command names an existing script by an
  absolute-or-project-dir path (`${CLAUDE_PROJECT_DIR:-.}`), so a `cd` in the
  session can't turn a hook into "No such file" (a non-blocking error).
* .claude/hooks/_verify_lib.sh::vl_perl_timeout -- the perl stand-in for GNU
  `timeout` on stock macOS (exit 124 on expiry, the command's status otherwise).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOKS = REPO / ".claude" / "hooks"
SETTINGS = REPO / ".claude" / "settings.json"

needs_bash_jq = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("jq")), reason="needs bash and jq"
)


def _run_hook(name: str, payload: dict, *, newline: bool = True, cwd: Path = REPO,
              env=None) -> subprocess.CompletedProcess:
    # Claude Code writes the event JSON plus a trailing newline; without one, `read` fails at EOF and
    # the hooks used to see no input at all (and allow), so both forms are exercised.
    text = json.dumps(payload) + ("\n" if newline else "")
    return subprocess.run(
        ["bash", str(HOOKS / name)], input=text, capture_output=True, text=True,
        cwd=cwd, env=env, timeout=60, check=False,
    )


def _decision(proc: subprocess.CompletedProcess) -> str:
    assert proc.returncode == 0, proc.stderr
    if not proc.stdout.strip():
        return "allow"
    return json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"]


# ---------------------------------------------------------------------------
# git_bash_guard.sh
# ---------------------------------------------------------------------------

GIT_GUARD_CASES = [
    # (command, expected)
    ("git status", "allow"),
    ("git log --grep stash", "allow"),
    ('git commit -m "fix the thing"', "allow"),
    ("git commit -m x --no-edit", "allow"),
    ("git add foo.py bar.py", "allow"),
    ("ruff check .", "allow"),
    ("ls | grep foo", "allow"),
    ("", "allow"),
    ("   ", "allow"),
    ("git stash", "deny"),
    ("git stash pop", "deny"),
    ("GIT_DIR=x git stash list", "deny"),
    ("/usr/bin/git stash", "deny"),
    ("cd foo &&\ngit stash", "deny"),          # first line only used to be read
    ("echo ok\ngit commit --amend -m x", "deny"),
    ("git -C /tmp stash list", "deny"),         # git global option before the subcommand
    ("git -c user.name=x commit -a -m y", "deny"),
    ("(git stash)", "deny"),
    ("{ git stash; }", "deny"),
    ("echo a;git stash", "deny"),
    ("a&&git stash", "deny"),
    ("git commit --amend -m x", "deny"),
    ("git commit --no-verify -m x", "deny"),
    ("git commit -anm x", "deny"),               # short-flag cluster carrying -a / -n
    ("git commit --all -m x", "deny"),
    ("git add .", "deny"),
    ("git add -A", "deny"),
    ("git add -Af", "deny"),
    ("ruff check --fix .", "deny"),
    ("ruff check --unsafe-fixes .", "deny"),
]


@needs_bash_jq
@pytest.mark.parametrize("newline", [True, False], ids=["nl", "no-nl"])
@pytest.mark.parametrize("command,expected", GIT_GUARD_CASES)
def test_git_bash_guard(command, expected, newline):
    proc = _run_hook("git_bash_guard.sh", {"tool_name": "Bash", "tool_input": {"command": command}},
                     newline=newline)
    assert _decision(proc) == expected, command


# ---------------------------------------------------------------------------
# block_env_write.sh
# ---------------------------------------------------------------------------

@needs_bash_jq
@pytest.mark.parametrize("path,expected", [
    (str(REPO / ".env"), "deny"),
    (".env", "deny"),
    ("/x/a b/.env", "deny"),
    ("/x/.env.example", "allow"),
    ("/x/foo.env", "allow"),
    ("/x/settings.py", "allow"),
])
@pytest.mark.parametrize("newline", [True, False], ids=["nl", "no-nl"])
def test_block_env_write(path, expected, newline):
    proc = _run_hook("block_env_write.sh", {"tool_name": "Write", "tool_input": {"file_path": path}},
                     newline=newline)
    assert _decision(proc) == expected


# ---------------------------------------------------------------------------
# block_env_bash_write.sh
# ---------------------------------------------------------------------------

ENV_BASH_CASES = [
    # (command, expected) -- writes to a basename-`.env` file are denied
    ("echo X >> .env", "deny"),
    ("echo X > .env", "deny"),
    # downloads and touch (coordinator review: these slipped through the first version)
    ("curl -o .env http://example.invalid/x", "deny"),
    ("curl -s -o ./.env http://example.invalid/x", "deny"),
    ("curl --output .env http://example.invalid/x", "deny"),
    ("curl --output=.env http://example.invalid/x", "deny"),
    ("curl -o.env http://example.invalid/x", "deny"),
    ("wget -O .env http://example.invalid/x", "deny"),
    ("wget -O.env http://example.invalid/x", "deny"),
    ("wget --output-document=.env http://example.invalid/x", "deny"),
    ("sudo curl -o /opt/investyo/.env http://example.invalid/x", "deny"),
    ("touch .env", "deny"),
    ("curl -o /tmp/x http://example.invalid/.env", "allow"),
    ("curl -sS http://localhost:8600/health", "allow"),
    ("wget -O .env.example http://example.invalid/x", "allow"),
    ("touch .env.example", "allow"),
    ("printf 'A=1' > ./.env", "deny"),
    ("printf x >./.env", "deny"),
    ("cat > .env <<EOF\nA=1\nEOF", "deny"),
    ("echo x >| .env", "deny"),
    ("echo x &> .env", "deny"),
    ("echo x 2> .env", "deny"),
    ("echo x >>/opt/investyo/.env", "deny"),
    ("tee .env", "deny"),
    ("echo x | tee -a .env", "deny"),
    ("echo x | sudo tee -a /opt/investyo/.env > /dev/null", "deny"),
    ("sed -i 's/a/b/' .env", "deny"),
    ("sed -i.bak -e s/a/b/ .env", "deny"),
    ("sed -Ei s/a/b/ ./.env", "deny"),
    ("sed --in-place s/a/b/ .env", "deny"),
    ("perl -pi -e s/a/b/ .env", "deny"),
    ("cp foo .env", "deny"),
    ("cp .env.example .env", "deny"),
    ("cp -f /tmp/x ./.env", "deny"),
    ("mv x .env", "deny"),
    ("mv .env .env.bak", "deny"),                # moves the real file away
    ("cp /backup/.env .", "deny"),               # creates ./.env
    ("cp /backup/.env ./", "deny"),
    ("cp -t . /backup/.env", "deny"),
    ("rm .env", "deny"),
    ("rm -f ./.env", "deny"),
    ("truncate -s 0 .env", "deny"),
    ("dd if=/dev/zero of=.env", "deny"),
    ("ln -sf /tmp/x .env", "deny"),
    ("cd /opt && echo x >> .env", "deny"),
    ("FOO=1 tee .env < /dev/null", "deny"),
    ("echo ok;echo X>>.env", "deny"),
    ("(echo x > .env)", "deny"),
    ("{ echo x; } > .env", "deny"),
    ("echo a | xargs -I{} cp {} .env", "deny"),
    ("true && cp a .env 2>/dev/null", "deny"),
    ("echo ok\necho X >> .env", "deny"),           # a later line counts too
    # reads, other dotenv-like files and unrelated commands stay allowed
    ("cat .env", "allow"),
    ("grep X .env", "allow"),
    ("source .env", "allow"),
    (". .env", "allow"),
    ("cp .env.example /tmp/x", "allow"),
    ("cp .env /tmp/x", "allow"),
    ("diff .env .env.example", "allow"),
    ("sed -n 1p .env", "allow"),
    ("sed s/a/b/ .env > .env.new", "allow"),
    ("cat .env.example > .env.local", "allow"),
    ("echo x > foo.env", "allow"),
    ("cp .env.example .env.local", "allow"),
    ("grep -c X .env > /tmp/out 2>&1", "allow"),
    ("wc -l < .env", "allow"),
    ("tee /tmp/x < .env", "allow"),
    ("cat .env | tee /tmp/x", "allow"),
    ("ls -la .env .env.example", "allow"),
    ("test -f .env && echo yes", "allow"),
    ("rm .env.bak", "allow"),
    ("sed -i s/a/b/ .env.example", "allow"),
    ("echo x >> .env.example", "allow"),
    ("git status", "allow"),
    ("", "allow"),
]


@needs_bash_jq
@pytest.mark.parametrize("newline", [True, False], ids=["nl", "no-nl"])
@pytest.mark.parametrize("command,expected", ENV_BASH_CASES)
def test_block_env_bash_write(command, expected, newline):
    proc = _run_hook("block_env_bash_write.sh", {"tool_name": "Bash", "tool_input": {"command": command}},
                     newline=newline)
    assert _decision(proc) == expected, command
    assert proc.stderr == ""


def test_block_env_bash_write_is_wired_on_bash():
    cmds = [h["command"] for event, matcher, h in _hook_commands() if event == "PreToolUse" and matcher == "Bash"]
    assert any(c.endswith("/block_env_bash_write.sh") for c in cmds)
    hook = next(h for e, m, h in _hook_commands() if h["command"].endswith("/block_env_bash_write.sh"))
    assert hook.get("timeout") == 10


# ---------------------------------------------------------------------------
# settings.json permission allowlist
# ---------------------------------------------------------------------------

_RH_SERVERS = ("robinhood-trading", "Robinhood", "claude_ai_Robinhood")
_ORDER_POWER = re.compile(r"__(?:place|cancel|exercise|decline|review)_")


def _allow():
    return json.loads(SETTINGS.read_text())["permissions"]["allow"]


def test_allowlist_has_no_order_power_tools():
    """Allowlisting is a widening: only read-only MCP tools may be pre-approved."""
    for entry in _allow():
        if entry.startswith("mcp__"):
            assert not _ORDER_POWER.search(entry), entry
            assert "*" not in entry, entry


def test_robinhood_read_entries_identical_under_every_server_spelling():
    """Same rule the rh-* agents follow (tests/test_rh_agent_tool_allowlists.py): how the
    Robinhood MCP is connected must not change what is pre-approved."""
    by_server = {s: {e.split("__", 2)[2] for e in _allow() if e.startswith(f"mcp__{s}__")} for s in _RH_SERVERS}
    base = by_server["robinhood-trading"]
    assert base and all(t.startswith(("get_", "list_")) for t in base)
    for server, names in by_server.items():
        assert names == base, server


def test_investyo_connector_uuid_entries_mirror_investyo_platform():
    """mcp__6923c6a7-...__* is the claude.ai custom connector for the same InvestYo MCP
    server (kept on purpose, see the known_issues note): it must list exactly the
    investyo-platform tools, never more."""
    def tools(prefix):
        return {e.split("__", 2)[2] for e in _allow() if e.startswith(prefix)}
    uuid_tools = tools("mcp__6923c6a7-e67c-40a1-ab2f-53bf08c55489__")
    assert uuid_tools and uuid_tools == tools("mcp__investyo-platform__")


# ---------------------------------------------------------------------------
# webapp_typecheck.sh
# ---------------------------------------------------------------------------

def _fake_webapp(tmp_path: Path, script: str) -> Path:
    (tmp_path / ".claude" / "hooks").mkdir(parents=True)
    shutil.copy(HOOKS / "webapp_typecheck.sh", tmp_path / ".claude" / "hooks" / "webapp_typecheck.sh")
    (tmp_path / "webapp" / "src").mkdir(parents=True)
    (tmp_path / "webapp" / "package.json").write_text(json.dumps({"name": "t", "scripts": {"typecheck": script}}))
    return tmp_path


@pytest.mark.skipif(not (shutil.which("bash") and shutil.which("jq") and shutil.which("npm")),
                    reason="needs bash, jq and npm")
def test_webapp_typecheck_failure_reaches_claude_on_stderr(tmp_path):
    root = _fake_webapp(tmp_path, 'echo "src/a.ts(1,7): error TS2322: nope"; exit 2')
    payload = {"tool_input": {"file_path": str(root / "webapp" / "src" / "a.ts")}}
    # Run from an unrelated directory: the hook resolves the repo from its own path.
    proc = subprocess.run(
        ["bash", str(root / ".claude" / "hooks" / "webapp_typecheck.sh")], input=json.dumps(payload) + "\n",
        capture_output=True, text=True, cwd="/", timeout=120, check=False,
    )
    assert proc.returncode == 2
    assert "TS2322" in proc.stderr


@pytest.mark.skipif(not (shutil.which("bash") and shutil.which("jq") and shutil.which("npm")),
                    reason="needs bash, jq and npm")
def test_webapp_typecheck_pass_and_unrelated_paths_are_quiet(tmp_path):
    root = _fake_webapp(tmp_path, "exit 0")
    hook = root / ".claude" / "hooks" / "webapp_typecheck.sh"
    for path in (root / "webapp" / "src" / "a.ts", root / "foo.py"):
        proc = subprocess.run(
            ["bash", str(hook)], input=json.dumps({"tool_input": {"file_path": str(path)}}),
            capture_output=True, text=True, cwd=root, timeout=120, check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stderr == ""


# ---------------------------------------------------------------------------
# settings.json wiring
# ---------------------------------------------------------------------------

_HOOK_CMD_RE = re.compile(r'^bash "\$\{CLAUDE_PROJECT_DIR:-\.\}"/\.claude/hooks/([A-Za-z0-9_]+\.sh)$')


def _hook_commands():
    cfg = json.loads(SETTINGS.read_text())
    for event, entries in cfg["hooks"].items():
        for entry in entries:
            for hook in entry["hooks"]:
                yield event, entry.get("matcher", ""), hook


def test_every_hook_command_names_an_existing_script_from_the_project_dir():
    seen = set()
    for event, matcher, hook in _hook_commands():
        assert hook["type"] == "command"
        m = _HOOK_CMD_RE.match(hook["command"])
        assert m, f"{event}/{matcher}: {hook['command']!r} is not project-dir anchored"
        script = HOOKS / m.group(1)
        assert script.is_file(), f"{event}/{matcher}: {script} is missing"
        seen.add(script.name)
    # Every hook script is wired (the shared lib is sourced, never run).
    on_disk = {p.name for p in HOOKS.glob("*.sh") if not p.name.startswith("_")}
    assert seen == on_disk


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
def test_project_dir_anchored_command_works_from_a_subdirectory():
    """The wiring form resolves the script even when the session has cd'd away."""
    cmd = next(h["command"] for _, _, h in _hook_commands() if "block_env_write.sh" in h["command"])
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(REPO)}
    proc = subprocess.run(["bash", "-c", cmd], input=json.dumps({"tool_input": {"file_path": "/x/.env"}}) + "\n",
                          capture_output=True, text=True, cwd=REPO / "docs", env=env, timeout=60, check=False)
    if shutil.which("jq"):
        assert "deny" in proc.stdout
    assert "No such file" not in proc.stderr


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("script", sorted(p.name for p in HOOKS.glob("*.sh")))
def test_hook_scripts_parse_and_avoid_bash4_constructs(script):
    """macOS /bin/bash is 3.2 (tests/test_hook_verify_cache.py covers the verify trio the same way)."""
    path = HOOKS / script
    code = "\n".join(ln for ln in path.read_text().splitlines() if not ln.lstrip().startswith("#"))
    for banned in ("mapfile", "readarray", "declare -A", ",,}", "^^}", "wait -n"):
        assert banned not in code, f"{script} uses bash-4 construct {banned!r}"
    assert subprocess.run(["bash", "-n", str(path)], capture_output=True, timeout=30, check=False).returncode == 0


# ---------------------------------------------------------------------------
# _verify_lib.sh::vl_perl_timeout (stock-macOS stand-in for GNU timeout)
# ---------------------------------------------------------------------------

def _lib(snippet: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", f'. "{HOOKS / "_verify_lib.sh"}"; {snippet}'],
                          capture_output=True, text=True, timeout=60, check=False)


@pytest.mark.skipif(not (shutil.which("bash") and shutil.which("perl")), reason="needs bash and perl")
@pytest.mark.parametrize("snippet,rc", [
    ("vl_perl_timeout -k 1 1 sleep 20", 124),                         # expiry -> 124 (vl_is_timeout)
    ("vl_perl_timeout -k 1 1 sh -c 'trap \"\" TERM; sleep 20'", 124),  # TERM ignored -> KILL after grace
    ("vl_perl_timeout 0.2 sleep 20", 124),                             # a fraction never means "no limit"
    ("vl_perl_timeout 10 sh -c 'exit 3'", 3),
    ("vl_perl_timeout 10 true", 0),
])
def test_vl_perl_timeout(snippet, rc):
    assert _lib(f"{snippet}; echo RC=$?").stdout.strip().endswith(f"RC={rc}")


@pytest.mark.skipif(not (shutil.which("bash") and shutil.which("perl")), reason="needs bash and perl")
def test_resolve_timeout_falls_back_to_perl_without_gnu_timeout(tmp_path):
    """With no timeout/gtimeout on PATH the lib bounds runs with perl instead of running unbounded."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("perl", "sha256sum", "shasum", "cut"):
        found = shutil.which(tool)
        if found:
            (bindir / tool).symlink_to(found)
    proc = subprocess.run(
        [shutil.which("bash"), "-c", f'. "{HOOKS / "_verify_lib.sh"}"; vl_resolve_timeout; echo "T=$timeout_bin"'],
        capture_output=True, text=True, env={"PATH": str(bindir)}, timeout=60, check=False,
    )
    assert proc.stdout.strip().endswith("T=vl_perl_timeout"), proc.stdout + proc.stderr
