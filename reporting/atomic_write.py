"""Shared atomic-write-then-rename JSON helper.

Extracted for F11 (docs/module_efficiency_redundancy_audit.md): before this,
``reporting/pairs_snapshot.py::_atomic_write`` and
``reporting/options_snapshot.py::_atomic_write`` were byte-identical 5-line
copies of the same function, neither importing the other. Both used
``path.with_suffix(".tmp")`` for the temp filename -- not pid/tid-scoped, so
two concurrent writers targeting the SAME path could collide on the same
temp file. ``runtime_flags_writer.py::_atomic_write_json`` already closed
that exact gap for its own writes (a ``.tmp.{pid}.{tid}`` name), so this
helper adopts the same scheme.

Deliberately does NOT adopt every one of ``runtime_flags_writer.py``'s extra
behaviors (``sort_keys=True``, a trailing newline, preserving the
destination's file mode) -- those are specific to that module's own
contract (a hand-editable, diff-friendly settings-override file) and would
be a silent formatting change to ``pairs_snapshot.py``/``options_snapshot.py``'s
existing ``indent=2``, no-sort, no-trailing-newline output for any consumer
diffing those files. This helper matches what the two migrated call sites
already produced, byte-for-byte, other than the temp-file race fix itself.

Scope: this PR migrates only the two byte-identical copies named above. The
other ~8 inline ``os.replace``-based write-then-rename sites F11 also found
(``reporting/progress.py``, ``execution/fix_gateway.py``,
``data/robinhood_session.py``, ``validation/harness.py``, ...) each have
their own module-specific conventions and were not migrated here -- a
future PR can fold more of them in once each is individually reviewed.
"""
from __future__ import annotations

import glob
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Mapping


def atomic_write_json(path: Path, payload: Mapping[str, Any], *, indent: int = 2) -> None:
    """Write ``payload`` to ``path`` as JSON via temp file + ``os.replace``.

    A concurrent reader sees either the old file or the fully-written new
    one, never a half-written one. The temp name carries the pid and thread
    id so two writers -- in this process or another -- can never collide on
    the same temp file, closing the gap the two pre-migration copies both
    had (``path.with_suffix(".tmp")`` is not race-safe: a second writer to
    the same ``path`` uses the identical temp name).

    Raises on any I/O failure -- matches both pre-migration copies' implicit
    contract (neither caught anything); callers that need dead-letter
    resilience wrap this themselves, exactly as they already wrapped the
    inline version.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(json.dumps(payload, indent=indent), encoding="utf-8")
    os.replace(tmp, path)


# A temp file of the same target older than this is an orphan of a process that died
# mid-write (power cut, SIGKILL): the in-process cleanup below never ran for it. Writes
# take milliseconds to seconds, so 10 minutes never touches a live writer's temp.
_STALE_TEMP_SECONDS = 600.0


def _sweep_stale_temps(path: Path) -> None:
    """Remove orphaned ``.<name>.<random>.tmp`` files of ``path`` (batch review 26
    br004). Best effort: a file that vanished or cannot be removed is left alone."""
    now = time.time()
    for old in path.parent.glob(f".{glob.escape(path.name)}.*.tmp"):
        try:
            if now - old.stat().st_mtime > _STALE_TEMP_SECONDS:
                old.unlink()
        except OSError:
            pass


# Mode a brand-new file gets. mkstemp creates its temp file 0600; a file that
# replaces an existing one keeps that file's mode instead.
_NEW_FILE_MODE = 0o644


def _fsync_dir(directory: Path) -> None:
    """Flush the directory entry so the rename itself survives a power loss.

    Best effort: some platforms cannot open a directory for fsync, and the
    write already succeeded, so a failure here is ignored.
    """
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_bytes(path: Path, data: bytes, *, durable: bool = True) -> None:
    """Write ``data`` to ``path`` so that a crash or power loss leaves either
    the old file or the complete new one, never an empty or cut-off file.

    How: write a temp file in the same directory, ``fsync`` it (so the bytes
    are on disk before the name points at them), then ``os.replace`` it over
    ``path`` (a rename is all-or-nothing) and ``fsync`` the directory.
    Without the first ``fsync``, a power loss just after the rename can
    leave a zero-length file even though the rename happened.

    The temp file is named ``.<name>.<random>.tmp``: hidden, and ending in
    ``.tmp``, so a loader globbing ``lgbm_*.pkl`` or reading ``*.yaml`` never
    picks it up. It is removed on any in-process failure, including
    KeyboardInterrupt. A power cut or SIGKILL cannot run that cleanup, so the
    next write of the same file removes that file's temps older than
    ``_STALE_TEMP_SECONDS`` first.
    A file that replaces an existing one keeps its permission bits; a new
    file gets 0644. ``durable=False`` skips both fsyncs (crash-safe, not
    power-loss-safe) for callers that write often and can afford it.

    Raises on any I/O failure, like :func:`atomic_write_json`.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _sweep_stale_temps(path)
    try:
        mode = os.stat(path).st_mode & 0o7777
    except FileNotFoundError:
        mode = _NEW_FILE_MODE
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            if durable:
                os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if durable:
        _fsync_dir(path.parent)


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8", durable: bool = True) -> None:
    """:func:`atomic_write_bytes` for text (encoded with ``encoding``)."""
    atomic_write_bytes(path, text.encode(encoding), durable=durable)
