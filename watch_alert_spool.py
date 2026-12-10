"""
watch_alert_spool.py -- write-ahead spool for queued watch alerts
=================================================================
Batch review 28, br007.

``pipeline/agentic_queue.py::run_watch_engine`` hands the cycle's alerts to the
background dispatcher (``watch_engine._AlertDispatcher``) and saves
``watch_state.json`` right away; the state records the edge, so once it is saved
the edge never fires again.  The pushes themselves go out later (a commentary
phase of up to ``LLM_COMMENTARY_ALERT_BATCH_DEADLINE_SECONDS``, then one push per
alert).  A process that stops in between (SIGTERM past the 5 s shutdown flush,
SIGKILL, a crash, a standalone ``main_orchestrator.py`` run that simply exits)
would lose every alert not yet pushed, with its edge already consumed.

So the batch is written HERE first, one file per alert, before the state is saved.
The dispatcher removes each file after the alert's push; whatever is left is
replayed by ``watch_engine.replay_spooled_alerts`` at the next daemon start or
cycle.  One file per alert on purpose: nothing is read-modify-written, so no lock
is needed between threads or processes, a removal is an idempotent ``unlink``, and
a crash can only ever leave whole entries behind.

``<OUTPUT_DIR>/watch_alert_spool/<batch ns>-<idx>-<uuid8>.json``::

    {"version": 1, "queued_at": "<ISO-8601 UTC>", "dashboard_url": null | "...",
     "alert": {"symbol", "rule_type", "priority", "title", "message", "trigger_detail"}}

Delivery semantics are at-least-once: a push followed by a crash before its
``unlink`` is replayed once (at most one alert per crash).  An entry that cannot be
parsed is renamed ``*.json.corrupt`` and warned about, never deleted (CONSTRAINT
#4).  No module-level mutable state; stdlib plus ``reporting.atomic_write``.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional, Sequence

from reporting.atomic_write import atomic_write_text
from settings import settings

if TYPE_CHECKING:  # pragma: no cover - typing only; watch_engine imports this module
    from watch_engine import WatchAlert

logger = logging.getLogger(__name__)

SPOOL_DIRNAME = "watch_alert_spool"
_ENTRY_SUFFIX = ".json"
_CORRUPT_SUFFIX = ".corrupt"
_VERSION = 1
_ALERT_FIELDS = ("symbol", "rule_type", "priority", "title", "message", "trigger_detail")


@dataclass(frozen=True)
class SpoolEntry:
    """One spooled alert as read back from disk."""

    path: Path
    alert: "WatchAlert"
    dashboard_url: Optional[str]
    queued_at: str  # ISO-8601 UTC, when the batch was queued


def default_spool_dir() -> Path:
    """``<OUTPUT_DIR>/watch_alert_spool`` -- next to ``watch_state.json``."""
    return Path(settings.OUTPUT_DIR) / SPOOL_DIRNAME


def spool_dir() -> Path:
    """The spool directory.  Tests redirect this (root ``conftest.py``)."""
    return default_spool_dir()


def _unlink(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError as exc:
        logger.warning(
            "Watch alert spool: could not remove %s (%s); the alert may be replayed once more.",
            path.name, exc,
        )
        return False


def write_batch(
    alerts: Sequence["WatchAlert"],
    dashboard_url: Optional[str],
    *,
    now: Optional[datetime] = None,
) -> List[Path]:
    """Write one entry per alert and return their paths, in order.

    All or nothing: if any write fails, the entries already written are taken back
    and the error is raised, so a half batch is never left to be replayed next to
    the alerts the caller still pushes itself.  Atomic per file (temp + rename);
    ``durable=False`` because process death, not power loss, is the threat.
    """
    if not alerts:
        return []
    directory = spool_dir()
    queued_at = (now or datetime.now(timezone.utc)).isoformat()
    prefix = f"{time.time_ns():020d}"  # orders batches; ``idx`` orders the alerts inside one
    written: List[Path] = []
    try:
        for idx, alert in enumerate(alerts):
            path = directory / f"{prefix}-{idx:04d}-{uuid.uuid4().hex[:8]}{_ENTRY_SUFFIX}"
            payload = {
                "version": _VERSION,
                "queued_at": queued_at,
                "dashboard_url": dashboard_url,
                "alert": {name: getattr(alert, name) for name in _ALERT_FIELDS},
            }
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False), durable=False)
            written.append(path)
    except BaseException:
        for path in written:
            _unlink(path)
        raise
    return written


def _parse(path: Path) -> SpoolEntry:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("version") != _VERSION:
        raise ValueError("not a version-1 spool entry")
    queued_at = raw["queued_at"]
    url = raw.get("dashboard_url")
    fields = raw["alert"]
    if not isinstance(queued_at, str) or not (url is None or isinstance(url, str)):
        raise ValueError("queued_at / dashboard_url have the wrong type")
    if not isinstance(fields, dict) or not all(isinstance(fields.get(n), str) for n in _ALERT_FIELDS):
        raise ValueError("alert fields missing or not text")
    from watch_engine import WatchAlert  # noqa: PLC0415 - watch_engine imports this module

    return SpoolEntry(path, WatchAlert(**{n: fields[n] for n in _ALERT_FIELDS}), url, queued_at)


def _quarantine(path: Path, exc: Exception) -> None:
    target = path.with_name(path.name + _CORRUPT_SUFFIX)
    try:
        os.replace(path, target)
        logger.warning(
            "Watch alert spool: entry %s is corrupt (%s); moved aside as %s, not replayed and not deleted.",
            path.name, exc, target.name,
        )
    except OSError as err:
        logger.warning(
            "Watch alert spool: entry %s is corrupt (%s) and could not be moved aside (%s).",
            path.name, exc, err,
        )


def load_entries() -> List[SpoolEntry]:
    """Every readable entry, oldest first.  A missing directory is an empty spool
    (and is not created); an unparseable entry is quarantined (see module doc)."""
    directory = spool_dir()
    try:
        names = sorted(directory.glob(f"*{_ENTRY_SUFFIX}"))
    except OSError as exc:
        logger.warning("Watch alert spool: cannot list %s (%s).", directory, exc)
        return []
    entries: List[SpoolEntry] = []
    for path in names:
        try:
            entries.append(_parse(path))
        except FileNotFoundError:
            continue  # another process just pushed it and removed it
        except (ValueError, KeyError, TypeError) as exc:  # JSONDecodeError/UnicodeDecodeError are ValueErrors
            _quarantine(path, exc)
        except OSError as exc:
            logger.warning("Watch alert spool: cannot read %s (%s); left in place.", path.name, exc)
    return entries


def remove(path: Path) -> bool:
    """Remove one entry after its alert was pushed.  Idempotent; False (and a
    WARNING) when the file exists but cannot be removed."""
    return _unlink(path)


def pending_count() -> Optional[int]:
    """How many entries wait to be pushed (quarantined ones excluded).  ``None``
    when the directory cannot be listed: unknown is not zero (CONSTRAINT #4)."""
    try:
        return sum(1 for name in os.listdir(spool_dir()) if name.endswith(_ENTRY_SUFFIX))
    except FileNotFoundError:
        return 0
    except OSError:
        return None
