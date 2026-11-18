"""Review fixes (2026-11-18) for execution/agentic_inputs.py and its capture hook.

1. Fenced ```json payloads (this app's markdown MCP tools) are extracted.
2. ``assemble`` records each written file in ``inputs/.assembled.json`` and
   :func:`verify_assembled` tells an assembled file from a hand-written one.
3. The hook's shell fast path skips Python only when no cycle can be running.

Fully offline; the hook tests run a copy of the real script in a fake repo
with a stub interpreter, so nothing is written under the real repo.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from execution import agentic_inputs as ai

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / ".claude" / "hooks" / "capture_agentic_mcp.sh"
NOW = datetime(2026, 11, 14, 15, 5, tzinfo=timezone.utc)
RUN_ID = "20261114T150000Z"
POS_TOOL = "mcp__claude_ai_Robinhood__get_equity_positions"
REGIME_TOOL = "mcp__investyo__get_regime_status"

REGIME = {"regime": "risk_on", "vix": 14.2, "kill_switch_active": False}


def regime_md(payload=REGIME, blocks=1):
    """The shape investyo_mcp_server.get_regime_status returns."""
    lines = ["# Market Regime", "", "- **Regime**: risk_on", "- VIX 14.2"]
    for _ in range(blocks):
        lines += ["\n```json", json.dumps(payload, indent=2), "```"]
    return "\n".join(lines)


def make_cycle(out, run_id=RUN_ID, status="running"):
    d = out / "agentic" / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "cycle.json").write_text(json.dumps(
        {"run_id": run_id, "status": status,
         "started_at": (NOW - timedelta(minutes=2)).isoformat()}, indent=2, sort_keys=True))
    return d


def capture(out, tool, tool_input, response, at=NOW):
    ev = {"session_id": "s", "tool_name": tool, "tool_input": tool_input, "tool_response": response}
    path = ai.capture_event(ev, out, now=at)
    assert path is not None
    return path


# ---------------------------------------------------------------------------
# 1. fenced json extraction
# ---------------------------------------------------------------------------

class TestFencedPayload:
    def test_one_fenced_block_in_content_blocks(self):
        resp = {"content": [{"type": "text", "text": regime_md()}]}
        assert ai.extract_payload(resp) == (True, REGIME)

    def test_one_fenced_block_as_plain_string_and_block_list(self):
        assert ai.extract_payload(regime_md()) == (True, REGIME)
        assert ai.extract_payload([{"type": "text", "text": regime_md()}]) == (True, REGIME)

    def test_fenced_block_inside_a_json_encoded_string(self):
        assert ai.extract_payload(json.dumps(regime_md())) == (True, REGIME)

    def test_fastmcp_structured_result_string(self):
        resp = {"content": [{"type": "text", "text": regime_md()}],
                "structuredContent": {"result": regime_md()}}
        assert ai.extract_payload(resp) == (True, REGIME)
        # A JSON string result is parsed too.
        assert ai.extract_payload({"structuredContent": {"result": json.dumps(REGIME)}}) == (True, REGIME)

    @pytest.mark.parametrize("text", [
        "# Regime\n\nno machine-readable block here",
        regime_md(blocks=2),
        "# Regime\n```json\n{\"a\": 1}\n",            # unclosed fence
        "# Regime\n```json\nnot json\n```",
        "# Regime\n```json\n\"just a string\"\n```",
        "# Regime\n```json\n42\n```",
    ])
    def test_zero_several_or_bad_blocks_are_unusable(self, text):
        assert ai.extract_payload(text) == (False, None)
        assert ai.extract_payload({"content": [{"type": "text", "text": text}]}) == (False, None)
        assert ai.extract_payload({"structuredContent": {"result": text}}) == (False, None)

    def test_other_fences_do_not_count(self):
        text = "```python\nprint(1)\n```\n" + regime_md()
        assert ai.extract_payload(text) == (True, REGIME)

    def test_is_error_still_unusable(self):
        resp = {"isError": True, "content": [{"type": "text", "text": regime_md()}],
                "structuredContent": {"result": regime_md()}}
        assert ai.extract_payload(resp) == (False, None)

    def test_plain_json_unchanged(self):
        assert ai.extract_payload(REGIME) == (True, REGIME)
        assert ai.extract_payload(json.dumps(REGIME)) == (True, REGIME)
        assert ai.extract_payload({"content": [{"type": "text", "text": json.dumps(REGIME)}]}) == \
            (True, REGIME)
        # structuredContent with more keys, or a non-string result, stays as-is.
        assert ai.extract_payload({"structuredContent": {"result": "x", "b": 1}}) == \
            (True, {"result": "x", "b": 1})
        assert ai.extract_payload({"structuredContent": {"result": REGIME}}) == \
            (True, {"result": REGIME})

    def test_assemble_turns_a_regime_capture_into_its_payload(self, tmp_path):
        make_cycle(tmp_path)
        capture(tmp_path, REGIME_TOOL, {}, {"content": [{"type": "text", "text": regime_md()}]})
        res = ai.assemble(RUN_ID, "get_regime_status", "regime.json", output_dir=tmp_path)
        assert "written" in res, res
        assert json.loads(Path(res["written"]).read_text()) == REGIME


# ---------------------------------------------------------------------------
# 2. manifest + verify_assembled
# ---------------------------------------------------------------------------

POSITIONS = {"data": {"results": [{"symbol": "T", "quantity": "7"}], "next": None}}


def _manifest(run_dir):
    return json.loads((run_dir / "inputs" / ai.ASSEMBLED_MANIFEST_FILENAME).read_text())


class TestManifest:
    def test_assemble_records_a_manifest_entry(self, tmp_path):
        import hashlib
        d = make_cycle(tmp_path)
        capture(tmp_path, POS_TOOL, {"account_number": "123"}, POSITIONS)
        res = ai.assemble(RUN_ID, "get_equity_positions", "positions", output_dir=tmp_path,
                          where=["account_number=123"])
        entry = _manifest(d)["positions.json"]
        body = (d / "inputs" / "positions.json").read_bytes()
        assert entry["sha256"] == hashlib.sha256(body).hexdigest()
        assert entry["tool"] == "get_equity_positions"
        assert entry["seqs"] == res["seqs"] == [1]
        assert entry["where"] == ["account_number=123"]
        assert datetime.fromisoformat(entry["written_at"]).tzinfo is not None

    def test_refused_assemble_records_nothing(self, tmp_path):
        d = make_cycle(tmp_path)
        capture(tmp_path, POS_TOOL, {"account_number": "1"}, POSITIONS)
        capture(tmp_path, POS_TOOL, {"account_number": "2"}, POSITIONS)
        assert "error" in ai.assemble(RUN_ID, "get_equity_positions", "p.json", output_dir=tmp_path)
        assert not (d / "inputs" / ai.ASSEMBLED_MANIFEST_FILENAME).exists()

    def test_sequential_assembles_keep_every_entry(self, tmp_path):
        d = make_cycle(tmp_path)
        capture(tmp_path, POS_TOOL, {"account_number": "123"}, POSITIONS)
        capture(tmp_path, REGIME_TOOL, {}, regime_md())
        ai.assemble(RUN_ID, "get_equity_positions", "positions.json", output_dir=tmp_path)
        ai.assemble(RUN_ID, "get_regime_status", "regime.json", output_dir=tmp_path)
        assert set(_manifest(d)) == {"positions.json", "regime.json"}
        # Re-assembling one name replaces its entry, keeps the other.
        ai.assemble(RUN_ID, "get_equity_positions", "positions.json", output_dir=tmp_path)
        assert set(_manifest(d)) == {"positions.json", "regime.json"}

    def test_concurrent_assembles_never_lose_an_entry(self, tmp_path):
        d = make_cycle(tmp_path)
        capture(tmp_path, REGIME_TOOL, {}, regime_md())
        names = [f"regime_{i}.json" for i in range(12)]
        errors = []

        def run(name):
            try:
                ai.assemble(RUN_ID, "get_regime_status", name, output_dir=tmp_path)
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(n,)) for n in names]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert not errors
        assert set(_manifest(d)) == set(names)
        assert all(ai.verify_assembled(d, n) is None for n in names)

    def test_held_lock_blocks_assemble_and_writes_nothing(self, tmp_path, monkeypatch):
        d = make_cycle(tmp_path)
        capture(tmp_path, REGIME_TOOL, {}, regime_md())
        monkeypatch.setattr(ai, "ASSEMBLE_LOCK_TIMEOUT_SECONDS", 0.2)
        lock = d / "inputs" / ai.ASSEMBLE_LOCK_FILENAME
        with ai._file_lock(lock, 1.0):
            started = time.monotonic()
            with pytest.raises(TimeoutError):
                ai.assemble(RUN_ID, "get_regime_status", "regime.json", output_dir=tmp_path)
            assert time.monotonic() - started >= 0.2
        assert not (d / "inputs" / "regime.json").exists()
        assert not (d / "inputs" / ai.ASSEMBLED_MANIFEST_FILENAME).exists()
        # Released → works.
        assert "written" in ai.assemble(RUN_ID, "get_regime_status", "regime.json", output_dir=tmp_path)

    def test_corrupt_manifest_is_restarted_not_trusted(self, tmp_path):
        d = make_cycle(tmp_path)
        capture(tmp_path, REGIME_TOOL, {}, regime_md())
        (d / "inputs").mkdir(parents=True, exist_ok=True)
        (d / "inputs" / ai.ASSEMBLED_MANIFEST_FILENAME).write_text("{bad")
        ai.assemble(RUN_ID, "get_regime_status", "regime.json", output_dir=tmp_path)
        assert set(_manifest(d)) == {"regime.json"}

    def test_glob_star_json_matches_the_dot_manifest_on_this_python(self, tmp_path):
        # Documented behaviour readers of inputs/*.json must handle: the
        # dot-prefixed manifest IS matched by Path.glob("*.json") here.
        d = make_cycle(tmp_path)
        capture(tmp_path, REGIME_TOOL, {}, regime_md())
        ai.assemble(RUN_ID, "get_regime_status", "regime.json", output_dir=tmp_path)
        names = {p.name for p in (d / "inputs").glob("*.json")}
        assert "regime.json" in names
        assert ai.ASSEMBLED_MANIFEST_FILENAME.startswith(".")


class TestVerifyAssembled:
    def _assembled(self, tmp_path):
        d = make_cycle(tmp_path)
        capture(tmp_path, POS_TOOL, {"account_number": "123", "cursor": None}, POSITIONS)
        page2 = {"data": {"results": [{"symbol": "MSFT", "quantity": "2"}], "next": None}}
        capture(tmp_path, POS_TOOL, {"account_number": "123", "cursor": "p2"}, page2,
                at=NOW + timedelta(seconds=5))
        capture(tmp_path, REGIME_TOOL, {}, {"structuredContent": {"result": regime_md()}})
        assert "written" in ai.assemble(RUN_ID, "get_equity_positions", "positions.json",
                                        where=["account_number=123"], output_dir=tmp_path)
        assert "written" in ai.assemble(RUN_ID, "get_regime_status", "regime.json",
                                        output_dir=tmp_path)
        return d

    def test_fresh_assemble_verifies(self, tmp_path):
        d = self._assembled(tmp_path)
        assert ai.verify_assembled(d, "positions.json") is None
        assert ai.verify_assembled(d, "regime.json") is None
        assert ai.verify_assembled(str(d), "regime") is None  # same normalisation as --out

    def test_later_captures_do_not_break_verification(self, tmp_path):
        d = self._assembled(tmp_path)
        capture(tmp_path, POS_TOOL, {"account_number": "999"}, POSITIONS)
        capture(tmp_path, REGIME_TOOL, {}, regime_md({"regime": "risk_off"}))
        assert ai.verify_assembled(d, "positions.json") is None
        assert ai.verify_assembled(d, "regime.json") is None

    def test_hand_written_file(self, tmp_path):
        d = self._assembled(tmp_path)
        (d / "inputs" / "quotes.json").write_text(json.dumps({"MSFT": 999.0}))
        assert ai.verify_assembled(d, "quotes.json") == ai.REASON_NOT_ASSEMBLED == "not assembled"

    def test_no_manifest_at_all(self, tmp_path):
        d = make_cycle(tmp_path)
        (d / "inputs").mkdir()
        (d / "inputs" / "regime.json").write_text(json.dumps(REGIME))
        assert ai.verify_assembled(d, "regime.json") == "not assembled"
        assert ai.verify_assembled(tmp_path / "missing", "regime.json") == "not assembled"

    @pytest.mark.parametrize("bad", ["../x.json", ".assembled.json", "", "a/b.json"])
    def test_bad_names_are_not_assembled(self, tmp_path, bad):
        d = self._assembled(tmp_path)
        assert ai.verify_assembled(d, bad) == "not assembled"

    def test_modified_file(self, tmp_path):
        d = self._assembled(tmp_path)
        p = d / "inputs" / "regime.json"
        p.write_text(json.dumps({**REGIME, "vix": 40.0}, indent=2, sort_keys=True))
        assert ai.verify_assembled(d, "regime.json") == ai.REASON_MODIFIED == "modified after assemble"
        p.unlink()
        assert ai.verify_assembled(d, "regime.json") == "modified after assemble"

    def test_whitespace_only_edit_still_counts_as_modified(self, tmp_path):
        d = self._assembled(tmp_path)
        p = d / "inputs" / "regime.json"
        p.write_text(json.dumps(json.loads(p.read_text())))
        assert ai.verify_assembled(d, "regime.json") == "modified after assemble"

    def test_deleted_raw_captures(self, tmp_path):
        d = self._assembled(tmp_path)
        raw = d / "inputs" / "raw"
        next(raw.glob("0002_*.json")).unlink()
        assert ai.verify_assembled(d, "positions.json") == ai.REASON_RAW_MISSING == "raw captures missing"
        assert ai.verify_assembled(d, "regime.json") is None
        shutil.rmtree(raw)
        assert ai.verify_assembled(d, "regime.json") == "raw captures missing"

    def test_edited_raw_capture_no_longer_matches(self, tmp_path):
        d = self._assembled(tmp_path)
        raw = next((d / "inputs" / "raw").glob("0003_*.json"))
        rec = json.loads(raw.read_text())
        rec["tool_response"] = {"structuredContent": {"result": regime_md({"regime": "crash"})}}
        raw.write_text(json.dumps(rec))
        assert ai.verify_assembled(d, "regime.json") == ai.REASON_MISMATCH == \
            "does not match its raw captures"

    def test_forged_manifest_entry_does_not_verify(self, tmp_path):
        """A hand-written file plus a manifest entry pointing at unrelated captures."""
        import hashlib
        d = self._assembled(tmp_path)
        p = d / "inputs" / "quotes.json"
        body = json.dumps({"MSFT": 999.0}).encode()
        p.write_bytes(body)
        m = _manifest(d)
        m["quotes.json"] = {"sha256": hashlib.sha256(body).hexdigest(), "tool": "get_regime_status",
                            "seqs": [3], "where": [], "written_at": NOW.isoformat()}
        (d / "inputs" / ai.ASSEMBLED_MANIFEST_FILENAME).write_text(json.dumps(m))
        assert ai.verify_assembled(d, "quotes.json") == "does not match its raw captures"

    def test_malformed_manifest_entry(self, tmp_path):
        d = self._assembled(tmp_path)
        m = _manifest(d)
        m["regime.json"]["seqs"] = "3"
        (d / "inputs" / ai.ASSEMBLED_MANIFEST_FILENAME).write_text(json.dumps(m))
        assert ai.verify_assembled(d, "regime.json") == "not assembled"

    def test_never_raises(self, tmp_path, monkeypatch):
        d = self._assembled(tmp_path)

        def boom(*a, **k):
            raise RuntimeError("x")

        monkeypatch.setattr(ai, "_derive", boom)
        assert ai.verify_assembled(d, "regime.json") == "verification failed: RuntimeError"
        assert ai.verify_assembled(None, "regime.json").startswith("verification failed")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 3. hook fast path
# ---------------------------------------------------------------------------

class TestCaptureCacheWriter:
    def test_cli_capture_writes_the_cache(self, tmp_path, capsys):
        cache = tmp_path / "c" / "cache"
        rc = ai.main(["--output-dir", str(tmp_path), "capture", "--cache-file", str(cache),
                      "--cache-key", "123 45"])
        assert rc == 0 and capsys.readouterr().out == ""
        assert cache.read_text() == f"123 45\n{os.path.abspath(tmp_path / 'agentic')}\n"

    def test_unchanged_content_only_refreshes_mtime(self, tmp_path):
        cache = tmp_path / "cache"
        assert ai.write_capture_cache(cache, "k", tmp_path)
        os.utime(cache, (1, 1))
        assert ai.write_capture_cache(cache, "k", tmp_path)
        assert cache.stat().st_mtime > 1
        assert ai.write_capture_cache(cache, "k2", tmp_path)
        assert cache.read_text().startswith("k2\n")

    def test_bad_key_or_unwritable_path_writes_nothing_and_never_raises(self, tmp_path):
        assert ai.write_capture_cache(tmp_path / "c1", "a\nb", tmp_path) is False
        assert not (tmp_path / "c1").exists()
        assert ai.write_capture_cache(tmp_path / "c2", "", tmp_path) is False
        blocker = tmp_path / "file"
        blocker.write_text("x")
        assert ai.write_capture_cache(blocker / "sub" / "c", "k", tmp_path) is False

    def test_capture_main_without_cache_args_writes_no_cache(self, tmp_path):
        import io
        assert ai.capture_main(io.StringIO(""), tmp_path) == 0
        assert list(tmp_path.iterdir()) == []


_STUB = """#!/usr/bin/env bash
cat >/dev/null
printf '%s\\n' "$@" > "$STUB_LOG"
"""


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestHookFastPath:
    """A copy of the real hook in a fake repo whose .venv python is a stub
    that records its arguments: "stub ran" == the hook started Python."""

    @pytest.fixture()
    def env(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / ".claude" / "hooks").mkdir(parents=True)
        shutil.copy(HOOK, repo / ".claude" / "hooks" / HOOK.name)
        stub = repo / ".venv" / "bin" / "python3"
        stub.parent.mkdir(parents=True)
        stub.write_text(_STUB)
        stub.chmod(0o755)
        (repo / "settings.py").write_text("")
        (repo / ".env").write_text("")
        old = time.time() - 3600
        for f in (repo / "settings.py", repo / ".env"):
            os.utime(f, (old, old))
        out = tmp_path / "out"
        (out / "agentic").mkdir(parents=True)
        e = {k: v for k, v in os.environ.items()
             if k.lower() not in ("output_dir", "local_data_root", "agentic_capture_cache_file")}
        e.update({"HOME": str(tmp_path / "home"), "STUB_LOG": str(tmp_path / "stub.log"),
                  "AGENTIC_CAPTURE_CACHE_FILE": str(tmp_path / "cache")})
        return {"repo": repo, "out": out, "env": e, "log": tmp_path / "stub.log",
                "cache": tmp_path / "cache"}

    def run(self, env):
        env["log"].unlink(missing_ok=True)
        proc = subprocess.run(["bash", str(env["repo"] / ".claude" / "hooks" / HOOK.name)],
                              input='{"tool_name": "mcp__x__y"}', capture_output=True, text=True,
                              env=env["env"], timeout=30)
        assert proc.returncode == 0 and proc.stdout == "" and proc.stderr == ""
        return env["log"].read_text().splitlines() if env["log"].exists() else None

    def prime(self, env, agentic_dir=None):
        """First call has no cache → Python runs; write the cache it would write."""
        args = self.run(env)
        assert args is not None and args[:2] == ["-m", "execution.agentic_inputs"]
        assert args[2:5] == ["capture", "--cache-file", str(env["cache"])]
        key = args[args.index("--cache-key") + 1]
        assert key.strip()
        target = agentic_dir or (env["out"] / "agentic")
        env["cache"].write_text(f"{key}\n{target}\n")
        return key

    def test_no_running_cycle_skips_python(self, env):
        self.prime(env)
        assert self.run(env) is None                          # no cycle.json at all
        make_cycle(env["out"], "20261114T140000Z", status="completed")
        make_cycle(env["out"], "20261114T143000Z", status="failed")
        assert self.run(env) is None

    def test_running_cycle_runs_python(self, env):
        self.prime(env)
        make_cycle(env["out"], status="running")
        assert self.run(env) is not None

    def test_compact_running_status_still_runs_python(self, env):
        self.prime(env)
        d = env["out"] / "agentic" / RUN_ID
        d.mkdir()
        (d / "cycle.json").write_text('{"status":"running"}')
        assert self.run(env) is not None

    def test_unreadable_cycle_file_runs_python(self, env):
        if os.geteuid() == 0:
            pytest.skip("root reads any file")
        self.prime(env)
        make_cycle(env["out"], status="completed")
        f = env["out"] / "agentic" / RUN_ID / "cycle.json"
        f.chmod(0)
        try:
            assert self.run(env) is not None
        finally:
            f.chmod(0o644)

    def test_missing_cache_runs_python(self, env):
        assert self.run(env) is not None

    def test_key_mismatch_runs_python(self, env):
        self.prime(env)
        env["env"]["OUTPUT_DIR"] = str(env["out"] / "elsewhere")
        assert self.run(env) is not None
        del env["env"]["OUTPUT_DIR"]
        env["env"]["local_data_root"] = "/somewhere"          # case-insensitive, like pydantic
        assert self.run(env) is not None

    def test_cache_older_than_env_or_settings_runs_python(self, env):
        self.prime(env)
        assert self.run(env) is None
        future = time.time() + 60
        os.utime(env["repo"] / ".env", (future, future))
        assert self.run(env) is not None
        os.utime(env["repo"] / ".env", (1, 1))
        os.utime(env["repo"] / "settings.py", (future, future))
        assert self.run(env) is not None

    def test_cache_older_than_a_day_runs_python(self, env):
        self.prime(env)
        old = time.time() - 25 * 3600
        for f in (env["repo"] / ".env", env["repo"] / "settings.py"):
            os.utime(f, (old - 60, old - 60))
        os.utime(env["cache"], (old, old))
        assert self.run(env) is not None

    def test_missing_cached_dir_or_truncated_cache_runs_python(self, env):
        self.prime(env, agentic_dir=env["out"] / "nope")
        assert self.run(env) is not None
        key = env["cache"].read_text().splitlines()[0]
        env["cache"].write_text(key + "\n")
        assert self.run(env) is not None

    def test_tty_stdin_still_exits_early(self):
        # Contract unchanged: the first guard is untouched.
        text = HOOK.read_text()
        assert text.index("[ -t 0 ] && exit 0") < text.index("cache_file=")


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_real_hook_end_to_end_writes_cache_then_takes_fast_path(tmp_path):
    """The real hook + real Python: the first call writes the cache (resolving
    OUTPUT_DIR from this process's test env), the cache names that dir."""
    cache = tmp_path / "cache"
    env = dict(os.environ, AGENTIC_CAPTURE_CACHE_FILE=str(cache))
    payload = json.dumps({"session_id": "s", "tool_name": POS_TOOL, "tool_input": {},
                          "tool_response": POSITIONS})
    proc = subprocess.run(["bash", str(HOOK)], input=payload, capture_output=True, text=True,
                          cwd=str(REPO), env=env, timeout=60)
    assert proc.returncode == 0 and proc.stdout == "" and proc.stderr == ""
    if not (REPO / ".venv" / "bin" / "python3").exists():
        pytest.skip("no .venv interpreter: the hook skips Python")
    key, agentic = cache.read_text().splitlines()
    assert key.strip()
    from settings import settings
    assert agentic == os.path.abspath(str(Path(settings.OUTPUT_DIR) / "agentic"))
