"""Tests for reporting/atomic_write.py::atomic_write_json -- the shared
write-then-rename JSON helper extracted for F11
(docs/module_efficiency_redundancy_audit.md), replacing two byte-identical
private copies previously in reporting/pairs_snapshot.py and
reporting/options_snapshot.py."""
import json
import threading
from pathlib import Path

import pytest

from reporting.atomic_write import atomic_write_json


class TestAtomicWriteJson:
    def test_writes_valid_json_readable_back(self, tmp_path):
        path = tmp_path / "out" / "snapshot.json"
        atomic_write_json(path, {"a": 1, "b": [1, 2, 3]})

        assert path.exists()
        assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1, "b": [1, 2, 3]}

    def test_creates_parent_directories(self, tmp_path):
        path = tmp_path / "deep" / "nested" / "dir" / "out.json"
        atomic_write_json(path, {"x": 1})
        assert path.exists()

    def test_no_leftover_temp_file_after_a_successful_write(self, tmp_path):
        path = tmp_path / "out.json"
        atomic_write_json(path, {"x": 1})

        leftovers = [p for p in tmp_path.iterdir() if p.name != "out.json"]
        assert leftovers == []

    def test_overwrites_an_existing_file(self, tmp_path):
        path = tmp_path / "out.json"
        atomic_write_json(path, {"v": 1})
        atomic_write_json(path, {"v": 2})
        assert json.loads(path.read_text(encoding="utf-8")) == {"v": 2}

    def test_temp_filename_is_pid_and_thread_scoped_not_a_bare_suffix(self, tmp_path, monkeypatch):
        """The actual fix this helper exists for (F11): the two
        pre-migration copies used path.with_suffix(".tmp") -- NOT
        pid/tid-scoped, so two concurrent writers targeting the same path
        collided on the identical temp name. Confirms the real temp name
        used mid-write carries both, by capturing it via a patched
        Path.write_text."""
        path = tmp_path / "out.json"
        seen_tmp_names = []
        original_write_text = Path.write_text

        def _spy_write_text(self, *a, **kw):
            seen_tmp_names.append(self.name)
            return original_write_text(self, *a, **kw)

        monkeypatch.setattr(Path, "write_text", _spy_write_text)

        atomic_write_json(path, {"x": 1})

        assert len(seen_tmp_names) == 1
        name = seen_tmp_names[0]
        assert name.startswith("out.json.tmp.")
        import os
        assert f".tmp.{os.getpid()}." in name
        assert name.endswith(f".{threading.get_ident()}")

    def test_indent_defaults_to_two(self, tmp_path):
        path = tmp_path / "out.json"
        atomic_write_json(path, {"a": 1})
        text = path.read_text(encoding="utf-8")
        assert "\n  " in text  # 2-space indent, matching the pre-migration copies

    def test_indent_is_overridable(self, tmp_path):
        path = tmp_path / "out.json"
        atomic_write_json(path, {"a": 1}, indent=4)
        text = path.read_text(encoding="utf-8")
        assert "\n    " in text

    def test_raises_on_a_write_failure_rather_than_swallowing(self, tmp_path, monkeypatch):
        """Matches both pre-migration copies' implicit contract -- neither
        caught anything, so a caller's own dead-letter wrapper (or lack of
        one) determines what happens on failure, not this helper."""
        path = tmp_path / "out.json"

        def _boom(self, *a, **kw):
            raise OSError("disk full (simulated)")

        monkeypatch.setattr(Path, "write_text", _boom)

        with pytest.raises(OSError):
            atomic_write_json(path, {"a": 1})

    def test_concurrent_writers_to_the_same_path_never_collide_on_the_temp_name(self, tmp_path):
        """Two threads writing to the SAME destination path concurrently
        must never observe or clobber each other's temp file -- the exact
        race path.with_suffix(".tmp") was vulnerable to. Each thread's
        os.replace either fully wins or fully loses; the file is always
        valid JSON from ONE of the two writes, never a mix."""
        path = tmp_path / "shared.json"
        errors = []

        def _writer(value):
            try:
                for _ in range(20):
                    atomic_write_json(path, {"v": value})
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [
            threading.Thread(target=_writer, args=(1,)),
            threading.Thread(target=_writer, args=(2,)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        final = json.loads(path.read_text(encoding="utf-8"))
        assert final["v"] in (1, 2)


# ── atomic_write_bytes / atomic_write_text (power-loss-safe writes) ──────────
import os
import stat

from reporting import atomic_write as aw
from reporting.atomic_write import atomic_write_bytes, atomic_write_text


def _others(directory, keep):
    return sorted(p.name for p in directory.iterdir() if p.name != keep)


class TestAtomicWriteBytes:
    def test_writes_and_overwrites(self, tmp_path):
        path = tmp_path / "m.pkl"
        atomic_write_bytes(path, b"one")
        atomic_write_bytes(path, b"two")
        assert path.read_bytes() == b"two"
        assert _others(tmp_path, "m.pkl") == []

    def test_a_crash_before_the_rename_leaves_the_old_file_whole(self, tmp_path, monkeypatch):
        """Simulated power loss after the temp file is written but before the
        rename: the old file must be byte-identical and no temp file left."""
        path = tmp_path / "registry.yaml"
        path.write_bytes(b"old contents\n")

        def crash(*_a, **_k):
            raise OSError("simulated power loss")

        monkeypatch.setattr(aw.os, "replace", crash)
        with pytest.raises(OSError, match="simulated"):
            atomic_write_text(path, "new contents that never land\n")
        assert path.read_bytes() == b"old contents\n"
        assert _others(tmp_path, "registry.yaml") == []

    def test_a_crash_mid_write_leaves_the_old_file_whole(self, tmp_path, monkeypatch):
        path = tmp_path / "m.pkl"
        path.write_bytes(b"old")

        def crash(_fd):
            raise OSError("simulated crash during fsync")

        monkeypatch.setattr(aw.os, "fsync", crash)
        with pytest.raises(OSError):
            atomic_write_bytes(path, b"new")
        assert path.read_bytes() == b"old"
        assert _others(tmp_path, "m.pkl") == []

    def test_an_interrupt_also_cleans_up_the_temp_file(self, tmp_path, monkeypatch):
        path = tmp_path / "m.pkl"

        def interrupt(*_a, **_k):
            raise KeyboardInterrupt

        monkeypatch.setattr(aw.os, "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            atomic_write_bytes(path, b"x")
        assert list(tmp_path.iterdir()) == []

    def test_durable_write_fsyncs_the_file_before_the_rename(self, tmp_path, monkeypatch):
        order = []
        real_fsync, real_replace = os.fsync, os.replace
        monkeypatch.setattr(aw.os, "fsync", lambda fd: (order.append("fsync"), real_fsync(fd))[1])
        monkeypatch.setattr(aw.os, "replace", lambda a, b: (order.append("replace"), real_replace(a, b))[1])
        atomic_write_bytes(tmp_path / "m.pkl", b"x")
        assert order[:2] == ["fsync", "replace"]
        assert order.count("fsync") == 2  # the file, then the directory

    def test_non_durable_write_skips_fsync(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(aw.os, "fsync", lambda fd: calls.append(fd))
        atomic_write_bytes(tmp_path / "m.pkl", b"x", durable=False)
        assert calls == []
        assert (tmp_path / "m.pkl").read_bytes() == b"x"

    def test_temp_name_is_hidden_and_never_matches_a_model_glob(self, tmp_path, monkeypatch):
        seen = []
        real_replace = os.replace
        monkeypatch.setattr(aw.os, "replace", lambda a, b: (seen.append(Path(a).name), real_replace(a, b))[1])
        atomic_write_bytes(tmp_path / "lgbm_20261208.pkl", b"x")
        (name,) = seen
        assert name.startswith(".lgbm_20261208.pkl.") and name.endswith(".tmp")
        assert not Path(name).match("lgbm_*.pkl")

    def test_replacing_keeps_the_existing_mode_and_new_files_get_0644(self, tmp_path):
        old = tmp_path / "keep.yaml"
        old.write_text("a")
        os.chmod(old, 0o640)
        atomic_write_text(old, "b")
        assert stat.S_IMODE(old.stat().st_mode) == 0o640

        new = tmp_path / "new.yaml"
        atomic_write_text(new, "c")
        assert stat.S_IMODE(new.stat().st_mode) == 0o644


class TestOrphanedTempSweep:
    """Batch review 26 br004: a power cut skips the in-process cleanup, so the next write
    of the same file removes that file's temps older than _STALE_TEMP_SECONDS."""

    def _age(self, p, seconds):
        import time
        t = time.time() - seconds
        os.utime(p, (t, t))

    def test_old_orphans_of_the_same_file_are_removed_fresh_and_foreign_kept(self, tmp_path):
        target = tmp_path / "registry.yaml"
        orphan = tmp_path / ".registry.yaml.abc123.tmp"
        live = tmp_path / ".registry.yaml.def456.tmp"         # another writer, right now
        foreign = tmp_path / ".other.yaml.ghi789.tmp"          # a different target
        for p in (orphan, live, foreign):
            p.write_text("partial")
        self._age(orphan, aw._STALE_TEMP_SECONDS + 60)
        self._age(foreign, aw._STALE_TEMP_SECONDS + 60)
        atomic_write_text(target, "new")
        assert target.read_text() == "new"
        assert not orphan.exists()
        assert live.exists() and foreign.exists()

    def test_a_glob_special_name_is_matched_literally(self, tmp_path):
        target = tmp_path / "m[1].pkl"
        orphan = tmp_path / ".m[1].pkl.x.tmp"
        orphan.write_text("partial")
        self._age(orphan, aw._STALE_TEMP_SECONDS + 60)
        atomic_write_bytes(target, b"x")
        assert not orphan.exists()


def test_gitignore_keeps_orphaned_ml_temps_out_of_commits():
    import subprocess
    repo = Path(__file__).resolve().parents[1]
    out = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", "ml/.registry.yaml.abc.tmp"],
                         capture_output=True, timeout=30)
    assert out.returncode == 0
