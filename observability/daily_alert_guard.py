"""At-most-once-per-day operator alerts that survive daemon restarts.

``observability.alerts.send_alert``'s ``dedup_key`` is an in-process TTL
(``ALERT_DEDUP_WINDOW_SECONDS``, 15 min by default). A condition that persists
for days -- a stale discovery file, a vendor's frozen bars -- re-fires on
every cycle once the window lapses, and again after every daemon restart (29
in 11-20..11-23). This module claims ``key`` for the current US/Eastern date
in a small JSON file under ``settings.OUTPUT_DIR`` before sending, so each
key alerts at most once per ET day across restarts.

Never raises (CONSTRAINT #6). A claim that cannot be read or written fails
toward *not* alerting again in this process (an in-memory copy still holds
the claim), never toward an alert storm. The send itself runs on a daemon
thread, so a caller inside an ``async def`` never blocks on channel I/O.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

GUARD_FILENAME = "daily_alert_guard.json"
_ET = ZoneInfo("America/New_York")
_KEEP_DAYS = 14

_lock = threading.Lock()
# key -> ISO ET date claimed in this process (backs up the file).
_memory_claims: dict[str, str] = {}


def _guard_path() -> Path:
    from settings import settings

    return Path(settings.OUTPUT_DIR) / GUARD_FILENAME


def _today_et(now: Optional[datetime] = None) -> date:
    if now is None:
        return datetime.now(_ET).date()
    if now.tzinfo is None:
        return now.date()
    return now.astimezone(_ET).date()


def _read(path: Path) -> dict[str, str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 - corrupt file: start over
        logger.debug("daily_alert_guard: unreadable %s (%s); starting fresh.", path, exc)
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(k): str(v) for k, v in payload.items() if isinstance(v, str)}


def claim(key: str, *, now: Optional[datetime] = None, path: Optional[Path] = None) -> bool:
    """Claim ``key`` for today's ET date. True the first time per day (the
    caller should alert), False if already claimed today. Never raises."""
    try:
        today = _today_et(now).isoformat()
        with _lock:
            if _memory_claims.get(key) == today:
                return False
            guard = path or _guard_path()
            state = _read(guard)
            if state.get(key) == today:
                _memory_claims[key] = today
                return False
            cutoff = (_today_et(now) - timedelta(days=_KEEP_DAYS)).isoformat()
            state = {k: v for k, v in state.items() if v >= cutoff}
            state[key] = today
            _memory_claims[key] = today
            try:
                from reporting.atomic_write import atomic_write_json

                guard.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(guard, state)
            except Exception as exc:  # noqa: BLE001 - in-memory claim still holds
                logger.debug("daily_alert_guard: could not write %s (%s).", guard, exc)
            return True
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        logger.debug("daily_alert_guard.claim(%s) failed: %s", key, exc)
        return False


def send_once_per_day(
    key: str,
    level: str,
    message: str,
    *,
    extra: Optional[dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> bool:
    """Send ``message`` via ``send_alert`` at most once per ET day for ``key``.
    Returns True if this call claimed the day (an alert was dispatched on a
    background thread). Never raises."""
    if not claim(key, now=now):
        return False

    def _send() -> None:
        try:
            from observability.alerts import send_alert

            send_alert(level, message, extra=extra, dedup_key=f"daily:{key}")
        except Exception as exc:  # noqa: BLE001 - alerting is best-effort
            logger.debug("daily alert %s failed: %s", key, exc)

    try:
        threading.Thread(target=_send, name=f"daily-alert-{key[:24]}", daemon=True).start()
    except Exception as exc:  # noqa: BLE001
        logger.debug("daily alert %s: could not start sender: %s", key, exc)
    return True


def reset_memory_claims() -> None:
    """Clear the in-process claims (test isolation)."""
    with _lock:
        _memory_claims.clear()
