"""Write-once and atomic files for the paper-lab sleeves (stdlib only).

The lab sleeves' decisions are files that must never change once written
(``docs/experiments/lab_README.md``: "a frozen file is never overwritten"):
eligibility records, dated universe snapshots, target books. ``write_once``
uses the same algorithm as ``scripts/lab_scheduler.py::write_once`` (batch
review #9): the text goes to a temp file in the same directory, is fsynced,
then hard-linked into place, which fails if the target exists. A crash or a
full disk never leaves a partial file behind, and two writers can never both
"win". It lives here so code under ``execution/`` (the eligibility reader the
daemon step will use) does not import ``scripts``.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def write_once(path: Path, text: str) -> bool:
    """Create ``path`` with ``text``, atomically. False (nothing written) if it
    exists. Raises on an I/O error, leaving no partial file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def to_json(payload: Any) -> str:
    """Deterministic JSON (sorted keys, no NaN: a NaN is a bug upstream)."""
    return json.dumps(payload, indent=2, sort_keys=True, allow_nan=False, default=str)


def write_once_json(path: Path, payload: Any) -> bool:
    return write_once(path, to_json(payload) + "\n")


def replace_atomic(path: Path, text: str) -> None:
    """Overwrite ``path`` atomically (temp file + ``os.replace``), for status
    files that are meant to change."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def append_line(path: Path, payload: Any) -> None:
    """Append one JSON line (append-only logs)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, sort_keys=True, allow_nan=False, default=str) + "\n")


def read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))
