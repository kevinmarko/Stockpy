"""Write-once and atomic files for the paper-lab sleeves, and the pruning of
the lab's dated caches (stdlib only).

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
import logging
import os
import re
import tempfile
from datetime import date
from pathlib import Path
from typing import Any, Iterable, List, Tuple

logger = logging.getLogger(__name__)

#: Retention of the lab's ``<stem>_<YYYY-MM-DD>.pkl`` caches (batch review 17 br006, then batch
#: review 32 br024): the newest few, and anything within the age window of the current end.
DATED_CACHE_KEEP = 3
DATED_CACHE_MAX_AGE_DAYS = 7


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


def prune_dated_caches(cache_dir: Path, stem: str, current_end: str, *, protect: Iterable[str] = (),
                       keep: int = DATED_CACHE_KEEP, max_age_days: int = DATED_CACHE_MAX_AGE_DAYS) -> List[str]:
    """Delete ``<stem>_<date>.pkl`` files dated more than ``max_age_days`` before ``current_end``,
    always keeping the newest ``keep``, the file of ``current_end`` and the files of the ``protect``
    dates (a date still needed, such as a pending freeze's). Only that exact filename pattern is
    touched. Never raises: an unreadable ``current_end`` or ``protect`` date deletes nothing, and a
    failed delete is logged and the file stays. Returns the names removed."""
    removed: List[str] = []
    try:
        current = date.fromisoformat(str(current_end))
        needed = {current, *(date.fromisoformat(str(d)) for d in protect)}
        pattern = re.compile(re.escape(stem) + r"_(\d{4}-\d{2}-\d{2})\.pkl")
        dated: List[Tuple[date, Path]] = []
        for p in Path(cache_dir).iterdir():
            m = pattern.fullmatch(p.name)
            if m is None:
                continue
            try:
                dated.append((date.fromisoformat(m.group(1)), p))
            except ValueError:
                continue
        dated.sort(key=lambda dp: dp[0], reverse=True)
        for d, p in dated[keep:]:
            if d in needed or (current - d).days <= max_age_days:
                continue
            try:
                p.unlink()
                removed.append(p.name)
            except Exception as exc:  # noqa: BLE001 - housekeeping must never break the pass
                logger.warning("could not prune the stale cache %s: %s", p.name, exc)
    except Exception as exc:  # noqa: BLE001
        logger.debug("%s cache pruning skipped (%s)", stem, exc)
    return removed
